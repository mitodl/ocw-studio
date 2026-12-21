"""Update websites in the root website"""  # noqa: INP001

from django.conf import settings
from mitol.common.utils.datetime import now_in_utc

from content_sync.management.utils import get_commit_user
from content_sync.tasks import update_websites_in_root_website
from main.management.commands.filter import WebsiteFilterCommand
from websites.models import Website


class Command(WebsiteFilterCommand):
    """Update website WebsiteContent objects in the root website denoted by settings.ROOT_WEBSITE_NAME"""  # noqa: E501

    help = __doc__

    def add_arguments(self, parser):
        """Add the active Studio user's email option."""
        super().add_arguments(parser)
        # Distinguish an omitted --filter from an explicitly empty selection.
        parser.set_defaults(filter=None)
        parser.add_argument(
            "--user",
            help=(
                "Email address of the active Studio user updating listings "
                "(required when Git sync is configured)"
            ),
        )

    def handle(self, *args, **options):
        """Validate the active Studio user and wait for the root listing update."""
        super().handle(*args, **options)
        commit_user_id = (
            get_commit_user(options["user"]).pk
            if settings.CONTENT_SYNC_BACKEND
            else None
        )

        root_website_name = settings.ROOT_WEBSITE_NAME
        task_kwargs = {"commit_user_id": commit_user_id}
        if not self.filter_list and (
            options["filter"] is not None or options["filter_json"] is not None
        ):
            task_kwargs["website_short_ids"] = []
        elif self.filter_list or self.exclude_list:
            # Include unpublished sites so their stale listings can be removed.
            sites = Website.objects.exclude(name=root_website_name)
            task_kwargs["website_short_ids"] = list(
                self.filter_websites(sites).values_list("short_id", flat=True)
            )
        if "website_short_ids" in task_kwargs:
            count = len(task_kwargs["website_short_ids"])
            self.stdout.write(f"Websites matching the filters: {count}")

        self.stdout.write(f"Updating websites in the root website, {root_website_name}")

        start = now_in_utc()
        task = update_websites_in_root_website.delay(**task_kwargs)

        self.stdout.write(
            f"Started celery task {task} to update websites in the root website, {root_website_name}"  # noqa: E501
        )

        self.stdout.write("Waiting on task...")

        task.get()

        total_seconds = (now_in_utc() - start).total_seconds()
        self.stdout.write(f"Update finished, took {total_seconds} seconds")
