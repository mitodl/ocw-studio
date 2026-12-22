"""Git attribution for rename_by_text_id overwrites."""  # noqa: INP001

import pytest
from django.core.management import CommandError, call_command

from gdrive_sync.factories import DriveFileFactory
from users.factories import UserFactory
from websites.constants import CONTENT_TYPE_RESOURCE
from websites.factories import WebsiteContentFactory, WebsiteFactory

pytestmark = pytest.mark.django_db


@pytest.fixture
def overwrite(settings, mocker):
    """Set up a rename that replaces an unused resource."""
    settings.AWS_STORAGE_BUCKET_NAME = "test-bucket"
    settings.CONTENT_SYNC_BACKEND = "content_sync.backends.github.GithubBackend"
    mocker.patch("gdrive_sync.api.get_boto3_resource")
    backend = mocker.patch("gdrive_sync.api.get_sync_backend")
    site = WebsiteFactory.create()
    source = WebsiteContentFactory.create(
        website=site,
        type=CONTENT_TYPE_RESOURCE,
        is_page_content=True,
        file=f"{site.s3_path}/old.pdf",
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
    return source, destination, backend


def test_only_destination_deletion_is_attributed_to_operator(overwrite):
    """The operator gets credit for the deletion and no other pending changes."""
    source, destination, backend = overwrite
    operator = UserFactory.create()
    WebsiteContentFactory.create(website=source.website).delete()

    call_command(
        "rename_by_text_id",
        text_id=source.text_id,
        new_filename="new.pdf",
        user=operator.email,
    )

    backend.assert_called_once_with(source.website)
    sync = backend.return_value.sync_all_content_to_backend
    sync.assert_called_once()
    assert sync.call_args.kwargs["commit_user"] == operator
    assert list(sync.call_args.kwargs["query_set"]) == [destination]
    destination.refresh_from_db()
    assert destination.updated_by == source.website.owner


@pytest.mark.parametrize(
    "email", [None, "", "unknown@example.com", "inactive@example.com"]
)
def test_overwrite_requires_active_user_before_deletion(overwrite, email):
    """Reject missing or invalid attribution before deleting the destination."""
    source, destination, backend = overwrite
    UserFactory.create(email="inactive@example.com", is_active=False)
    options = {"user": email} if email is not None else {}

    with pytest.raises(CommandError, match="--user"):
        call_command(
            "rename_by_text_id",
            text_id=source.text_id,
            new_filename="new.pdf",
            **options,
        )

    backend.assert_not_called()
    destination.refresh_from_db()
    assert destination.deleted is None


def test_invalid_user_is_rejected_without_overwrite(overwrite):
    """Catch a mistyped user even when no Git sync is needed."""
    source, _, _ = overwrite

    with pytest.raises(CommandError, match="--user"):
        call_command(
            "rename_by_text_id",
            text_id=source.text_id,
            new_filename="unused.pdf",
            user="unknown@example.com",
        )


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
