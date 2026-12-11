"""GitLab backend"""

import logging
from http import HTTPStatus
from typing import TYPE_CHECKING

from django.conf import settings
from gitlab.exceptions import GitlabGetError, GitlabHeadError
from safedelete.models import HARD_DELETE

from content_sync.apis.gitlab import GitlabApiWrapper, decode_file_contents
from content_sync.backends.base import BaseSyncBackend
from content_sync.constants import GIT_DATA_FILEPATH
from content_sync.decorators import check_sync_state
from content_sync.serializers import deserialize_file_to_website_content
from content_sync.utils import get_destination_filepath

if TYPE_CHECKING:
    from content_sync.models import ContentSyncState
    from users.models import User
    from websites.models import Website, WebsiteContent, WebsiteContentQuerySet

log = logging.getLogger(__name__)


class GitlabBackend(BaseSyncBackend):
    """GitLab backend."""

    IGNORED_PATHS = {"README.md"}
    supports_batch_commits = True
    # Refuse to prune at or above this share of a site's content in one pass.
    MAX_ORPHAN_DELETE_FRACTION = 0.5
    rate_limit_name = "gitlab"
    rate_limit_check_setting = "GITLAB_RATE_LIMIT_CHECK"
    rate_limit_cutoff_setting = "GITLAB_RATE_LIMIT_CUTOFF"
    rate_limit_min_sleep_setting = "GITLAB_RATE_LIMIT_MIN_SLEEP"

    def __init__(self, website: Website):
        """Initialize the GitLab API backend for a specific website."""
        super().__init__(website)
        self.api = GitlabApiWrapper(self.website, self.site_config)

    def backend_exists(self):
        """Determine if the website repo exists."""
        return self.api.repo_exists()

    def file_exists(self, path: str) -> bool:
        """Check one file on the sync branch without creating a repository."""
        repo = self.api.gl.projects.get(self.api.repo_path, lazy=True)
        try:
            repo.files.head(file_path=path, ref=settings.GIT_BRANCH_MAIN)
        except GitlabHeadError as exc:
            if exc.response_code == HTTPStatus.NOT_FOUND:
                return False
            raise
        return True

    def read_file(self, path: str) -> str | None:
        """Read one file from the sync branch without creating a project."""
        repo = self.api.gl.projects.get(self.api.repo_path, lazy=True)
        try:
            content = repo.files.get(file_path=path, ref=settings.GIT_BRANCH_MAIN)
        except GitlabGetError as exc:
            if exc.response_code == HTTPStatus.NOT_FOUND:
                return None
            raise
        return decode_file_contents(content)

    def get_rate_limit_status(self):
        """Return GitLab rate limit state if available."""
        return self.api.get_rate_limit_status()

    def create_website_in_backend(self):
        """Create a Website git repo with main/preview/release branches."""
        return self.api.create_repo()

    def merge_backend_draft(self):
        """Sync all content to main branch then merge main branch to preview branch."""
        self.sync_all_content_to_backend()
        return self.api.merge_branches(
            settings.GIT_BRANCH_MAIN, settings.GIT_BRANCH_PREVIEW
        )

    def merge_backend_live(self):
        """Merge main branch to preview and release branches."""
        self.merge_backend_draft()
        return self.api.merge_branches(
            settings.GIT_BRANCH_MAIN,
            settings.GIT_BRANCH_RELEASE,
        )

    @check_sync_state
    def create_content_in_backend(self, sync_state: ContentSyncState):
        """Create new content in GitLab."""
        return self.api.upsert_content_file(sync_state.content)

    @check_sync_state
    def update_content_in_backend(self, sync_state: ContentSyncState):
        """Update content in GitLab."""
        return self.api.upsert_content_file(sync_state.content)

    def delete_orphaned_content_in_backend(self, *, commit_user: User | None = None):
        """Delete any git repo files without corresponding WebsiteContent objects."""
        sitepaths = []
        for content in self.website.websitecontent_set.iterator():
            sitepaths.append(get_destination_filepath(content, self.site_config))
            if content.content_sync_state.data and content.content_sync_state.data.get(
                GIT_DATA_FILEPATH, None
            ):
                sitepaths.append(content.content_sync_state.data[GIT_DATA_FILEPATH])
        self.api.batch_delete_files(
            [path for path in self.api.get_all_file_paths("") if path not in sitepaths],
            user=commit_user,
        )

    def sync_all_content_to_backend(
        self,
        query_set: WebsiteContentQuerySet | None = None,
        *,
        commit_user: User | None = None,
        use_batch_commits: bool = False,
        batch_size: int | None = None,
    ):
        """Sync website files to GitLab, using commit_user as author when supplied."""
        return self.api.upsert_content_files(
            query_set=query_set,
            commit_user=commit_user,
            use_batch_commits=use_batch_commits,
            batch_size=batch_size,
        )

    def delete_content_in_backend(self, sync_state: ContentSyncState):
        """Delete content from GitLab."""
        content = sync_state.content
        commit = self.api.delete_content_file(content)
        content.delete(force_policy=HARD_DELETE)
        return commit

    def create_content_in_db(self, data: object) -> WebsiteContent:
        """Create a WebsiteContent object from a GitLab file."""
        return deserialize_file_to_website_content(
            site_config=self.site_config,
            website=self.website,
            filepath=data.file_path,
            file_contents=decode_file_contents(data),
        )

    def update_content_in_db(self, data: object) -> WebsiteContent:
        """Update a WebsiteContent object from a GitLab file."""
        return deserialize_file_to_website_content(
            site_config=self.site_config,
            website=self.website,
            filepath=data.file_path,
            file_contents=decode_file_contents(data),
        )

    def delete_content_in_db(self, data: ContentSyncState) -> bool:
        """Delete a WebsiteContent object."""
        content = data.content
        content.delete(force_policy=HARD_DELETE)
        return True

    def _blob_paths(self, repo, path: str | None, ref: str) -> list[str]:
        """Paths of every blob under `path`, or of the whole repo without one.

        GitLab's tree endpoint only describes directories. Handed a file it
        answers 404 "path not treeish", so a --path naming a single file has
        to go through files.get instead; a directory falls through to the
        listing below.
        """
        if path:
            try:
                return [repo.files.get(file_path=path, ref=ref).file_path]
            except GitlabGetError as exc:
                if exc.response_code != HTTPStatus.NOT_FOUND:
                    raise

        # get_all=True is load-bearing, not tidiness: without it python-gitlab
        # returns only the first page and the prune below would hard-delete
        # every record whose file happened to fall on a later page. per_page
        # raises that page from python-gitlab's default of 20 to GitLab's
        # maximum, which is the difference between 281 and 57 requests when
        # listing a site the size of ocw-www.
        tree = repo.repository_tree(
            path=path or "",
            ref=ref,
            recursive=True,
            get_all=True,
            per_page=100,
        )
        return [item["path"] for item in tree if item.get("type") == "blob"]

    def sync_all_content_to_db(
        self, ref: str | None = None, path: str | None = None
    ) -> list[int]:
        """Sync all WebsiteContent records from GitLab into the database."""
        repo = self.api.get_repo()

        website_content_ids = list(
            self.website.websitecontent_set.all().values_list("id", flat=True)
        )
        imported_content_ids = []
        ref_to_use = ref or settings.GIT_BRANCH_MAIN

        for file_path in self._blob_paths(repo, path, ref_to_use):
            if file_path in self.IGNORED_PATHS:
                continue

            file_content = repo.files.get(file_path=file_path, ref=ref_to_use)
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
            # A truncated or empty listing must never be read as "the repo is
            # empty, delete everything". Anything approaching a full wipe is a
            # symptom of a failed read, not a legitimate prune.
            total = self.website.websitecontent_set.count()
            orphaned = len(website_content_ids)
            if total and orphaned >= total * self.MAX_ORPHAN_DELETE_FRACTION:
                msg = (
                    f"Refusing to prune {orphaned} of {total} content records for "
                    f"{self.website.name} from a single repository listing. This "
                    f"usually means the listing was incomplete rather than that "
                    f"the content was removed."
                )
                raise RuntimeError(msg)
            self.website.websitecontent_set.filter(id__in=website_content_ids).delete(
                force_policy=HARD_DELETE
            )
        return imported_content_ids
