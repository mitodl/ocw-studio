"""Move misplaced nonvideo S3 objects for Studio sites."""

from contextlib import nullcontext
from functools import partial

from botocore.exceptions import ClientError
from django.conf import settings
from django.core.management import BaseCommand
from django.db import transaction

from content_sync.management.utils import get_commit_user, run_deferred_tasks
from content_sync.repair import collect_repaired_content
from content_sync.tasks import sync_website_content
from gdrive_sync.models import DriveFile
from main.s3_utils import get_boto3_client
from websites.constants import WEBSITE_SOURCE_STUDIO
from websites.models import Website, WebsiteContent


class Command(BaseCommand):
    """Moves nonvideo files mistakenly placed in a `Website.short_id` path to a `Website.name` path"""  # noqa: E501

    help = __doc__

    def add_arguments(self, parser):
        """Add the commit attribution option."""
        parser.add_argument(
            "--user",
            help="Email address of the active Studio user (required when syncing)",
        )

    def handle(self, *args, **options):  # noqa: ARG002
        """Move the misplaced files and queue their Git sync."""
        commit_user_id = (
            get_commit_user(options["user"]).pk
            if settings.CONTENT_SYNC_BACKEND
            else None
        )
        s3 = get_boto3_client("s3")
        for site in Website.objects.filter(source=WEBSITE_SOURCE_STUDIO).values(
            "uuid", "name", "short_id", "starter__config__root-url-path"
        ):
            if site["name"] != site["short_id"]:
                self._repair_site(s3, site, commit_user_id)

        self.stdout.write("Finished moving s3 objects")

    def _repair_site(self, s3, site, commit_user_id):
        scope = (
            collect_repaired_content() if commit_user_id is not None else nullcontext()
        )
        repair = None
        try:
            with scope as repair:
                self._move_files(s3, site)
        finally:
            if repair is not None:
                transaction.on_commit(
                    partial(self._queue_sync, site["name"], repair, commit_user_id),
                    using=repair.connection.alias,
                )

    def _move_files(self, s3, site):
        drive_files = DriveFile.objects.filter(
            website_id=site["uuid"],
            video__isnull=True,
            s3_key__contains=site["short_id"],
        )
        for drive_file in drive_files.iterator():
            old_s3_key = drive_file.s3_key
            if not drive_file.is_video() and not isinstance(
                site["starter__config__root-url-path"], str
            ):
                self.stderr.write(
                    f"Error moving {old_s3_key}: site {site['name']} "
                    "has no S3 root path"
                )
                continue
            s3_prefix = drive_file.s3_prefix
            old_directory = f"{s3_prefix}/{site['short_id']}/"
            if not old_s3_key.startswith((old_directory, f"/{old_directory}")):
                continue
            new_s3_key = old_s3_key.replace(
                old_directory, f"{s3_prefix}/{site['name']}/", 1
            )
            self.stdout.write(f"Moving {old_s3_key} to {new_s3_key}")
            try:
                s3.copy_object(
                    Bucket=settings.AWS_STORAGE_BUCKET_NAME,
                    CopySource=f"{settings.AWS_STORAGE_BUCKET_NAME}/{old_s3_key}",
                    Key=new_s3_key,
                    ACL="public-read",
                )
                with transaction.atomic():
                    drive_file.s3_key = new_s3_key
                    drive_file.save(update_fields=["s3_key", "updated_on"])
                    content = WebsiteContent.objects.filter(
                        website_id=site["uuid"], file=old_s3_key
                    ).first()
                    if content:
                        content.file = new_s3_key
                        content.save(update_fields=["file", "updated_on"])
                    # Keep the source available until the database writes succeed.
                    if not self._source_is_referenced(old_s3_key):
                        s3.delete_object(
                            Bucket=settings.AWS_STORAGE_BUCKET_NAME,
                            Key=old_s3_key,
                        )
            except ClientError as exc:
                self.stderr.write(f"Error moving {old_s3_key}: {exc!s}")

    @staticmethod
    def _source_is_referenced(key):
        """Check for records still using the source object, including legacy paths."""
        path = key.lstrip("/")
        return (
            WebsiteContent.all_objects.filter(file__in=(path, f"/{path}")).exists()
            or DriveFile.objects.filter(s3_key=key).exists()
        )

    @staticmethod
    def _queue_sync(website_name, repair, commit_user_id):
        content_ids = repair.prepare_sync(run_deferred_tasks(repair.tasks))
        if content_ids:
            sync_website_content.delay(
                website_name, commit_user_id=commit_user_id, content_ids=content_ids
            )
