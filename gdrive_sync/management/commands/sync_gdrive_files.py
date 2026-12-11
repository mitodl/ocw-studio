"""Sync GDrive files with DB resources."""

import logging
from collections import defaultdict
from functools import partial
from itertools import chain

import yaml
from django.core.management import CommandError
from django.db import transaction

from content_sync.api import get_sync_backend
from content_sync.constants import GIT_DATA_FILEPATH
from content_sync.management.utils import get_commit_user, run_deferred_tasks
from content_sync.models import ContentSyncState
from content_sync.repair import collect_repaired_content
from content_sync.utils import get_destination_filepath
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
from websites.utils import get_dict_field, relation_text_ids

log = logging.getLogger(__name__)


def _pending_video_key(video_id):
    return f"pending_gdrive_video_{video_id}"


def _import_resource(drive_file):
    """Save the resource and its track markers together, or record the failure."""
    updated_before_import = drive_file.updated_on
    with transaction.atomic():
        match = create_gdrive_resource_content(drive_file)
        if match and match[0] == drive_file.resource_id:
            video_id, fields = match
            states = (
                ContentSyncState.objects.select_for_update(of=("self",))
                .filter(
                    content__website_id=drive_file.website_id,
                    content__text_id__in=fields,
                    synced_checksum__isnull=True,
                )
                .exclude(data__has_key=GIT_DATA_FILEPATH)
                .order_by("pk")
            )
            # A successful Git write replaces the track's markers with its filepath.
            for state in states:
                state.data = {**(state.data or {}), _pending_video_key(video_id): True}
                state.save(update_fields=["data"])
        if drive_file.status == DriveFileStatus.COMPLETE:
            return match
        # The importer reports errors without raising. Discard its queued Git writes.
        transaction.set_rollback(True)

    # Keep the error unless another import updated this file in the meantime.
    DriveFile.objects.filter(pk=drive_file.pk, updated_on=updated_before_import).update(
        status=drive_file.status,
        sync_error=drive_file.sync_error,
        updated_on=drive_file.updated_on,
    )
    return None


def _missing_video_link(video, resource, field, published):
    """Check the selected relation against its saved Git representation."""
    if not resource.file or resource.text_id not in relation_text_ids(
        video.metadata, field
    ):
        return False
    entries = get_dict_field(published, field)
    if not isinstance(entries, list):
        # Older Git files can still hold Studio's relation IDs.
        return resource.text_id not in relation_text_ids(published, field)
    # Video front matter uses the public site path for uploaded files.
    path = f"/{resource.file.name.lstrip('/')}"
    if video.website.url_path:
        path = path.replace(video.website.s3_path, video.website.url_path, 1)
    return not any(
        isinstance(entry, dict) and entry.get("file") == path for entry in entries
    )


def _linked_video_needs_sync(backend, video, fields_by_resource, *, queued_by_repair):
    """Check whether the selected tracks require syncing pending video changes."""
    state = getattr(video, "content_sync_state", None)
    if state is None or state.is_synced:
        return False
    if queued_by_repair:
        return True
    # The video itself may have an unrelated pending rename.
    path = (state.data or {}).get(GIT_DATA_FILEPATH) or get_destination_filepath(
        video, backend.site_config
    )
    if not path:
        return False
    contents = backend.read_file(path)
    msg = f"Could not read video metadata from {path}"
    try:
        published = {} if contents is None else next(yaml.safe_load_all(contents), None)
    except yaml.YAMLError as exc:
        raise CommandError(msg) from exc
    if not isinstance(published, dict):
        raise CommandError(msg)
    return any(
        _missing_video_link(
            video, resource, fields_by_resource[resource.text_id], published
        )
        for resource in video.website.websitecontent_set.filter(
            text_id__in=fields_by_resource
        )
    )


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
            video_links = defaultdict(dict)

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
                        match = _import_resource(drive_file)
                        if drive_file.status != DriveFileStatus.COMPLETE:
                            continue
                        content_ids.add(drive_file.resource_id)
                        if match:
                            video_id, fields = match
                            video_links[video_id].update(fields)

                        # Transcode video if this is a video file
                        if drive_file.is_video():
                            transcode_gdrive_video(drive_file)

                    except:  # pylint:disable=bare-except  # noqa: E722
                        self.stderr.write(
                            f"Error processing GDrive file {gdrive_file['name']} for {website.short_id}"  # noqa: E501
                        )

            transaction.on_commit(
                partial(
                    self._sync_content,
                    website,
                    content_ids,
                    video_links,
                    repair,
                    commit_user,
                ),
                using=repair.connection.alias,
            )

        self.stdout.write("Done")

    @staticmethod
    def _sync_content(website, selected_ids, video_links, repair, commit_user):
        worker_checksums = run_deferred_tasks(repair.tasks)
        content_ids = selected_ids.union(repair.prepare_sync(worker_checksums))
        if not content_ids:
            return
        backend = get_sync_backend(website)
        videos = website.websitecontent_set.filter(pk__in=video_links).select_related(
            "content_sync_state"
        )
        for video in videos:
            if video.pk not in selected_ids and not _linked_video_needs_sync(
                backend,
                video,
                video_links[video.pk],
                queued_by_repair=video.pk in content_ids,
            ):
                continue
            content_ids.add(video.pk)
            tracks = video.referenced_by.filter(
                website=website,
                content_sync_state__data__has_key=_pending_video_key(video.pk),
                content_sync_state__synced_checksum__isnull=True,
            ).exclude(content_sync_state__data__has_key=GIT_DATA_FILEPATH)
            content_ids.update(tracks.values_list("pk", flat=True))
        content = WebsiteContent.all_objects.filter(website=website, pk__in=content_ids)
        backend.sync_all_content_to_backend(query_set=content, commit_user=commit_user)
