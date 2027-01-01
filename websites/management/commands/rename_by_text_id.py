"""Rename a Drive-backed resource on S3."""  # noqa: INP001

from django.core.management import BaseCommand

from content_sync.management.utils import get_commit_user
from gdrive_sync.api import rename_file


class Command(BaseCommand):
    """
    Rename an S3 file and update its WebsiteContent and DriveFile records.

    Videos, and files outside the site's own folder, are not supported.
    """

    help = __doc__

    def add_arguments(self, parser):
        """Identify the resource, new filename, and Git author."""
        parser.add_argument(
            "--text_id",
            dest="text_id",
            help="text_id of WebsiteContent object to be updated",
            required=True,
        )

        parser.add_argument(
            "--new_filename",
            dest="new_filename",
            help="New filename to be associated with the WebsiteContent object",
            required=True,
        )
        parser.add_argument(
            "--user",
            help=(
                "Email address of the active Studio user performing the rename "
                "(required when Git sync is enabled)"
            ),
        )

    def handle(self, *args, **options):  # noqa: ARG002
        """Validate any supplied user, then rename the resource."""
        user_email = options["user"]
        commit_user = get_commit_user(user_email) if user_email is not None else None
        rename_file(
            options["text_id"], options["new_filename"], commit_user=commit_user
        )
        self.stdout.write("File successfully renamed.\n")
