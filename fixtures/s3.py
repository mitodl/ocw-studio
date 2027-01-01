"""Fake S3 for tests: a moto bucket, and a recorder of the requests boto3 sends"""

import boto3
import pytest
from botocore.client import BaseClient
from botocore.config import Config
from botocore.exceptions import ClientError
from moto import mock_aws


class S3Requests:
    """
    The S3 requests sent during a test, with the option to refuse or answer some.

    This sits below boto3's client, resource and managed transfers, so a test
    reads the same whichever of them the code under test uses.
    """

    def __init__(self):
        self.log = []
        self.handlers = {}

    def calls(self, operation):
        """Return the parameters of every request made for an operation"""
        return [params for name, params in self.log if name == operation]

    def on(self, operation, handler):
        """
        Pass an operation's parameters to a handler before it is sent.

        The handler can raise, return a response to use in place of the real one,
        or return None to let the request through.
        """
        self.handlers[operation] = handler

    def refuse(self, operation, key=None, code="AccessDenied"):
        """Fail an operation, for one key or for all of them"""

        def handler(params):
            if key is None or params.get("Key") == key:
                raise ClientError({"Error": {"Code": code}}, operation)

        self.on(operation, handler)

    @property
    def copies(self):
        """The (source key, destination key) of every copy, in order"""
        return [
            (source_key(params["CopySource"]), params["Key"])
            for params in self.calls("CopyObject")
        ]

    @property
    def deleted(self):
        """Every key asked to be deleted, singly or in a batch, in order"""
        keys = []
        for operation, params in self.log:
            if operation == "DeleteObject":
                keys.append(params["Key"])
            elif operation == "DeleteObjects":
                keys.extend(item["Key"] for item in params["Delete"]["Objects"])
        return keys


def source_key(copy_source):
    """Return the key of a CopySource, which is a dict or a 'bucket/key' string"""
    if isinstance(copy_source, dict):
        return copy_source["Key"]
    return copy_source.split("/", 1)[1]


class Storage:
    """A bucket in moto, with shortcuts for what tests check in it"""

    def __init__(self, client, name):
        self.client = client
        self.name = name

    def put(self, key, body=b"content", **extra):
        """Store an object"""
        self.client.put_object(Bucket=self.name, Key=key, Body=body, **extra)

    def head(self, key):
        """Return an object's headers"""
        return self.client.head_object(Bucket=self.name, Key=key)

    def read(self, key):
        """Return an object's bytes"""
        return self.client.get_object(Bucket=self.name, Key=key)["Body"].read()

    def keys(self):
        """Return every key in the bucket"""
        pages = self.client.get_paginator("list_objects_v2").paginate(Bucket=self.name)
        return {item["Key"] for page in pages for item in page.get("Contents", [])}

    def contents(self):
        """Return the bytes of every object, by key"""
        keys = self.keys()
        return {key: self.read(key) for key in keys}

    def is_public(self, key):
        """Return whether anyone can read an object through its ACL"""
        acl = self.client.get_object_acl(Bucket=self.name, Key=key)
        return any(
            grant["Permission"] == "READ"
            and grant["Grantee"].get("URI", "").endswith("/AllUsers")
            for grant in acl["Grants"]
        )


@pytest.fixture
def s3_requests(monkeypatch, make_bucket):  # noqa: ARG001
    """
    Record S3 requests, and let a test refuse or answer them.

    This needs moto even if the test has no bucket. Without it, boto3 looks for
    credentials on the network, and requests a test does not answer are sent.
    """
    send = BaseClient._make_api_call  # noqa: SLF001
    requests = S3Requests()

    def record(client, operation, params):
        # Copied because botocore rewrites CopySource into a string in place
        requests.log.append((operation, dict(params)))
        handler = requests.handlers.get(operation)
        response = handler(params) if handler else None
        return send(client, operation, params) if response is None else response

    monkeypatch.setattr(BaseClient, "_make_api_call", record)
    return requests


@pytest.fixture
def make_bucket(settings):
    """Return a function that creates a bucket in moto"""
    # In dev, boto3 is pointed at the docker compose S3 server, which moto does
    # not intercept
    settings.ENVIRONMENT = "test"
    settings.AWS_S3_ENDPOINT_URL = None
    settings.AWS_ACCESS_KEY_ID = "testing"
    settings.AWS_SECRET_ACCESS_KEY = "testing"  # pragma: allowlist secret  # noqa: S105

    with mock_aws():
        # moto returns the wrong checksum for a file uploaded in parts, so tests
        # that read one back must not check it
        config = Config(response_checksum_validation="when_required")
        client = boto3.client("s3", region_name="us-east-1", config=config)

        def create(name):
            client.create_bucket(Bucket=name)
            return Storage(client, name)

        yield create


@pytest.fixture
def storage(settings, make_bucket):
    """Create the storage bucket in moto"""
    settings.AWS_STORAGE_BUCKET_NAME = "storage-bucket"
    return make_bucket(settings.AWS_STORAGE_BUCKET_NAME)
