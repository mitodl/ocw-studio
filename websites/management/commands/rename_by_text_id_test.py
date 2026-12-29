"""User attribution for rename_by_text_id."""  # noqa: INP001

import pytest
from django.core.management import CommandError, call_command

from gdrive_sync.factories import DriveFileFactory
from users.factories import UserFactory
from websites.constants import CONTENT_TYPE_RESOURCE
from websites.factories import WebsiteContentFactory, WebsiteFactory

pytestmark = pytest.mark.django_db


@pytest.fixture
def overwrite(settings, mocker, storage):
    """Set up a rename that replaces an unused resource."""
    settings.CONTENT_SYNC_BACKEND = "content_sync.backends.github.GithubBackend"
    backend = mocker.patch("gdrive_sync.api.get_sync_backend")
    site = WebsiteFactory.create()
    source = WebsiteContentFactory.create(
        website=site,
        type=CONTENT_TYPE_RESOURCE,
        is_page_content=True,
        file=f"{site.s3_path}/old.pdf",
        updated_by=site.owner,
    )
    DriveFileFactory.create(website=site, resource=source, s3_key=source.file.name)
    destination = WebsiteContentFactory.create(
        website=site,
        type=CONTENT_TYPE_RESOURCE,
        is_page_content=True,
        dirpath=source.dirpath,
        file=f"{site.s3_path}/new.pdf",
        updated_by=site.owner,
    )
    storage.put(source.file.name, b"source")
    storage.put(destination.file.name, b"destination")
    return source, destination, backend


def test_deletion_and_rename_are_attributed_to_commit_user(overwrite):
    """The commit user gets credit for the overwrite and no other pending changes."""
    source, destination, backend = overwrite
    commit_user = UserFactory.create()
    WebsiteContentFactory.create(website=source.website).delete()

    call_command(
        "rename_by_text_id",
        text_id=source.text_id,
        new_filename="new.pdf",
        user=commit_user.email,
    )

    backend.assert_called_once_with(source.website)
    sync = backend.return_value.sync_all_content_to_backend
    sync.assert_called_once()
    assert sync.call_args.kwargs["commit_user"] == commit_user
    assert list(sync.call_args.kwargs["query_set"]) == [destination]
    destination.refresh_from_db()
    assert destination.updated_by == source.website.owner
    source.refresh_from_db()
    assert source.updated_by == commit_user


def test_rename_records_commit_user_without_syncing(overwrite):
    """The next sync can attribute the pending rename to the supplied user."""
    source, _, backend = overwrite
    commit_user = UserFactory.create()

    call_command(
        "rename_by_text_id",
        text_id=source.text_id,
        new_filename="unused.pdf",
        user=commit_user.email,
    )

    source.refresh_from_db()
    assert source.updated_by == commit_user
    backend.assert_not_called()


def test_rename_without_git_sync_preserves_editor(overwrite, settings):
    """Omitting --user keeps the existing editor when Git sync is disabled."""
    settings.CONTENT_SYNC_BACKEND = ""
    source, _, backend = overwrite

    call_command("rename_by_text_id", text_id=source.text_id, new_filename="unused.pdf")

    source.refresh_from_db()
    assert source.updated_by == source.website.owner
    backend.assert_not_called()


@pytest.mark.parametrize(
    "new_filename", ["new.pdf", "unused.pdf"], ids=["overwrite", "rename"]
)
@pytest.mark.parametrize(
    "email", [None, "", "unknown@example.com", "inactive@example.com"]
)
def test_rename_requires_active_user_when_git_enabled(overwrite, email, new_filename):
    """Reject missing or invalid attribution before renaming or deleting anything."""
    source, destination, backend = overwrite
    UserFactory.create(email="inactive@example.com", is_active=False)
    options = {"user": email} if email is not None else {}

    with pytest.raises(CommandError, match="--user"):
        call_command(
            "rename_by_text_id",
            text_id=source.text_id,
            new_filename=new_filename,
            **options,
        )

    backend.assert_not_called()
    destination.refresh_from_db()
    assert destination.deleted is None


@pytest.mark.parametrize(
    "new_filename", ["new.pdf", "new.txt"], ids=["overwrite", "rename"]
)
@pytest.mark.parametrize(
    ("deleted", "state"), [(False, "in use"), (True, "awaiting deletion")]
)
def test_rename_rejects_filename_held_by_another_resource(
    overwrite, deleted, state, new_filename
):
    """Reject a filename clash with or without an overwrite."""
    source, destination, backend = overwrite
    holder = WebsiteContentFactory.create(
        website=source.website,
        type=CONTENT_TYPE_RESOURCE,
        is_page_content=True,
        dirpath=source.dirpath,
        filename="new",
    )
    if deleted:
        holder.delete()

    with pytest.raises(ValueError, match=f"{holder.text_id}, which is {state}"):
        call_command(
            "rename_by_text_id",
            text_id=source.text_id,
            new_filename=new_filename,
            user=UserFactory.create().email,
        )

    backend.assert_not_called()
    destination.refresh_from_db()
    assert destination.deleted is None
