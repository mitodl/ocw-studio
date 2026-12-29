"""S3 utility functions"""

from itertools import batched
from typing import IO, TYPE_CHECKING

import boto3
from boto3.s3.transfer import TransferConfig
from botocore.exceptions import ClientError
from django.conf import settings
from s3transfer.exceptions import S3CopyFailedError

from main.constants import DEV_ENDPOINT_URL
from main.utils import is_dev

if TYPE_CHECKING:
    from collections.abc import Iterable, Iterator

# What a failed copy can raise. S3CopyFailedError, for a file that changes while
# it is copied in parts, is not a ClientError.
S3_COPY_ERRORS = (ClientError, S3CopyFailedError)

PUBLIC_READ = {"ACL": "public-read"}

UPLOAD_CONFIG = TransferConfig(
    multipart_chunksize=64 * 1024 * 1024,  # 64 MB chunks
    max_concurrency=5,
)

# The most keys S3 accepts in one delete request
DELETE_BATCH_SIZE = 1000


class S3Bucket:
    """
    The files in one S3 bucket, the storage bucket by default.

    Keys are used exactly as given. Some stored files have a key that starts with
    a slash, so a caller holding a path, such as WebsiteContent.file, has to strip
    it. S3 errors reach the caller.
    """

    def __init__(self, name: str | None = None, client=None):
        """Use the storage bucket and a new client unless given others"""
        self.name = name or settings.AWS_STORAGE_BUCKET_NAME
        self.client = client or get_boto3_client("s3")

    def copy(self, source_key: str, dest_key: str) -> None:
        """Copy a file within this bucket and make the copy public"""
        self.copy_to(self.name, source_key, dest_key)

    def copy_to(self, bucket_name: str, source_key: str, dest_key: str) -> None:
        """Copy a file to another bucket and make the copy public"""
        # The managed copy works in parts, since S3 refuses to copy more than 5 GB
        # in one request. It keeps the file's content type and disposition.
        self.client.copy(
            {"Bucket": self.name, "Key": source_key}, bucket_name, dest_key, PUBLIC_READ
        )

    def move(self, source_key: str, dest_key: str) -> None:
        """Move a file within this bucket and make it public"""
        if source_key == dest_key:
            # S3 accepts a copy of a large file onto itself, and the delete would
            # then remove the only one
            msg = f"Cannot move {source_key} to the same key."
            raise ValueError(msg)
        self.copy(source_key, dest_key)
        self.delete(source_key)

    def delete(self, key: str) -> None:
        """Delete a file. Deleting one that does not exist is not an error."""
        self.client.delete_object(Bucket=self.name, Key=key)

    def delete_many(self, keys: Iterable[str]) -> list[str]:
        """Delete files and return the keys S3 confirmed it deleted"""
        deleted = []
        for batch in batched(keys, DELETE_BATCH_SIZE, strict=False):
            response = self.client.delete_objects(
                Bucket=self.name, Delete={"Objects": [{"Key": key} for key in batch]}
            )
            deleted.extend(item["Key"] for item in response.get("Deleted", []))
        return deleted

    def exists(self, key: str) -> bool:
        """Return whether a file exists. A refused lookup raises."""
        try:
            self._head(key)
        except ClientError as exc:
            if exc.response["Error"]["Code"] in ("404", "NoSuchKey"):
                return False
            raise
        return True

    def size(self, key: str) -> int:
        """Return a file's size in bytes"""
        return self._head(key)["ContentLength"]

    def content_type(self, key: str) -> str:
        """Return a file's content type"""
        return self._head(key)["ContentType"]

    def keys(self, prefix: str) -> Iterator[str]:
        """Yield every key that starts with the prefix"""
        paginator = self.client.get_paginator("list_objects_v2")
        for page in paginator.paginate(Bucket=self.name, Prefix=prefix):
            for item in page.get("Contents", []):
                yield item["Key"]

    def upload(
        self, fileobj: IO[bytes], key: str, *, content_type: str, attachment=False
    ) -> None:
        """
        Upload a public file.

        An attachment is downloaded by browsers instead of opened.
        """
        extra_args = {**PUBLIC_READ, "ContentType": content_type}
        if attachment:
            extra_args["ContentDisposition"] = "attachment"
        self.client.upload_fileobj(
            fileobj, self.name, key, ExtraArgs=extra_args, Config=UPLOAD_CONFIG
        )

    def download(self, key: str, fileobj: IO[bytes]) -> None:
        """Write a file's content to a file object"""
        self.client.download_fileobj(self.name, key, fileobj)

    def _head(self, key: str) -> dict:
        """Return a file's headers"""
        return self.client.head_object(Bucket=self.name, Key=key)


def get_s3_endpoint_url():
    """
    Get the S3 endpoint to use, or None for real AWS.

    AWS_S3_ENDPOINT_URL wins wherever it is set, in any environment. The
    DEV_ENDPOINT_URL fallback is the docker-compose Minio container's static
    IP, which only exists in that setup -- anywhere else running a local S3
    emulator has to say where it is, or pipeline steps and resource checks
    hang against an address that never answers.

    Everything that needs the endpoint goes through here. It was previously
    spelled out separately in four places, and fixing them one at a time meant
    each pipeline failed in turn.
    """
    return settings.AWS_S3_ENDPOINT_URL or (DEV_ENDPOINT_URL if is_dev() else None)


def get_boto3_options(extra_options=None):
    """
    Provides default boto3 options, connecting to Minio if the environment is dev

    Args:
        extra_options (dict): (Optional) Extra options to append

    Returns:
        dict: A dictionary of options to initialize an s3 resource or client with
    """  # noqa: D401
    options = {
        "aws_access_key_id": settings.AWS_ACCESS_KEY_ID,
        "aws_secret_access_key": settings.AWS_SECRET_ACCESS_KEY,
    }
    endpoint_url = get_s3_endpoint_url()
    if endpoint_url:
        options["endpoint_url"] = endpoint_url
    if extra_options:
        options.update(extra_options)
    return options


def get_boto3_resource(service_type, extra_options=None):
    """
    Provides an S3 resource

    Args:
        service_type (string): The AWS service_type to initialize the resource with
        extra_options (dict): (Optional) Extra options to initialize the resource with

    Returns:
        s3.ServiceResource: An S3 resource
    """  # noqa: D401
    return boto3.resource(service_type, **get_boto3_options(extra_options))


def get_boto3_client(service_type, extra_options=None):
    """
    Provides an S3 client

    Args:
        service_type (string): The AWS service_type to initialize the resource with
        extra_options (dict): (Optional) Extra options to initialize the resource with

    Returns:
        s3.Client: An S3 client
    """  # noqa: D401
    return boto3.client(service_type, **get_boto3_options(extra_options))


def get_s3_object_and_read(obj, iteration=0):
    """
    Attempts to read S3 data, and tries again up to MAX_S3_GET_ITERATIONS if it encounters an error.
    This helps to prevent read timeout errors from stopping sync.

    Args:
        obj (s3.ObjectSummary): The S3 ObjectSummary we are trying to read
        iteration (int): A number tracking how many times this function has been run

    Returns:
        bytes: The contents of a json file read from S3
    """  # noqa: D401, E501
    try:
        return obj.get()["Body"].read()
    except Exception:  # pylint: disable=broad-except
        if iteration < settings.MAX_S3_GET_ITERATIONS:
            return get_s3_object_and_read(obj, iteration + 1)
        else:
            raise
