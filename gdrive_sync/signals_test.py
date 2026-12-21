"""gdrive_sync.signals tests"""

import pytest

from gdrive_sync.factories import DriveFileFactory


@pytest.mark.django_db
def test_delete_from_s3(mocker):
    """Deleting a DriveFile should also delete it from S3"""
    mock_delete_s3_objects = mocker.patch("gdrive_sync.signals.delete_s3_objects")
    drive_file = DriveFileFactory.create()
    drive_file.delete()
    mock_delete_s3_objects.delay.assert_called_once_with(drive_file.s3_key)


@pytest.mark.django_db
@pytest.mark.parametrize("s3_key", [None, ""])
def test_delete_without_s3_key(mocker, s3_key):
    """A DriveFile without a key has no S3 object to delete."""
    delete = mocker.patch("gdrive_sync.signals.delete_s3_objects")
    DriveFileFactory.create(s3_key=s3_key).delete()
    delete.delay.assert_not_called()
