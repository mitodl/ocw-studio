"""Sync GDrive files with DB resources."""

import logging
from functools import partial
from itertools import chain

from django.conf import settings
from django.db import transaction

from content_sync.api import get_sync_backend
from content_sync.constants import GIT_DATA_FILEPATH
from content_sync.management.utils import get_commit_user, run_deferred_tasks
from content_sync.models import ContentSyncState
from content_sync.repair import collect_repaired_content
from gdrive_sync.api import (
    create_gdrive_resource_content,
    process_file_result,
    transcode_gdrive_video,
)
from gdrive_sync.constants import DriveFileStatus
from gdrive_sync.models import DriveFile
from gdrive_sync.tasks import _get_gdrive_files, process_drive_file
from main.management.commands.filter import WebsiteFilterCommand
from websites.models import Website, WebsiteContent
from websites.utils import relation_text_ids

log = logging.getLogger(__name__)


def _linked_track_ids(resource):
    if resource is None:
        return set()
    return {
        text_id
        for field in (
            settings.YT_FIELD_CAPTIONS_RESOURCES,
            settings.YT_FIELD_TRANSCRIPT_RESOURCES,
        )
        for text_id in relation_text_ids(resource.metadata, field)
    }


def _import_resource(drive_file):
    updated_before_import = drive_file.updated_on
    with transaction.atomic():
        linked_before = _linked_track_ids(drive_file.resource)
        create_gdrive_resource_content(drive_file)
        if drive_file.status == DriveFileStatus.COMPLETE:
            new_links = _linked_track_ids(drive_file.resource) - linked_before
            unpublished_tracks = ContentSyncState.objects.filter(
                content__website_id=drive_file.website_id,
                content__text_id__in=new_links,
                synced_checksum__isnull=True,
            ).exclude(data__has_key=GIT_DATA_FILEPATH)
            return {
                drive_file.resource_id,
                *unpublished_tracks.values_list("content_id", flat=True),
            }
        # The importer reports errors without raising. Discard its queued Git writes.
        transaction.set_rollback(True)

    # Keep the error unless another import updated this file in the meantime.
    DriveFile.objects.filter(pk=drive_file.pk, updated_on=updated_before_import).update(
        status=drive_file.status,
        sync_error=drive_file.sync_error,
        updated_on=drive_file.updated_on,
    )
    return set()


class Command(WebsiteFilterCommand):
    """
    Sync GDrive files with DB resources.

    Usage Examples

    ./manage.py sync_gdrive_files --filter course-id --user someone@example.com
    ./manage.py sync_gdrive_files --filter course-id --user someone@example.com \\
        --filename filename1
    """

    help = __doc__

    def add_arguments(self, parser):
        super().add_arguments(parser, is_filter_required=True)

        parser.add_argument(
            "--user",
            required=True,
            help="Email address of the active Studio user performing this sync",
        )
        parser.add_argument(
            "--filename",
            dest="filename",
            default="",
            help="If specified, only trigger processing files whose names are in this comma-delimited list",  # noqa: E501
        )

    def handle(self, *args, **options):
        """Reprocess selected Drive files and sync their content to Git."""
        super().handle(*args, **options)
        commit_user = get_commit_user(options["user"])

        filenames = options["filename"]

        if filenames:
            filenames = [
                filename.strip() for filename in filenames.split(",") if filename
            ]

        website_queryset = self.filter_websites(websites=Website.objects.all())

        for website in website_queryset:
            gdrive_subfolder_files, _ = _get_gdrive_files(website)
            content_ids = set()

            with collect_repaired_content() as repair:
                for gdrive_file in chain.from_iterable(gdrive_subfolder_files.values()):
                    if filenames and gdrive_file["name"] not in filenames:
                        continue

                    try:
                        self.stdout.write(
                            f"Processing GDrive file {gdrive_file['name']} for {website.short_id}"  # noqa: E501
                        )

                        # Add/Update Drivefile objects and perform necessary operations
                        process_file_result(gdrive_file, website)

                        # Upload to S3 and transcoding operations if video
                        upload = process_drive_file.apply((gdrive_file["id"],))
                        if not upload.successful() or upload.result is None:
                            continue

                        # Get the related drive file and update status
                        drive_file = DriveFile.objects.get(file_id=gdrive_file["id"])
                        imported_ids = _import_resource(drive_file)
                        if not imported_ids:
                            continue
                        content_ids.update(imported_ids)

                        # Transcode video if this is a video file
                        if drive_file.is_video():
                            transcode_gdrive_video(drive_file)

                    except:  # pylint:disable=bare-except  # noqa: E722
                        self.stderr.write(
                            f"Error processing GDrive file {gdrive_file['name']} for {website.short_id}"  # noqa: E501
                        )

            transaction.on_commit(
                partial(self._sync_content, website, content_ids, repair, commit_user),
                using=repair.connection.alias,
            )

        self.stdout.write("Done")

    @staticmethod
    def _sync_content(website, selected_ids, repair, commit_user):
        worker_checksums = run_deferred_tasks(repair.tasks)
        content_ids = selected_ids.union(repair.prepare_sync(worker_checksums))
        if not content_ids:
            return
        backend = get_sync_backend(website)
        content = WebsiteContent.all_objects.filter(website=website, pk__in=content_ids)
        backend.sync_all_content_to_backend(query_set=content, commit_user=commit_user)
