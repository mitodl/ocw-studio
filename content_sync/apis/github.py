"""Github API wrapper"""

import logging
import re
from base64 import b64decode
from contextlib import contextmanager
from dataclasses import dataclass
from typing import TYPE_CHECKING
from urllib.parse import urlparse

import requests
import yaml
from cryptography.hazmat.primitives import serialization
from django.conf import settings
from django.core.exceptions import ImproperlyConfigured
from django.db import connection
from django.db.models import F, Q
from github import (
    Auth,
    Consts,
    ContentFile,
    Github,
    GithubException,
    GithubIntegration,
    InputGitTreeElement,
)
from github.InputGitAuthor import InputGitAuthor
from safedelete.models import HARD_DELETE
from yamale import YamaleError

from content_sync.constants import GIT_DATA_FILEPATH
from content_sync.decorators import retry_on_failure
from content_sync.models import ContentSyncState
from content_sync.serializers import serialize_content_to_file
from content_sync.utils import get_destination_filepath, get_hugo_tag_regex
from main import features
from users.models import User
from websites.api import get_valid_new_slug
from websites.config_schema.api import validate_raw_site_config
from websites.constants import STARTER_SOURCE_GITHUB
from websites.models import (
    Website,
    WebsiteContent,
    WebsiteContentQuerySet,
    WebsiteStarter,
)
from websites.site_config_api import SiteConfig

if TYPE_CHECKING:
    from collections.abc import Iterable, Iterator

    from github.Branch import Branch
    from github.Commit import Commit
    from github.Repository import Repository

log = logging.getLogger(__name__)


@dataclass
class SyncResult:
    """The result of syncing a file to github"""

    sync_id: int
    filepath: str
    checksum: str
    deleted: bool = False


def decode_file_contents(content_file: ContentFile) -> str:
    """
    Decode repo file contents from base64 to a normal string.
    """
    return str(b64decode(content_file.content), encoding="utf-8")


# Held while the starters of a release tag are synced, so a task for an older tag
# cannot write after a task for a newer one. Any constant works, it only has to be
# the same in every process.
TAG_SYNC_LOCK_ID = 7_195_100_233


@contextmanager
def tag_sync_lock() -> Iterator[None]:
    """Serialize starter syncs for release tags across processes (Postgres advisory lock)"""  # noqa: E501
    with connection.cursor() as cursor:
        cursor.execute("SELECT pg_advisory_lock(%s)", [TAG_SYNC_LOCK_ID])
        try:
            yield
        finally:
            cursor.execute("SELECT pg_advisory_unlock(%s)", [TAG_SYNC_LOCK_ID])


def release_tag_sort_key(tag: str) -> tuple[int, ...]:
    """Order release tags (``2026.11.3.1`` or ``production/2026.11.3.1``) by version"""
    return tuple(int(part) for part in tag.removeprefix("production/").split("."))


def get_newest_release_tag(repo: Repository, tag_regex: str) -> str | None:
    """Return the newest of the repo's tags that match the release tag pattern"""
    names = [tag.name for tag in repo.get_tags() if re.fullmatch(tag_regex, tag.name)]
    return max(names, key=release_tag_sort_key, default=None)


def _sync_config_files(  # noqa: PLR0913, PLR0917
    repo: Repository,
    repo_url: str,
    repo_name: str,
    config_files: list[str],
    commit: str | None,
    ref_name: str | None,
):
    """Create/update a WebsiteStarter for each config file, read at a commit or a ref"""
    for config_file in config_files:
        try:
            if commit:
                git_file = repo.get_contents(config_file, commit)
            else:
                git_file = repo.get_contents(config_file, ref=ref_name)
            slug = (
                git_file.path.split("/")[0]
                if git_file.path != settings.OCW_STUDIO_SITE_CONFIG_FILE
                else repo_name
            )
            path = f"{repo_url}/{slug}"
            unique_slug = get_valid_new_slug(slug, path)
            raw_yaml = git_file.decoded_content
            validate_raw_site_config(raw_yaml.decode("utf-8"))
            config = yaml.load(raw_yaml, Loader=yaml.SafeLoader)
            starter, created = WebsiteStarter.objects.update_or_create(
                source=STARTER_SOURCE_GITHUB,
                path=path,
                defaults={"config": config, "commit": commit, "slug": unique_slug},
            )
            # Give the WebsiteStarter a name equal to the slug if created, otherwise keep the current value.  # noqa: E501
            if created:
                starter.name = starter.slug
                starter.save()
        except YamaleError:
            log.exception("Invalid site config YAML found in %s", config_file)
            continue
        except:  # pylint: disable=bare-except  # noqa: E722
            log.exception("Error processing config file %s", config_file)
            continue


def sync_starter_configs(
    repo_url: str,
    config_files: list[str],
    commit: str | None = None,
    tag: str | None = None,
):
    """
    Create/update WebsiteStarter objects given a repo URL and a list of config files in the repo.
    If a commit was passed in and GITHUB_WEBHOOK_BRANCH is set, these are compared and the change
    is ignored if it does not match the branch in settings.

    When settings.OCW_HUGO_TAG_RELEASES is on, the repo has no release branch and
    GITHUB_WEBHOOK_BRANCH names a release pointer instead. Only a tag that matches the
    pointer's pattern and is the newest such tag syncs, so a redelivered webhook for an
    older release cannot overwrite the starters of a newer one. The tag's commit, which
    must be the commit passed in if there is one, supplies every config file in the
    tagged commit, because a tag push does not list the files it changed.
    """  # noqa: E501
    repo_path = urlparse(repo_url).path.lstrip("/")
    org_name, repo_name = repo_path.split("/", 1)
    git = Github(timeout=settings.GITHUB_TIMEOUT)
    org = git.get_organization(org_name)
    repo = org.get_repo(repo_name)

    tag_regex = get_hugo_tag_regex(settings.GITHUB_WEBHOOK_BRANCH)
    if tag_regex:
        if not (tag and re.fullmatch(tag_regex, tag)):
            log.warning("Push does not match the release tag pattern, ignoring sync")
            return
        with tag_sync_lock():
            if tag != get_newest_release_tag(repo, tag_regex):
                log.warning("Tag %s is not the newest release tag, ignoring sync", tag)
                return
            tagged_commit = repo.get_commit(tag).sha
            if commit is not None and commit != tagged_commit:
                log.warning("Commit does not match tag %s, ignoring sync", tag)
                return
            tag_config_files = [
                node.path
                for node in repo.get_git_tree(tagged_commit, recursive=True).tree
                if node.type == "blob"
                and node.path.rsplit("/", 1)[-1] == settings.OCW_STUDIO_SITE_CONFIG_FILE
            ]
            _sync_config_files(
                repo, repo_url, repo_name, tag_config_files, tagged_commit, None
            )
        return

    settings_branch = settings.GITHUB_WEBHOOK_BRANCH
    branch = (
        repo.get_branch(settings_branch)
        if settings_branch
        else repo.get_branch(repo.default_branch)
    )
    if commit is not None and commit != branch.commit.sha:
        log.warning("Commit does not match GITHUB_WEBHOOK_BRANCH, ignoring sync")
        return
    _sync_config_files(repo, repo_url, repo_name, config_files, commit, branch.name)


def get_app_installation_id(app: GithubIntegration) -> int | None:
    """
    Get the app installation id for the organization
    """
    headers = {
        "Authorization": f"Bearer {app.auth.create_jwt(expiration=600)}",
        "Accept": Consts.mediaTypeIntegrationPreview,
        "User-Agent": "PyGithub/Python",
    }

    response = requests.get(  # noqa: S113
        f"{app.base_url}/app/installations",
        headers=headers,
    )
    response.raise_for_status()
    response_dict = response.json()
    if response_dict:
        for git_app in response_dict:
            if git_app["app_id"] == settings.GITHUB_APP_ID:
                return git_app["id"]
        return None
    return None


def get_token():
    """Get a github token for requests"""
    if settings.GITHUB_APP_ID and settings.GITHUB_APP_PRIVATE_KEY:
        try:
            private_key = (
                serialization.load_pem_private_key(
                    settings.GITHUB_APP_PRIVATE_KEY,
                    None,
                    False,  # noqa: FBT003
                )
                .private_bytes(
                    serialization.Encoding.PEM,
                    serialization.PrivateFormat.PKCS8,
                    serialization.NoEncryption(),
                )
                .decode()
            )
            app = GithubIntegration(
                auth=Auth.AppAuth(settings.GITHUB_APP_ID, private_key),
                **(
                    {"base_url": settings.GIT_API_URL}
                    if settings.GIT_API_URL is not None
                    else {}
                ),
            )
            return app.get_access_token(get_app_installation_id(app)).token
        except (requests.HTTPError, ValueError, TypeError) as exc:
            msg = "Could not initialize github app, check the relevant settings"
            raise ImproperlyConfigured(msg) from exc
    elif settings.GIT_TOKEN:
        return settings.GIT_TOKEN
    else:
        msg = "Missing Github settings, a token or app id and private key are required"
        raise ImproperlyConfigured(msg)


class GithubApiWrapper:
    """
    Github API wrapper class
    """

    def __init__(self, website: Website, site_config: SiteConfig | None = None):
        """Initialize the Github API backend for a specific website"""
        self.website = website
        self.site_config = site_config or SiteConfig(self.website.starter.config)
        self.repo = None
        self.git = Github(
            timeout=settings.GITHUB_TIMEOUT,
            login_or_token=get_token(),
            **(
                {"base_url": settings.GIT_API_URL}
                if settings.GIT_API_URL is not None
                else {}
            ),
        )
        self.org = self.git.get_organization(settings.GIT_ORGANIZATION)

    @retry_on_failure
    def get_repo(self) -> Repository:
        """
        Get the website repo, create if necessary
        """
        if not self.repo:
            try:
                self.repo = self.org.get_repo(self.website.short_id)
            except GithubException as ge:
                if ge.status == 404:  # noqa: PLR2004
                    self.repo = self.create_repo()
                else:
                    raise
        return self.repo

    @retry_on_failure
    def repo_exists(self):
        """Return True if the repo already exists"""
        try:
            self.org.get_repo(self.website.short_id)
            return True  # noqa: TRY300
        except GithubException as ge:
            if ge.status == 404:  # noqa: PLR2004
                return False
            else:
                raise
        return False

    @retry_on_failure
    def create_repo(self, **kwargs) -> Repository:
        """
        Create a website repo
        """
        try:
            self.repo = self.org.create_repo(
                self.website.short_id, auto_init=True, **kwargs
            )
        except GithubException as ge:
            if ge.status == 422:  # noqa: PLR2004
                # It may already exist, try to retrieve it
                self.repo = self.org.get_repo(self.website.short_id)
                log.debug("Repo already exists: %s", self.website.name)
        if self.repo.default_branch != settings.GIT_BRANCH_MAIN:
            self.rename_branch(self.repo.default_branch, settings.GIT_BRANCH_MAIN)
        existing_branches = [branch.name for branch in self.repo.get_branches()]
        for branch in [settings.GIT_BRANCH_PREVIEW, settings.GIT_BRANCH_RELEASE]:
            if branch not in existing_branches:
                self.create_branch(branch, settings.GIT_BRANCH_MAIN)
        return self.repo

    @retry_on_failure
    def get_branches(self) -> Iterator[Branch]:
        """
        Yield all the branches in a repo.
        """
        yield from self.get_repo().get_branches()

    def rename_branch(self, from_name: str, to_name: str) -> Branch:
        """
        Rename a git branch
        """
        return self.create_branch(to_name, from_name, delete_source=True)

    @retry_on_failure
    def create_branch(
        self,
        branch: str,
        source: str,
        delete_source=False,  # noqa: FBT002
    ) -> Branch:
        """
        Create a new git branch, and optionally delete the source branch afterward.
        """
        repo = self.get_repo()
        source_branch = repo.get_git_ref(f"heads/{source}")
        try:
            new_branch = repo.create_git_ref(
                f"refs/heads/{branch}", sha=source_branch.object.sha
            )
        except GithubException as ge:
            if ge.status == 422:  # noqa: PLR2004
                # It may already exist
                new_branch = repo.get_git_ref(f"heads/{branch}")
            else:
                raise
        if delete_source:
            source_branch.delete()
        return new_branch

    @retry_on_failure
    def upsert_content_file(
        self, website_content: WebsiteContent, **kwargs
    ) -> Commit | None:
        """
        Create or update a file in git.
        """
        destination_filepath = get_destination_filepath(
            website_content, self.site_config
        )
        if not destination_filepath:
            # No filepath, nothing to do
            return None
        repo = self.get_repo()
        data = serialize_content_to_file(
            site_config=self.site_config, website_content=website_content
        )
        git_user = self.git_user(website_content.updated_by)
        try:
            sha = repo.get_contents(destination_filepath).sha
        except:  # pylint:disable=bare-except  # noqa: E722
            return repo.create_file(
                destination_filepath,
                f"Create {destination_filepath}",
                data,
                committer=git_user,
                author=git_user,
                **kwargs,
            )
        return repo.update_file(
            destination_filepath,
            f"Update {destination_filepath}",
            data,
            sha,
            committer=git_user,
            author=git_user,
            **kwargs,
        )

    def upsert_content_files(
        self,
        query_set: WebsiteContentQuerySet | None = None,
        *,
        commit_user: User | None = None,
    ):
        """Sync batches grouped by updated_by, passing commit_user to new commits."""
        if query_set is not None:
            content_files = query_set.values_list("updated_by", flat=True).distinct()
        else:
            content_files = (
                WebsiteContent.objects.all_with_deleted()
                .filter(website=self.website)
                .values_list("updated_by", flat=True)
                .distinct()
            )
        for user_id in content_files:
            self.upsert_content_files_for_user(
                user_id, query_set, commit_user=commit_user
            )

    @retry_on_failure
    def upsert_content_files_for_user(
        self,
        user_id=None,
        query_set: WebsiteContentQuerySet | None = None,
        *,
        commit_user: User | None = None,
    ) -> Commit | None:
        """
        Upsert multiple WebsiteContent objects to GitHub in one commit,
        optionally filtering with a QuerySet.

        Use commit_user as the author and committer when provided.
        """
        unsynced_states = ContentSyncState.objects.filter(
            Q(content__website=self.website) & Q(content__updated_by=user_id)
        ).exclude(
            Q(current_checksum=F("synced_checksum"), content__deleted__isnull=True)
            & Q(synced_checksum__isnull=False)
        )
        if query_set is not None:
            unsynced_states = unsynced_states.filter(content__in=query_set)
        modified_element_list = []
        synced_results = []

        for sync_state in unsynced_states.iterator():
            content = sync_state.content
            filepath = get_destination_filepath(content, self.site_config)
            if not filepath:
                continue
            current_checksum = content.calculate_checksum()
            if sync_state.current_checksum != current_checksum:
                # sync_state.current_checksum is out of date
                sync_state.current_checksum = current_checksum
                sync_state.save()
                if (
                    current_checksum == sync_state.synced_checksum
                    and not content.deleted
                ):
                    continue
            synced_results.append(
                SyncResult(
                    sync_id=sync_state.id,
                    filepath=filepath,
                    checksum=current_checksum,
                    deleted=content.deleted is not None,
                )
            )
            data = serialize_content_to_file(
                site_config=self.site_config, website_content=content
            )
            # Add any modified files
            modified_element_list.extend(
                self.get_tree_elements(sync_state, data, filepath)
            )

        if len(modified_element_list) == 0:
            return None

        commit = self.commit_tree(
            modified_element_list,
            commit_user
            if commit_user is not None
            else User.objects.filter(id=user_id).first(),
        )

        # Save last git filepath and checksum to sync state
        for sync_result in synced_results:
            sync_state = ContentSyncState.objects.get(id=sync_result.sync_id)
            if sync_result.deleted and sync_state.content.deleted is not None:
                sync_state.content.delete(force_policy=HARD_DELETE)
            elif sync_result.deleted:
                # Restored while this sync was removing its file. Keep the
                # content, and forget the sync so the next one writes the
                # file back.
                sync_state.data = None
                sync_state.synced_checksum = None
                sync_state.save()
            else:
                sync_state.data = {GIT_DATA_FILEPATH: sync_result.filepath}
                sync_state.synced_checksum = sync_result.checksum
                sync_state.save()

        return commit

    @retry_on_failure
    def delete_content_file(self, content: WebsiteContent) -> Commit:
        """
        Delete a file from git
        """
        repo = self.get_repo()
        filepath = get_destination_filepath(content, self.site_config)
        sha = repo.get_contents(filepath).sha
        return repo.delete_file(
            filepath,
            f"Delete {filepath}",
            sha,
            committer=self.git_user(content.updated_by),
        )

    @retry_on_failure
    def merge_branches(self, from_branch: str, to_branch: str) -> Commit:
        """
        Merge one branch to another
        """
        repo = self.get_repo()
        head_sha = repo.get_branch(from_branch).commit.sha
        return repo.merge(to_branch, head_sha, f"Merge {from_branch} to {to_branch}")

    def git_user(self, user: User) -> InputGitAuthor:
        """
        Return an InputGitAuthor object to be used as a committer.
        Applies default settings for name and email if the input User is None.
        """
        name = settings.GIT_DEFAULT_USER_NAME
        email = settings.GIT_DEFAULT_USER_EMAIL
        if user:
            if features.is_enabled(features.GIT_ANONYMOUS_COMMITS):
                name = f"user_{user.id}"
            else:
                name = user.name or user.username
                email = user.email
        return InputGitAuthor(name, email)

    def get_tree_elements(
        self, sync_state: ContentSyncState, data: str, filepath: str
    ) -> list[InputGitTreeElement]:
        """
        Return the required InputGitTreeElements for a modified ContentSyncState
        """
        tree_elements = []
        # Update with the new file data only if the content isn't deleted
        if sync_state.content.deleted is None:
            tree_elements.append(InputGitTreeElement(filepath, "100644", "blob", data))
        if sync_state.data is None:
            return tree_elements
        # Remove the old filepath stored in the sync state data
        if (
            # If it has been deleted
            sync_state.content.deleted is not None
            or (
                # If it doesn't match current path
                sync_state.data.get(GIT_DATA_FILEPATH, None)
                and sync_state.data[GIT_DATA_FILEPATH] != filepath
            )
        ):
            tree_elements.append(
                InputGitTreeElement(
                    sync_state.data[GIT_DATA_FILEPATH],
                    "100644",
                    "blob",
                    sha=None,
                )
            )
        return tree_elements

    def commit_tree(self, element_list: [InputGitTreeElement], user: User) -> Commit:
        """
        Create a commit containing all the changes specified in a list of InputGitTreeElements
        """  # noqa: E501
        repo = self.get_repo()
        main_ref = repo.get_git_ref(f"heads/{settings.GIT_BRANCH_MAIN}")
        main_sha = main_ref.object.sha
        base_tree = repo.get_git_tree(main_sha)
        tree = repo.create_git_tree(element_list, base_tree)
        parent = repo.get_git_commit(main_sha)
        git_user = self.git_user(user)
        commit = repo.create_git_commit(
            "Sync all content", tree, [parent], committer=git_user, author=git_user
        )
        main_ref.edit(commit.sha)
        return commit

    def get_all_file_paths(self, path: str) -> Iterable[str]:
        """Yield all file paths in the repo"""
        for content in self.get_repo().get_contents(path):
            if content.type == "file" and content.path != "README.md":
                yield content.path
            elif content.type == "dir":
                yield from self.get_all_file_paths(content.path)

    def batch_delete_files(self, paths: list[str], user: User | None = None):
        """Batch delete multiple git files in a single commit"""
        tree_elements = [
            InputGitTreeElement(
                path,
                "100644",
                "blob",
                sha=None,
            )
            for path in paths
        ]
        if tree_elements:
            self.commit_tree(tree_elements, user)


def find_files_recursive(
    repo: Repository, path: str, file_name: str, commit: str | None = None
) -> Iterable[str]:
    """Find files recursively in a Repository"""
    file_paths = []
    contents = (
        repo.get_contents(path=path, ref=commit)
        if commit
        else repo.get_contents(path=path)
    )
    for content in contents:
        if content.type == "dir":
            file_paths.extend(
                find_files_recursive(
                    repo=repo, path=content.path, file_name=file_name, commit=commit
                )
            )
        elif file_name in str(content.name):
            file_paths.append(content.path)
    return file_paths
