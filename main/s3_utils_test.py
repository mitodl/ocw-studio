"""Tests for s3_utils"""

from io import BytesIO

import boto3
import pytest
from botocore.exceptions import ClientError
from s3transfer.exceptions import S3CopyFailedError

from main.constants import DEV_ENDPOINT_URL
from main.s3_utils import (
    S3_COPY_ERRORS,
    S3Bucket,
    get_boto3_options,
    get_s3_endpoint_url,
)

SMALL = b"small file"
# boto3 copies and uploads anything over 8 MB in parts
LARGE = b"x" * (9 * 1024 * 1024)


def test_boto3_options_use_configured_endpoint(settings):
    """AWS_S3_ENDPOINT_URL should override the compose-era default"""
    settings.ENVIRONMENT = "dev"
    settings.AWS_S3_ENDPOINT_URL = "http://rustfs.local-infra.svc.cluster.local:9000"
    assert (
        get_boto3_options()["endpoint_url"]
        == "http://rustfs.local-infra.svc.cluster.local:9000"
    )


def test_boto3_options_dev_fallback(settings):
    """Without AWS_S3_ENDPOINT_URL, dev still points at the compose Minio IP"""
    settings.ENVIRONMENT = "dev"
    settings.AWS_S3_ENDPOINT_URL = None
    assert get_boto3_options()["endpoint_url"] == "http://10.1.0.100:9000"


def test_boto3_options_endpoint_outside_dev(settings):
    """A configured endpoint applies in any environment, not just dev"""
    settings.ENVIRONMENT = "production"
    settings.AWS_S3_ENDPOINT_URL = "https://s3.example.test"
    assert get_boto3_options()["endpoint_url"] == "https://s3.example.test"


def test_boto3_options_no_endpoint_outside_dev(settings):
    """Non-dev environments with no override talk to real AWS"""
    settings.ENVIRONMENT = "production"
    settings.AWS_S3_ENDPOINT_URL = None
    assert "endpoint_url" not in get_boto3_options()


def test_boto3_options_use_configured_credentials(settings):
    """Studio should use its own AWS keys, not whatever boto3 finds"""
    settings.AWS_ACCESS_KEY_ID = "studio-key"
    settings.AWS_SECRET_ACCESS_KEY = "studio-secret"  # pragma: allowlist secret  # noqa: S105
    options = get_boto3_options()
    assert options["aws_access_key_id"] == settings.AWS_ACCESS_KEY_ID
    assert options["aws_secret_access_key"] == settings.AWS_SECRET_ACCESS_KEY


@pytest.mark.parametrize(
    ("configured", "environment", "expected"),
    [
        ("https://s3.example.test", "dev", "https://s3.example.test"),
        ("https://s3.example.test", "production", "https://s3.example.test"),
        (None, "dev", DEV_ENDPOINT_URL),
        (None, "production", None),
    ],
)
def test_get_s3_endpoint_url(settings, configured, environment, expected):
    """A configured endpoint always wins, and only dev has a fallback"""
    settings.AWS_S3_ENDPOINT_URL = configured
    settings.ENVIRONMENT = environment
    assert get_s3_endpoint_url() == expected


def test_bucket_defaults(settings, s3_requests, storage):
    """The bucket name and endpoint should come from the current settings"""
    storage.put("a.pdf")
    assert S3Bucket().name == storage.name
    assert S3Bucket().exists("a.pdf")
    assert s3_requests.calls("HeadObject")[0]["Bucket"] == storage.name
    assert S3Bucket("other-bucket").name == "other-bucket"
    assert S3Bucket(client=storage.client).client is storage.client

    settings.AWS_S3_ENDPOINT_URL = "https://s3.example.test"
    assert S3Bucket().client.meta.endpoint_url == "https://s3.example.test"


@pytest.mark.parametrize(("name", "setting"), [(None, None), ("", "storage-bucket")])
def test_bucket_without_a_name(settings, name, setting):
    """An unset setting or an empty name should fail, not use another bucket"""
    settings.AWS_STORAGE_BUCKET_NAME = setting
    with pytest.raises(ValueError, match="bucket name"):
        S3Bucket(name)


@pytest.mark.parametrize("body", [SMALL, LARGE], ids=["small", "large"])
def test_copy(storage, body):
    """A copy should be public and keep the file's content, type and disposition"""
    storage.put("a.mp4", body, ContentType="video/mp4", ContentDisposition="attachment")
    S3Bucket().copy("a.mp4", "b.mp4")
    assert storage.contents() == {"a.mp4": body, "b.mp4": body}
    assert storage.head("b.mp4")["ContentType"] == "video/mp4"
    assert storage.head("b.mp4")["ContentDisposition"] == "attachment"
    assert storage.is_public("b.mp4")


def test_copy_and_move_without_public_access(storage):
    """A caller can leave the new file private, even if the original is public"""
    storage.put("a.pdf", SMALL, ACL="public-read")
    S3Bucket().copy("a.pdf", "b.pdf", public=False)
    S3Bucket().move("a.pdf", "c.pdf", public=False)
    assert storage.contents() == {"b.pdf": SMALL, "c.pdf": SMALL}
    assert not storage.is_public("b.pdf")
    assert not storage.is_public("c.pdf")


def test_copy_key_with_special_characters(storage):
    """Spaces, plus signs, accents and percent signs belong to the key"""
    key = "a/Größe +1 %20.pdf"
    storage.put(key, b"right")
    storage.put("a/Größe  1  .pdf", b"wrong")
    S3Bucket().copy(key, "copy.pdf")
    assert storage.read("copy.pdf") == b"right"


def test_copy_to(storage, make_bucket):
    """A copy to another bucket should leave this one alone"""
    other = make_bucket("other-bucket")
    storage.put("a.pdf", SMALL)
    S3Bucket().copy_to(other.name, "a.pdf", "b.pdf")
    assert other.contents() == {"b.pdf": SMALL}
    assert other.is_public("b.pdf")
    assert storage.keys() == {"a.pdf"}


def test_copy_to_an_unset_bucket(storage):
    """An unset bucket setting should fail, not copy within this bucket"""
    storage.put("a.pdf")
    with pytest.raises(TypeError):
        S3Bucket().copy_to(None, "a.pdf", "b.pdf")
    assert storage.keys() == {"a.pdf"}


@pytest.mark.parametrize("body", [b"", SMALL, LARGE], ids=["empty", "small", "large"])
def test_move(storage, body):
    """A moved file should only be at its new key"""
    storage.put("a.pdf", body)
    S3Bucket().move("a.pdf", "b.pdf")
    assert storage.contents() == {"b.pdf": body}


@pytest.mark.parametrize("body", [SMALL, LARGE], ids=["small", "large"])
def test_move_to_the_same_key(storage, s3_requests, body):
    """
    Moving a file onto itself should be refused before anything is sent. S3 accepts
    such a copy for a large file, and the delete would then remove the only one.
    """
    storage.put("a.pdf", body)
    with pytest.raises(ValueError, match="same key"):
        S3Bucket().move("a.pdf", "a.pdf")
    assert s3_requests.calls("HeadObject") == []
    assert s3_requests.deleted == []
    assert storage.contents() == {"a.pdf": body}


def test_move_a_missing_file(storage, s3_requests):
    """Nothing should be created or deleted"""
    storage.put("other.pdf")
    with pytest.raises(ClientError):
        S3Bucket().move("a.pdf", "b.pdf")
    assert storage.keys() == {"other.pdf"}
    assert s3_requests.deleted == []


def test_move_keeps_the_file_when_the_copy_fails_partway(storage, s3_requests):
    """The original should only be deleted after a complete copy"""
    storage.put("a.mp4", LARGE)
    s3_requests.refuse("UploadPartCopy")
    with pytest.raises(ClientError):
        S3Bucket().move("a.mp4", "b.mp4")
    assert storage.contents() == {"a.mp4": LARGE}
    assert s3_requests.deleted == []


def test_copy_errors():
    """Callers that carry on after a failed copy need both of the errors it raises"""
    assert set(S3_COPY_ERRORS) == {ClientError, S3CopyFailedError}


def test_keys_are_used_exactly_as_given(storage):
    """A leading slash is part of the key, since some stored files have one"""
    storage.put("/a.pdf", b"with slash", ContentType="text/plain")
    storage.put("a.pdf", b"without", ContentType="application/pdf")
    bucket = S3Bucket()
    assert bucket.size("/a.pdf") == len(b"with slash")
    assert bucket.size("a.pdf") == len(b"without")
    assert bucket.content_type("/a.pdf") == "text/plain"
    assert list(bucket.keys("/")) == ["/a.pdf"]

    downloaded = BytesIO()
    bucket.download("/a.pdf", downloaded)
    assert downloaded.getvalue() == b"with slash"

    bucket.move("/a.pdf", "/b.pdf")
    assert storage.contents() == {"/b.pdf": b"with slash", "a.pdf": b"without"}
    assert not bucket.exists("b.pdf")
    bucket.delete("/a.pdf")
    bucket.delete_many(["/a.pdf"])
    bucket.upload(BytesIO(b"new"), "/a.pdf", content_type="text/plain")
    assert storage.read("/a.pdf") == b"new"
    assert storage.read("a.pdf") == b"without"


def test_delete(storage):
    """Only that file should be deleted"""
    storage.put("a.pdf")
    storage.put("a.pdf.bak")
    S3Bucket().delete("a.pdf")
    assert storage.keys() == {"a.pdf.bak"}


def test_delete_refused(storage, s3_requests):
    """A refusal should reach the caller"""
    storage.put("a.pdf")
    s3_requests.refuse("DeleteObject")
    with pytest.raises(ClientError):
        S3Bucket().delete("a.pdf")


def test_delete_many(storage, s3_requests):
    """Files should be deleted 1,000 at a time, the most S3 accepts"""
    keys = [f"{number}.pdf" for number in range(1001)]
    for key in keys:
        storage.put(key)
    storage.put("kept.pdf")

    assert sorted(S3Bucket().delete_many(iter(keys))) == sorted(keys)

    assert storage.keys() == {"kept.pdf"}
    batches = s3_requests.calls("DeleteObjects")
    assert [len(batch["Delete"]["Objects"]) for batch in batches] == [1000, 1]


def test_delete_many_returns_only_confirmed_keys(storage, s3_requests):
    """A key that S3 refused to delete should be left out"""
    s3_requests.on(
        "DeleteObjects",
        lambda _: {
            "Deleted": [{"Key": "a.pdf"}],
            "Errors": [{"Key": "b.pdf", "Code": "AccessDenied"}],
        },
    )
    assert S3Bucket().delete_many(["a.pdf", "b.pdf"]) == ["a.pdf"]


def test_delete_many_without_keys(storage, s3_requests):
    """S3 rejects an empty list, so nothing should be sent"""
    assert S3Bucket().delete_many([]) == []
    assert s3_requests.calls("DeleteObjects") == []


def test_exists(storage):
    """An empty file exists, and a longer key does not count"""
    storage.put("empty.pdf", b"")
    storage.put("a.pdf.bak")
    assert S3Bucket().exists("empty.pdf")
    assert not S3Bucket().exists("a.pdf")


@pytest.mark.parametrize("code", ["404", "NoSuchKey"])
def test_exists_not_found(storage, s3_requests, code):
    """Both codes S3 uses for a missing file mean it does not exist"""
    s3_requests.refuse("HeadObject", code=code)
    assert not S3Bucket().exists("a.pdf")


def test_exists_refused(storage, s3_requests):
    """A refused lookup does not mean the file is missing"""
    s3_requests.refuse("HeadObject", code="403")
    with pytest.raises(ClientError):
        S3Bucket().exists("a.pdf")


def test_size_and_content_type(storage):
    """Both should come from the stored file, and an empty one has size 0"""
    storage.put("a.vtt", b"WEBVTT", ContentType="text/vtt")
    storage.put("empty.pdf", b"")
    assert S3Bucket().size("a.vtt") == len(b"WEBVTT")
    assert S3Bucket().content_type("a.vtt") == "text/vtt"
    assert S3Bucket().size("empty.pdf") == 0
    for lookup in (S3Bucket().size, S3Bucket().content_type):
        with pytest.raises(ClientError):
            lookup("missing.pdf")


def test_keys(storage):
    """Every key with the prefix should be listed, past the first page of 1,000"""
    keys = {f"courses/a/{number}.pdf" for number in range(1001)}
    for key in keys:
        storage.put(key)
    storage.put("courses/b/other.pdf")
    listed = list(S3Bucket().keys("courses/a/"))
    assert len(listed) == len(keys)
    assert set(listed) == keys
    assert list(S3Bucket().keys("courses/c/")) == []


@pytest.mark.parametrize("attachment", [True, False])
@pytest.mark.parametrize("body", [SMALL, LARGE], ids=["small", "large"])
def test_upload(storage, attachment, body):
    """An uploaded file should be public and have its type"""
    S3Bucket().upload(
        BytesIO(body), "a.mp4", content_type="video/mp4", attachment=attachment
    )
    assert storage.contents() == {"a.mp4": body}
    headers = storage.head("a.mp4")
    assert headers["ContentType"] == "video/mp4"
    assert headers.get("ContentDisposition") == ("attachment" if attachment else None)
    assert storage.is_public("a.mp4")


def test_upload_without_type_or_public_access(storage):
    """A caller can leave both to S3's defaults"""
    S3Bucket().upload(BytesIO(SMALL), "a.vtt", public=False)
    assert storage.contents() == {"a.vtt": SMALL}
    assert storage.head("a.vtt")["ContentType"] == "binary/octet-stream"
    assert not storage.is_public("a.vtt")


def test_upload_transfer_settings(storage, mocker):
    """Large files should go up in 64 MB parts, five at a time"""
    transfer_manager = mocker.spy(boto3.s3.inject, "create_transfer_manager")
    S3Bucket().upload(BytesIO(SMALL), "a.mp4", content_type="video/mp4")
    config = transfer_manager.call_args.args[1]
    assert config.multipart_chunksize == 64 * 1024 * 1024
    assert config.max_request_concurrency == 5


def test_download(storage):
    """The file should be written to the given object"""
    storage.put("a.pdf", LARGE)
    downloaded = BytesIO()
    S3Bucket().download("a.pdf", downloaded)
    assert downloaded.getvalue() == LARGE
    with pytest.raises(ClientError):
        S3Bucket().download("missing.pdf", BytesIO())
