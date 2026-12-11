"""Github backend"""

import logging
from datetime import datetime
from http import HTTPStatus
from typing import TYPE_CHECKING

from django.conf import settings
from github import GithubException
from github.GithubObject import NotSet
from github.PullRequest import PullRequest
from github.Repository import Repository
from mitol.common.utils import now_in_utc
from safedelete.models import HARD_DELETE

from content_sync.apis.github import GithubApiWrapper, decode_file_contents
from content_sync.backends.base import BaseSyncBackend
from content_sync.constants import GIT_DATA_FILEPATH
from content_sync.decorators import check_sync_state
from content_sync.serializers import deserialize_file_to_website_content
from content_sync.utils import get_destination_filepath

if TYPE_CHECKING:
    from github.Commit import Commit
    from github.ContentFile import ContentFile
    from github.PullRequest import PullRequest
    from github.Repository import Repository

    from content_sync.models import ContentSyncState
    from users.models import User
    from websites.models import Website, WebsiteContent, WebsiteContentQuerySet

log = logging.getLogger(__name__)


class GithubBackend(BaseSyncBackend):
    """
    Github backend
    """

    IGNORED_PATHS = {"README.md"}
    rate_limit_name = "github"
    rate_limit_check_setting = "GITHUB_RATE_LIMIT_CHECK"
    rate_limit_cutoff_setting = "GITHUB_RATE_LIMIT_CUTOFF"
    rate_limit_min_sleep_setting = "GITHUB_RATE_LIMIT_MIN_SLEEP"

    def __init__(self, website: Website):
        """Initialize the Github API backend for a specific website"""
        super().__init__(website)
        self.api = GithubApiWrapper(self.website, self.site_config)

    def backend_exists(self):
        """Determine if the website repo exists"""
        return self.api.repo_exists()

    def _get_file(self, path: str) -> ContentFile | None:
        repo = self.api.git.get_repo(
            f"{settings.GIT_ORGANIZATION}/{self.website.short_id}", lazy=True
        )
        try:
            content = repo.get_contents(path, ref=settings.GIT_BRANCH_MAIN)
        except GithubException as exc:
            if exc.status == HTTPStatus.NOT_FOUND:
                return None
            raise
        if isinstance(content, list) or content.type != "file":
            return None
        return content

    def file_exists(self, path: str) -> bool:
        """Check one file on the sync branch without creating a repository."""
        return self._get_file(path) is not None

    def read_file(self, path: str) -> str | None:
        """Read one file from the sync branch."""
        content = self._get_file(path)
        return decode_file_contents(content) if content is not None else None

    def get_rate_limit_status(self):
        """Return github rate limit state."""
        requests_remaining, limit = self.api.git.rate_limiting
        reset_time = getattr(self.api.git, "rate_limiting_resettime", None)
        if isinstance(reset_time, (int, float, datetime)):
            return requests_remaining, limit, reset_time
        # No usable reset time. Fall back to a short wait rather than
        # substituting another field: `limit` is a call count, and feeding it
        # in here as a timestamp resolves to 1970 and sleeps for hours.
        return (
            requests_remaining,
            limit,
            now_in_utc().timestamp() + settings.GITHUB_RATE_LIMIT_MIN_SLEEP + 2,
        )

    def create_website_in_backend(self) -> Repository:
        """
        Create a Website git repo with 3 branches.  Requires ~6 API calls.
        """
        return self.api.create_repo()

    def merge_backend_draft(self) -> PullRequest:
        """
        Sync all content to main branch then merge main branch to preview branch
        """
        self.sync_all_content_to_backend()
        return self.api.merge_branches(
            settings.GIT_BRANCH_MAIN, settings.GIT_BRANCH_PREVIEW
        )

    def merge_backend_live(self) -> PullRequest:
        """
        Merge main branch to preview and release branches
        """
        self.merge_backend_draft()
        return self.api.merge_branches(
            settings.GIT_BRANCH_MAIN,
            settings.GIT_BRANCH_RELEASE,
        )

    @check_sync_state
    def create_content_in_backend(self, sync_state: ContentSyncState) -> Commit:
        """
        Create new content in Github.
        """
        content = sync_state.content
        return self.api.upsert_content_file(content)

    @check_sync_state
    def update_content_in_backend(self, sync_state: ContentSyncState) -> Commit:
        """
        Update content in Github.
        """
        content = sync_state.content
        return self.api.upsert_content_file(content)

    def delete_orphaned_content_in_backend(self, *, commit_user: User | None = None):
        """Delete any git repo files without corresponding WebsiteContent objects"""
        sitepaths = []
        for content in self.website.websitecontent_set.iterator():
            sitepaths.append(get_destination_filepath(content, self.site_config))
            # Include ContentSyncState paths, these should not be deleted if present
            if content.content_sync_state.data and content.content_sync_state.data.get(
                GIT_DATA_FILEPATH, None
            ):
                sitepaths.append(content.content_sync_state.data[GIT_DATA_FILEPATH])
        self.api.batch_delete_files(
            [
                path
                for path in self.api.get_all_file_paths("/")
                if path not in sitepaths
            ],
            user=commit_user,
        )

    def sync_all_content_to_backend(
        self,
        query_set: WebsiteContentQuerySet | None = None,
        *,
        commit_user: User | None = None,
    ) -> Commit:
        """
        Sync website content, passing commit_user as the identity for new commits.
        """
        return self.api.upsert_content_files(
            query_set=query_set, commit_user=commit_user
        )

    def delete_content_in_backend(self, sync_state: ContentSyncState) -> Commit:
        """
        Delete content from Github
        """
        content = sync_state.content
        commit = self.api.delete_content_file(content)
        content.delete(force_policy=HARD_DELETE)
        return commit

    def create_content_in_db(self, data: ContentFile) -> WebsiteContent:
        """
        Create a WebsiteContent object from a github file
        """
        return deserialize_file_to_website_content(
            site_config=self.site_config,
            website=self.website,
            filepath=data.path,
            file_contents=decode_file_contents(data),
        )

    def update_content_in_db(self, data: ContentFile) -> WebsiteContent:
        """
        Update a WebsiteContent object from a github file
        """
        return deserialize_file_to_website_content(
            site_config=self.site_config,
            website=self.website,
            filepath=data.path,
            file_contents=decode_file_contents(data),
        )

    def delete_content_in_db(self, data: ContentSyncState) -> bool:
        """
        Delete a WebsiteContent object
        """
        content = data.content
        content.delete(force_policy=HARD_DELETE)
        return True

    def sync_all_content_to_db(
        self, ref: str | None = None, path: str | None = None
    ) -> list[int]:
        """
        Iterate over a website's WebsiteContent objects, deleting any that don't exist in the git repo.
        Then recursively iterate through the repo, upserting any ContentFiles to WebsiteContent objects.
        """  # noqa: E501
        # The backends share the base signature, which spells "no ref" as None.
        # PyGithub wants its own sentinel, and NotSet is truthy, so it has to be
        # translated here rather than passed around: handed NotSet, GitLab asks
        # for a ref literally named "NotSet" and 404s.
        github_ref = NotSet if ref is None else ref
        # GitHub's redirect for a trailing slash drops the requested ref
        if path is not None:
            path = path.rstrip("/")
        repo = self.api.get_repo()

        # Get list of existing WebsiteContent ids for the website
        website_content_ids = list(
            self.website.websitecontent_set.all().values_list("id", flat=True)
        )
        imported_content_ids = []

        # Iterate over repo files
        contents = repo.get_contents(path or "", ref=github_ref)
        if not isinstance(contents, list):
            contents = [contents]
        while contents:
            file_content = contents.pop(0)
            if file_content.type == "dir":
                contents.extend(repo.get_contents(file_content.path, ref=github_ref))
            elif (
                file_content.type == "file"
                and file_content.path not in self.IGNORED_PATHS
            ):
                content = self.update_content_in_db(file_content)
                sync_state = content.content_sync_state
                sync_state.current_checksum = content.calculate_checksum()
                if ref is None:
                    sync_state.synced_checksum = sync_state.current_checksum
                sync_state.save()
                imported_content_ids.append(content.pk)
                if content.id in website_content_ids:
                    website_content_ids.remove(content.id)
        if ref is None and not path:
            # This should only be done if ref and path kwargs are not specified
            # Delete any WebsiteContent ids still remaining
            # we use a hard delete because there's no need to sync a deletion to
            # the repo when it already doesn't exist
            self.website.websitecontent_set.filter(id__in=website_content_ids).delete(
                force_policy=HARD_DELETE
            )
        return imported_content_ids
