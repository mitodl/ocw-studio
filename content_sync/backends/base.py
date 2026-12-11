"""Sync abstract base"""

import abc
from typing import TYPE_CHECKING, Any

from content_sync.models import ContentSyncState
from websites.site_config_api import SiteConfig

if TYPE_CHECKING:
    from users.models import User
    from websites.models import Website, WebsiteContentQuerySet


class BaseSyncBackend(abc.ABC):
    """Base class for syncing backends"""

    # Whether sync_all_content_to_backend() accepts use_batch_commits/batch_size.
    # Only GitLab can group a sync into several commits; asking any other
    # backend for it is a TypeError, so callers check this first.
    supports_batch_commits = False

    # NOTE: concrete implementations of this will probably want to
    #       initialize a client object for the backing service (e.g. ghapi)
    def __init__(self, website: Website):
        self.website = website
        self.site_config = SiteConfig(website.starter.config)

    @abc.abstractmethod
    def backend_exists(self):  # pragma: no cover
        """
        Called to determine if the website backend exists.
        """  # noqa: D401
        ...

    def file_exists(self, path: str) -> bool:
        """Return whether the sync destination already contains this file."""
        raise NotImplementedError

    def read_file(self, path: str) -> str | None:
        """Read a text file from the sync destination, returning None if missing."""
        raise NotImplementedError

    @abc.abstractmethod
    def create_website_in_backend(self):  # pragma: no cover
        """
        Called to create the website in the backend.

        An example would be creating a VCS repository.
        """  # noqa: D401
        ...

    @abc.abstractmethod
    def merge_backend_draft(self):  # pragma: no cover
        """
        Called to create a draft site in the backend.

        An example would be merging the latest commits into a VCS' preview branch.
        """  # noqa: D401
        ...

    @abc.abstractmethod
    def merge_backend_live(self):  # pragma: no cover
        """
        Called to create a live site in the backend.

        An example would be merging the latest commits into a VCS' release branch.
        """  # noqa: D401
        ...

    # NOTE: these next two could perform the same operations if the backing service
    #       supports an UPSERT type operation (GitHub does)
    @abc.abstractmethod
    def create_content_in_backend(
        self, sync_state: ContentSyncState
    ):  # pragma: no cover
        """
        Called to create a piece of content in the backend.

        An example would be commiting the contents of the WebsiteContent to the VCS repository.
        """  # noqa: D401, E501
        ...

    @abc.abstractmethod
    def update_content_in_backend(
        self, sync_state: ContentSyncState
    ):  # pragma: no cover
        """
        Called to create a piece of content in the backend.

        An example would be commiting the updated contents of the WebsiteContent to the VCS repository.
        """  # noqa: D401, E501
        ...

    @abc.abstractmethod
    def delete_content_in_backend(
        self, sync_state: ContentSyncState
    ):  # pragma: no cover
        """
        Called to delete a piece of content in the backend.

        An example would be making a commit to delete content in the VCS repository.
        """  # noqa: D401
        ...

    # NOTE: This will be fired for every piece of content that is created, changed, or deleted in the database  # noqa: E501
    #       See content_sync/signals.py for details.
    def sync_content_to_backend(self, sync_state: ContentSyncState):
        """Sync a given piece of content given its ContentSyncState"""
        if not sync_state.synced_checksum:
            self.create_content_in_backend(sync_state)
        elif sync_state.content.deleted:
            self.delete_content_in_backend(sync_state)
        else:
            self.update_content_in_backend(sync_state)

    @abc.abstractmethod
    def delete_orphaned_content_in_backend(self, *, commit_user: User | None = None):
        """Delete any git repo files without corresponding WebsiteContent objects"""
        ...

    def sync_all_content_to_backend(
        self,
        query_set: WebsiteContentQuerySet | None = None,
        *,
        commit_user: User | None = None,
    ):
        """Sync all content for the website, optionally filtering based on a WebsiteContentQuerySet"""  # noqa: E501
        if commit_user is not None:
            msg = "This backend does not support overriding the commit user."
            raise NotImplementedError(msg)
        sync_states = ContentSyncState.objects.filter(content__website=self.website)
        if query_set is not None:
            sync_states = sync_states.filter(content__in=query_set)
        for sync_state in sync_states:
            self.sync_content_to_backend(sync_state)

    @abc.abstractmethod
    def create_content_in_db(self, data: Any):  # pragma: no cover
        """
        Called to create a piece of content in the database.

        An example would be taking a VCS commit/file object and writing it to the database.
        """  # noqa: D401, E501
        ...

    @abc.abstractmethod
    def update_content_in_db(self, data: Any):  # pragma: no cover
        """
        Called to update a piece of content in the database.

        An example would be taking a VCS commit/file object and writing the updates to the database.
        """  # noqa: D401, E501
        ...

    @abc.abstractmethod
    def delete_content_in_db(self, data: Any):  # pragma: no cover
        """
        Called to create a piece of content in the database.

        An example would be deleting the content from the database if it doesn't exist in the VCS repository.
        """  # noqa: D401, E501
        ...

    @abc.abstractmethod
    def sync_all_content_to_db(
        self, ref: str | None = None, path: str | None = None
    ) -> list[int]:  # pragma: no cover
        """
        Sync all content from the backend to the application database.

        An example would be walking content in the VCS repository
        and creating/updating/deleting corresponding WebsiteContent/ContentSyncState
        records in the database.
        """
        ...
