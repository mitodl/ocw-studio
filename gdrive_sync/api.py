"""Google Drive API functions"""

import io
import json
import logging
import os
from copy import deepcopy
from pathlib import Path
from typing import TYPE_CHECKING

from boto3.s3.transfer import TransferConfig
from django.conf import settings
from django.core.management import CommandError
from django.db import transaction
from django.utils.text import slugify
from google.oauth2.service_account import (  # pylint:disable=no-name-in-module
    Credentials as ServiceAccountCredentials,
)
from googleapiclient.discovery import Resource, build
from googleapiclient.http import MediaIoBaseDownload
from pypdf import PdfReader
from pypdf.errors import PdfReadError

from content_sync.api import get_sync_backend
from content_sync.decorators import retry_on_failure
from gdrive_sync.constants import (
    DRIVE_FILE_CREATED_TIME,
    DRIVE_FILE_DOWNLOAD_LINK,
    DRIVE_FILE_ID,
    DRIVE_FILE_MD5_CHECKSUM,
    DRIVE_FILE_MIME_TYPE,
    DRIVE_FILE_MODIFIED_TIME,
    DRIVE_FILE_NAME,
    DRIVE_FILE_SIZE,
    DRIVE_FOLDER_FILES,
    DRIVE_FOLDER_FILES_FINAL,
    DRIVE_FOLDER_VIDEOS_FINAL,
    DRIVE_MIMETYPE_FOLDER,
    VALID_TEXT_FILE_TYPES,
    DriveFileStatus,
    WebsiteSyncStatus,
)
from gdrive_sync.models import DriveFile
from main.s3_utils import get_boto3_resource
from videos.api import create_media_convert_job
from videos.caption_filenames import (
    CAPTIONS,
    TRANSCRIPT,
    caption_file_kind,
    find_video_for_caption,
    relation_field,
)
from videos.constants import CAPTION_FILE_EXTENSIONS, VideoJobStatus, VideoStatus
from videos.models import Video, VideoJob
from websites.api import (
    auto_link_video_captions_transcript,
    get_valid_new_filename,
    merge_caption_resources,
    sync_website_content_references,
)
from websites.constants import (
    CONTENT_TYPE_RESOURCE,
    RESOURCE_TYPE_DOCUMENT,
    RESOURCE_TYPE_IMAGE,
    RESOURCE_TYPE_OTHER,
    RESOURCE_TYPE_VIDEO,
)
from websites.models import Website, WebsiteContent
from websites.site_config_api import SiteConfig
from websites.utils import (
    get_dict_query_field,
    get_valid_base_filename,
    relation_text_ids,
)

if TYPE_CHECKING:
    from collections.abc import Iterable
    from datetime import datetime

    from users.models import User

log = logging.getLogger(__name__)


class GDriveStreamReader:
    """Read a Gdrive media file as bytes via the API"""

    def __init__(self, drive_file: DriveFile):
        """Initialize the object with a DriveFile"""
        self.service = get_drive_service()
        self.request = self.service.files().get_media(
            fileId=drive_file.file_id, supportsAllDrives=True
        )
        self.fh = io.BytesIO()
        self.downloader = MediaIoBaseDownload(self.fh, self.request)
        self.done = False

    def read(self, amount: int | None = None):
        """Read and return the next chunk of bytes from the GDrive file"""
        if amount:
            # Make sure the chunksize is the same as what's requested by boto3
            self.downloader._chunksize = (  # noqa: SLF001
                amount  # pylint:disable=protected-access
            )
        if self.done is False:
            self.fh.seek(0)
            self.fh.truncate()
            _, self.done = self.downloader.next_chunk()
            self.fh.seek(0)
            return self.fh.read()
        return b""


def get_drive_service() -> Resource:
    """Return a Google Drive service Resource"""
    key = json.loads(settings.DRIVE_SERVICE_ACCOUNT_CREDS)
    creds = ServiceAccountCredentials.from_service_account_info(
        key, scopes=["https://www.googleapis.com/auth/drive"]
    )
    return build("drive", "v3", credentials=creds, cache_discovery=False)


def query_files(query: str, fields: str) -> Iterable[dict]:
    """
    Get a list of Google Drive files filtered by an optional query and drive id.
    """
    service = get_drive_service()
    extra_kwargs = {}
    if settings.DRIVE_SHARED_ID:
        extra_kwargs["driveId"] = settings.DRIVE_SHARED_ID
        extra_kwargs["corpora"] = "drive"

    extra_kwargs["q"] = query
    next_token = "initial"  # noqa: S105
    while next_token is not None:
        file_response = (
            service.files()
            .list(
                supportsAllDrives=True,
                includeItemsFromAllDrives=True,
                fields=fields,
                **extra_kwargs,
            )
            .execute()
        )
        next_token = file_response.get("nextPageToken", None)
        if next_token:
            extra_kwargs["pageToken"] = next_token
        else:
            extra_kwargs.pop("pageToken", None)
        yield from file_response["files"]


def _get_or_create_drive_file(
    file_obj: dict,
    drive_path: str,
    website: Website,
    sync_date: datetime | None,
    replace_file: bool = True,  # noqa: FBT001, FBT002
) -> DriveFile | None:
    """
    Determines if `file_obj` is a new or updated file and returns a new or updated
    DriveFile respectively.
    Returns None if no change is detected.
    """  # noqa: D401
    existing_file_same_id = DriveFile.objects.filter(
        file_id=file_obj.get(DRIVE_FILE_ID)
    ).first()
    if (
        existing_file_same_id
        and existing_file_same_id.checksum == file_obj.get(DRIVE_FILE_MD5_CHECKSUM, "")
        and existing_file_same_id.name == file_obj.get(DRIVE_FILE_NAME, "")
        and existing_file_same_id.status
        in (
            DriveFileStatus.COMPLETE,
            DriveFileStatus.UPLOADING,
            DriveFileStatus.UPLOAD_COMPLETE,
        )
    ):
        # For inexplicable reasons, sometimes Google Drive continuously updates
        # the modifiedTime of files, so only update the DriveFile if the checksum or name changed,  # noqa: E501
        # and the status indicates that the file processing is not complete or in progress.  # noqa: E501
        return None

    file_data = {
        "drive_path": drive_path,
        "name": file_obj.get(DRIVE_FILE_NAME),
        "website": website,
        "mime_type": file_obj.get(DRIVE_FILE_MIME_TYPE),
        "checksum": file_obj.get(DRIVE_FILE_MD5_CHECKSUM),
        "modified_time": file_obj.get(DRIVE_FILE_MODIFIED_TIME),
        "created_time": file_obj.get(DRIVE_FILE_CREATED_TIME),
        "size": file_obj.get(DRIVE_FILE_SIZE),
        "download_link": file_obj.get(DRIVE_FILE_DOWNLOAD_LINK),
        "sync_error": None,
        "sync_dt": sync_date,
    }

    if existing_file_same_id:
        for k, v in file_data.items():
            setattr(existing_file_same_id, k, v)
        existing_file_same_id.save()
        drive_file = existing_file_same_id
    else:
        existing_file_same_path = DriveFile.objects.filter(
            drive_path=drive_path,
            name=file_obj.get(DRIVE_FILE_NAME),
            website=website,
        ).first()

        file_data.update({"file_id": file_obj.get(DRIVE_FILE_ID)})

        if replace_file and existing_file_same_path:
            file_data["resource_id"] = existing_file_same_path.resource_id
            key = existing_file_same_path.s3_key
            if key and not existing_file_same_path.is_video():
                shared = (
                    DriveFile.objects.filter(s3_key=key)
                    .exclude(pk=existing_file_same_path.pk)
                    .exists()
                    or WebsiteContent.objects.filter(file__in=[key, f"/{key}"])
                    .exclude(pk=existing_file_same_path.resource_id)
                    .exists()
                )
                if not shared:
                    file_data["s3_key"] = key
                # Keep the delete signal from removing the shared or reused object.
                existing_file_same_path.s3_key = None
            existing_file_same_path.resource = None
            existing_file_same_path.save()
            delete_drive_file(existing_file_same_path, sync_date)

        drive_file = DriveFile.objects.create(**file_data)
    return drive_file


def get_parent_tree(parents):
    """Return a list of parent folders"""
    service = get_drive_service()
    tree = []  # Result
    while True:
        folder = (
            service.files()
            .get(supportsAllDrives=True, fileId=parents[0], fields="id, name, parents")
            .execute()
        )
        tree.insert(0, {"id": parents[0], "name": folder.get("name")})
        parents = folder.get("parents")
        if not parents:
            break
    return tree[1:]  # first one is the drive


def process_file_result(
    file_obj: dict,
    website: Website,
    sync_date: datetime | None = None,
    *,
    replace_file: bool | None = True,
) -> DriveFile | None:
    """
    Convert an API file response into a DriveFile object.

    Args:
        file_obj (dict): A GDrive file object.
        sync_date (datetime, optional): Time of sync. Defaults to None.
        replace_file (bool, optional):
            Whether or not to replace the file that has the same internal path as file_obj.
            Defaults to True.

    Returns:
        Optional[DriveFile]: A DriveFile object that corresponds to `file_obj`.
            None for files that are ineligible or have not changed.
    """  # noqa: E501
    parents = file_obj.get("parents")
    if parents:
        folder_tree = get_parent_tree(parents)
        if len(folder_tree) < 2 or (  # noqa: PLR2004
            settings.DRIVE_UPLOADS_PARENT_FOLDER_ID
            and (
                settings.DRIVE_UPLOADS_PARENT_FOLDER_ID
                not in [folder["id"] for folder in folder_tree]
            )
        ):
            return None

        folder_names = [folder["name"] for folder in folder_tree]
        in_video_folder = DRIVE_FOLDER_VIDEOS_FINAL in folder_names
        in_file_folder = DRIVE_FOLDER_FILES_FINAL in folder_names
        is_video = file_obj[DRIVE_FILE_MIME_TYPE].lower().startswith("video/")
        processable = (
            ((in_video_folder and is_video) or in_file_folder)
            and file_obj.get(DRIVE_FILE_DOWNLOAD_LINK) is not None
            and file_obj.get(DRIVE_FILE_MD5_CHECKSUM) is not None
        )

        if website and processable:
            drive_path = "/".join([folder.get("name") for folder in folder_tree])
            return _get_or_create_drive_file(
                file_obj=file_obj,
                drive_path=drive_path,
                website=website,
                sync_date=sync_date,
                replace_file=replace_file,
            )
    return None


@retry_on_failure
def stream_to_s3(drive_file: DriveFile):
    """Stream a Google Drive file to S3"""
    try:
        s3 = get_boto3_resource("s3")
        bucket_name = settings.AWS_STORAGE_BUCKET_NAME
        bucket = s3.Bucket(bucket_name)
        if not drive_file.s3_key:
            drive_file.s3_key = drive_file.get_valid_s3_key()
        drive_file.update_status(DriveFileStatus.UPLOADING)
        extra_args = {"ContentType": drive_file.mime_type, "ACL": "public-read"}

        if drive_file.mime_type.startswith("video/"):
            extra_args["ContentDisposition"] = "attachment"

        config = TransferConfig(
            multipart_chunksize=64 * 1024 * 1024,  # 64 MB chunks
            max_concurrency=5,
        )
        bucket.upload_fileobj(
            Fileobj=GDriveStreamReader(drive_file),
            Key=drive_file.s3_key,
            ExtraArgs=extra_args,
            Config=config,
        )
        drive_file.update_status(DriveFileStatus.UPLOAD_COMPLETE)
    except Exception as exc:
        log.exception(
            "An error occurred uploading Google Drive file %s to S3",
            drive_file.name,
        )
        drive_file.sync_error = f"An error occurred uploading Google Drive file {drive_file.name} to S3: {exc}"  # noqa: E501
        drive_file.update_status(DriveFileStatus.UPLOAD_FAILED)
        raise


def create_gdrive_folders(website_short_id: str) -> bool:
    """Create gdrive folder for website if it doesn't already exist"""
    folder_created = False
    service = get_drive_service()
    base_query = "mimeType = 'application/vnd.google-apps.folder' and not trashed and "
    query = f"{base_query}name = '{website_short_id}'"

    fields = "nextPageToken, files(id, name, parents)"
    folders = list(query_files(query=query, fields=fields))

    if settings.DRIVE_UPLOADS_PARENT_FOLDER_ID:
        filtered_folders = []
        for folder in folders:
            ancestors = get_parent_tree(folder["parents"])

            if settings.DRIVE_UPLOADS_PARENT_FOLDER_ID in [
                ancestor["id"] for ancestor in ancestors
            ]:
                filtered_folders.append(folder)

    else:
        filtered_folders = folders

    if len(filtered_folders) == 0:
        folder_metadata = {
            "name": website_short_id,
            "mimeType": DRIVE_MIMETYPE_FOLDER,
        }
        if settings.DRIVE_UPLOADS_PARENT_FOLDER_ID:
            folder_metadata["parents"] = [settings.DRIVE_UPLOADS_PARENT_FOLDER_ID]
        else:
            folder_metadata["parents"] = [settings.DRIVE_SHARED_ID]

        folder = (
            service.files()
            .create(supportsAllDrives=True, body=folder_metadata, fields="id")
            .execute()
        )
        folder_created = True
    else:
        folder = filtered_folders[0]

    Website.objects.filter(short_id=website_short_id).update(gdrive_folder=folder["id"])

    for subfolder in [
        DRIVE_FOLDER_FILES,
        DRIVE_FOLDER_FILES_FINAL,
        DRIVE_FOLDER_VIDEOS_FINAL,
    ]:
        query = f"{base_query}name = '{subfolder}' and parents = '{folder['id']}'"
        folders = list(query_files(query=query, fields=fields))
        if len(folders) == 0:
            folder_metadata = {
                "name": subfolder,
                "mimeType": DRIVE_MIMETYPE_FOLDER,
                "parents": [folder["id"]],
            }
            service.files().create(
                supportsAllDrives=True, body=folder_metadata, fields="id"
            ).execute()
            folder_created = True
    return folder_created


def get_s3_content_type(key: str) -> str:
    """Return the S3 object content_type"""
    s3 = get_boto3_resource("s3")
    bucket = s3.Bucket(name=settings.AWS_STORAGE_BUCKET_NAME)
    return bucket.Object(key).content_type


def get_resource_type(drive_file: DriveFile) -> str:
    """Guess the resource type from S3 content_type or extension"""
    content_type = get_s3_content_type(drive_file.s3_key)
    _, extension = os.path.splitext(drive_file.s3_key)  # noqa: PTH122
    if content_type.startswith("image"):
        return RESOURCE_TYPE_IMAGE
    if (
        content_type.startswith("video")
        and DRIVE_FOLDER_VIDEOS_FINAL in drive_file.drive_path
    ):
        return RESOURCE_TYPE_VIDEO
    # WebVTT captions get an S3 content_type starting with "text", which would
    # otherwise match the generic document check below and misclassify them.
    if extension.lstrip(".").lower() in CAPTION_FILE_EXTENSIONS:
        return RESOURCE_TYPE_OTHER
    if content_type.startswith("text") or extension in VALID_TEXT_FILE_TYPES:
        return RESOURCE_TYPE_DOCUMENT
    return RESOURCE_TYPE_OTHER


def is_gdrive_enabled():
    """Determine if Gdrive integration is enabled via required settings"""
    return (
        settings.DRIVE_SHARED_ID is not None and len(settings.DRIVE_SHARED_ID) > 0
    ) and (settings.DRIVE_SERVICE_ACCOUNT_CREDS is not None)


def gdrive_root_url():
    """Get the root url of the Google Drive"""
    if is_gdrive_enabled():
        folder = (
            f"{settings.DRIVE_UPLOADS_PARENT_FOLDER_ID or settings.DRIVE_SHARED_ID}/"
        )
        return f"https://drive.google.com/drive/folders/{folder}"
    return None


def walk_gdrive_folder(folder_id: str, fields: str) -> Iterable[dict]:
    """Yield a list of all files under a Google Drive folder and its subfolders"""
    query = f'parents = "{folder_id}" and not trashed'
    drive_results = query_files(query=query, fields=fields)
    for result in drive_results:
        if result["mimeType"] != DRIVE_MIMETYPE_FOLDER:
            yield result
        else:
            yield from walk_gdrive_folder(result["id"], fields)


def get_pdf_title(drive_file: DriveFile) -> str:
    """Get the title of a PDF from its metadata, if available"""
    with io.BytesIO(GDriveStreamReader(drive_file).read()) as pdf_file:
        pdf_reader = PdfReader(pdf_file)
        pdf_metadata = pdf_reader.metadata
        if pdf_metadata and "/Title" in pdf_metadata and pdf_metadata["/Title"] != "":
            return pdf_metadata["/Title"]
        return drive_file.name


def _link_video_caption_transcript_resources(resource: WebsiteContent) -> None:
    """
    Ensure ``video_captions_resources`` / ``video_transcript_resources`` relation
    fields are kept in sync after a gdrive resource is created or updated.

    - If *resource* is a Video, add the caption and transcript files whose
      names match it (see ``videos.caption_filenames``), keeping existing links.
    - If *resource* is a caption or transcript file, add it to the Video
      resource its name matches.

    Only ``_resources`` relation fields are written; legacy ``_file`` fields in
    stored metadata are left untouched.
    """
    resource_type = (resource.metadata or {}).get("resourcetype")

    if resource_type == RESOURCE_TYPE_VIDEO:
        auto_link_video_captions_transcript(resource)
        sync_website_content_references(resource)
        return
    match = find_video_for_caption(resource)
    if match:
        video_resource, resource_field = match
        _link_resource_to_video(resource, video_resource, resource_field)


def _link_resource_to_video(
    resource: WebsiteContent,
    video_resource: WebsiteContent,
    resource_field: str,
) -> None:
    """Add a caption/transcript resource to the relation at the dotted
    ``resource_field`` path of a video resource's metadata.
    """
    metadata = deepcopy(
        video_resource.metadata if isinstance(video_resource.metadata, dict) else {}
    )
    if not merge_caption_resources(
        metadata, video_resource.website, resource_field, [resource]
    ):
        return
    video_resource.metadata = metadata
    video_resource.save()
    sync_website_content_references(video_resource)


@transaction.atomic
def create_gdrive_resource_content(drive_file: DriveFile, user_pk=None):
    """Create a WebsiteContent resource from a Google Drive file"""
    try:
        resource_type = get_resource_type(drive_file)
        resource = drive_file.resource
        basename, extension = os.path.splitext(drive_file.name)  # noqa: PTH122
        basename = f"{basename}_{extension.lstrip('.')}"
        if not resource:
            site_config = SiteConfig(drive_file.website.starter.config)
            config_item = site_config.find_item_by_name(name=CONTENT_TYPE_RESOURCE)
            dirpath = config_item.file_target if config_item else None

            filename = get_valid_new_filename(
                website_pk=drive_file.website.pk,
                dirpath=dirpath,
                filename_base=slugify(
                    get_valid_base_filename(basename, CONTENT_TYPE_RESOURCE),
                    allow_unicode=True,
                ),
            )
            resource_type_fields = {
                "file_type": drive_file.mime_type,
                "file_size": drive_file.size,
                **dict.fromkeys(settings.RESOURCE_TYPE_FIELDS, resource_type),
            }

            # Transcript filenames carry language/locale info (e.g.
            # "lecture1_transcript-fr.pdf") that a PDF's own internal title
            # metadata doesn't, so use the filename directly for those instead.
            resource_title = (
                get_pdf_title(drive_file)
                if extension.lower() == ".pdf"
                and "_transcript" not in drive_file.name.lower()
                else drive_file.name
            )

            ownership_fields = {}
            if user_pk:
                ownership_fields = {
                    "owner_id": user_pk,
                    "updated_by_id": user_pk,
                }

            resource = WebsiteContent.objects.create(
                website=drive_file.website,
                title=resource_title,
                file=drive_file.s3_key,
                type=CONTENT_TYPE_RESOURCE,
                is_page_content=True,
                dirpath=dirpath,
                filename=filename,
                metadata={
                    **SiteConfig(
                        drive_file.website.starter.config
                    ).generate_item_metadata(
                        CONTENT_TYPE_RESOURCE,
                        cls=WebsiteContent,
                        use_defaults=True,
                        values=resource_type_fields,
                        website_name=drive_file.website.name,
                    )
                },
                **ownership_fields,
            )
        else:
            resource.file = drive_file.s3_key
            if resource.metadata.get("file_size") != drive_file.size:
                resource.metadata["file_size"] = drive_file.size
            if (
                extension.lower() == ".pdf"
                and "_transcript" not in drive_file.name.lower()
            ):
                # update resource title if PDF metadata contains title
                pdf_title = get_pdf_title(drive_file)
                if pdf_title != drive_file.name:
                    resource.title = pdf_title
            resource.save()
        drive_file.resource = resource
        drive_file.update_status(DriveFileStatus.COMPLETE)
        _link_video_caption_transcript_resources(resource)
    except PdfReadError:
        log.exception(
            "Could not create a resource from Google Drive file %s because it is not a valid PDF",  # noqa: E501
            drive_file.file_id,
        )
        drive_file.sync_error = f"Could not create a resource from Google Drive file {drive_file.name} because it is not a valid PDF"  # noqa: E501
        drive_file.update_status(DriveFileStatus.FAILED)
    except:  # pylint:disable=bare-except  # noqa: E722
        log.exception("Error creating resource for drive file %s", drive_file.file_id)
        drive_file.sync_error = (
            f"Could not create a resource from Google Drive file {drive_file.name}"
        )
        drive_file.update_status(DriveFileStatus.FAILED)


@retry_on_failure
def transcode_gdrive_video(drive_file: DriveFile):
    """Create a MediaConvert transcode job and Video object for the given drive file id if one doesn't already exist"""  # noqa: E501
    if settings.AWS_ACCOUNT_ID and settings.AWS_REGION and settings.AWS_ROLE_NAME:
        video, _ = Video.objects.get_or_create(
            source_key=drive_file.s3_key,
            website=drive_file.website,
            defaults={"status": VideoStatus.CREATED},
        )
        prior_job = (
            VideoJob.objects.filter(video=video)
            .exclude(status__in=(VideoJobStatus.FAILED, VideoJobStatus.COMPLETE))
            .first()
        )
        if prior_job:
            # Don't start another transcode job if there's a prior one that hasn't failed/completed yet  # noqa: E501
            return
        try:
            drive_file.video = video
            drive_file.save()
            create_media_convert_job(video)
        except Exception as exc:
            log.exception("Error creating transcode job for %s", video.source_key)
            video.status = VideoStatus.FAILED
            video.save()
            drive_file.sync_error = f"Error transcoding video {drive_file.name}: {exc}"
            drive_file.save()
            raise


UNLINKED_CAPTION_WARNING = (
    "{name} matches no video. Start the name with the video's file name, "
    "for example {example}."
)
UNLINKED_CAPTION_EXAMPLES = {
    CAPTIONS: "lecture-1_captions-es.vtt",
    TRANSCRIPT: "lecture-1_transcript-es.pdf",
}


def _linked_caption_ids(website: Website) -> set[str]:
    """Return the ids in every Video resource's caption and transcript lists"""
    linked = set()
    videos = WebsiteContent.objects.filter(
        website=website,
        **{
            get_dict_query_field(
                "metadata", settings.FIELD_RESOURCETYPE
            ): RESOURCE_TYPE_VIDEO
        },
    )
    for video in videos:
        for field in (relation_field(CAPTIONS), relation_field(TRANSCRIPT)):
            linked.update(relation_text_ids(video.metadata, field))
    return linked


def unlinked_caption_warnings(website: Website) -> list[str]:
    """
    Return a warning for each Drive caption or transcript file in the site that
    no Video resource links, ordered by Drive name.
    """
    linked = _linked_caption_ids(website)
    drive_files = DriveFile.objects.filter(
        website=website, resource__isnull=False, resource__deleted__isnull=True
    ).select_related("resource")
    warnings = []
    for drive_file in sorted(drive_files, key=lambda df: (df.name, df.file_id)):
        kind = caption_file_kind(drive_file.name)
        if kind and str(drive_file.resource.text_id) not in linked:
            warnings.append(
                UNLINKED_CAPTION_WARNING.format(
                    name=drive_file.name, example=UNLINKED_CAPTION_EXAMPLES[kind]
                )
            )
    return warnings


def update_sync_status(website: Website, sync_datetime: datetime):
    """Update the Google Drive sync status based on DriveFile statuses and sync errors"""  # noqa: E501
    drive_files = DriveFile.objects.filter(website=website, sync_dt=sync_datetime)
    resources = []
    errors = []
    statuses = []

    for drive_file in drive_files:
        statuses.append(drive_file.status)
        if drive_file.resource is not None:
            resources.append(drive_file.resource_id)
        if drive_file.sync_error is not None:
            errors.append(drive_file.sync_error)
    if (
        list(set(statuses)) == [DriveFileStatus.COMPLETE]
        and not errors
        and not website.sync_errors
    ):  # Resources created for all DriveFiles, no website errors
        new_status = WebsiteSyncStatus.COMPLETE
    elif (
        drive_files.count() == 0 and not website.sync_errors
    ):  # There was nothing to sync
        new_status = WebsiteSyncStatus.COMPLETE
    elif not resources or (resources and len(drive_files) == len(errors)):  # All failed
        new_status = WebsiteSyncStatus.FAILED
    else:  # Some failed, some did not
        new_status = WebsiteSyncStatus.ERRORS
        log.error(new_status)
    website.sync_status = new_status
    # Warnings are added after the status is worked out, so alone they leave
    # the sync Complete
    website.sync_errors = (
        (website.sync_errors or []) + errors + unlinked_caption_warnings(website)
    )
    website.save()


def _get_drive_file_to_rename(resource: WebsiteContent) -> DriveFile:
    """Return the resource's Drive file, if its key is one the site publishes."""
    drive_file = DriveFile.objects.get(resource=resource)
    if drive_file.is_video():
        msg = (
            "Renaming videos is not supported. This would rename the original file "
            "from Google Drive, which is never published."
        )
        raise ValueError(msg)
    folder = f"{resource.website.s3_path}/"
    if not drive_file.s3_key.startswith(folder):
        msg = (
            f"Not renaming {drive_file.s3_key}. It is outside {folder}, "
            "the only folder this site publishes."
        )
        raise ValueError(msg)
    return drive_file


def _check_rename_filename(
    source: WebsiteContent, destination: WebsiteContent | None, filename: str
):
    """Check the page filename constraint before renaming or deleting anything."""
    if not source.is_page_content:
        return
    excluded_pks = [source.pk, destination.pk] if destination else [source.pk]
    holder = (
        WebsiteContent.all_objects.filter(
            website=source.website,
            dirpath=source.dirpath,
            filename=filename,
            is_page_content=True,
        )
        .exclude(pk__in=excluded_pks)
        .first()
    )
    if holder:
        state = "awaiting deletion from Git" if holder.deleted else "in use"
        msg = f"Filename {filename} belongs to {holder.text_id}, which is {state}."
        raise ValueError(msg)


@transaction.atomic
def rename_file(obj_text_id, obj_new_filename, *, commit_user: User | None = None):
    """Rename an S3 file, attributing it and any destination deletion to the user."""
    if settings.CONTENT_SYNC_BACKEND and commit_user is None:
        msg = "--user is required when Git sync is enabled."
        raise CommandError(msg)

    obj = WebsiteContent.objects.get(text_id=obj_text_id)
    site = obj.website
    df = _get_drive_file_to_rename(obj)
    # slugify just the provided name and then make the extensions lowercase
    filepath = Path(obj_new_filename)
    suffixes = "".join(filepath.suffixes)
    basename = slugify(obj_new_filename.removesuffix(suffixes), allow_unicode=True)
    if not basename or not filepath.suffix[1:].strip():
        msg = "New filename must include a name and an extension."
        raise ValueError(msg)

    s3 = get_boto3_resource("s3")
    new_filename = basename + suffixes.lower()
    filename = Path(new_filename).stem
    df_path = df.s3_key.split("/")
    df_path[-1] = new_filename
    new_key = "/".join(df_path)
    destinations = list(
        WebsiteContent.objects.filter(file__in=[new_key, f"/{new_key}"])
    )
    destination = destinations[0] if destinations else None
    if destination:
        if len(destinations) > 1 or destination.website_id != site.pk:
            holders = [(d.website.name, d.text_id) for d in destinations]
            msg = f"Destination file is shared or belongs to another website: {holders}"
            raise ValueError(msg)
        if destination == obj:
            msg = "New filename is the same as the existing filename."
            raise ValueError(msg)
        dependencies = list(destination.referencing_content.all())
        if not dependencies:
            dependencies = DriveFile.get_resource_dependencies(
                site, destination.text_id
            )
        if dependencies:
            raise ValueError(
                "Not renaming file due to dependencies in existing content: "
                + str(dependencies)
            )

    _check_rename_filename(obj, destination, filename)
    if destination:
        log.info("Found existing file with same name. Overwriting it.")
        destination.delete()
        if settings.CONTENT_SYNC_BACKEND:
            # Sync the deletion now to free the destination filename before saving
            get_sync_backend(site).sync_all_content_to_backend(
                query_set=WebsiteContent.deleted_objects.filter(pk=destination.pk),
                commit_user=commit_user,
            )

    DriveFile.objects.filter(s3_key=new_key).exclude(pk=df.pk).update(s3_key=None)
    old_key = df.s3_key
    df.s3_key = new_key
    obj.file = new_key
    obj.filename = filename
    obj.updated_by = commit_user or obj.updated_by
    df.save()
    obj.save()

    s3.Object(settings.AWS_STORAGE_BUCKET_NAME, new_key).copy_from(
        ACL="public-read",
        CopySource=settings.AWS_STORAGE_BUCKET_NAME + "/" + old_key,
    )
    s3.Object(settings.AWS_STORAGE_BUCKET_NAME, old_key).delete()


def find_missing_files(
    gDriveFiles: Iterable[dict], website: Website
) -> Iterable[DriveFile]:
    """
    Finds files that exist in the database but not in gDriveFiles. Uses the file_id attribute.

    Args:
        gDriveFiles (Iterable[Dict]): List of GDrive files, as returned by the files API.
        website (Website): The website being synced.

    Returns:
        Iterable[DriveFile]: DriveFile objects that exist in our database but not in `gDriveFiles`.
    """  # noqa: D401, E501
    gdrive_file_ids = [f["id"] for f in gDriveFiles]
    drive_files = DriveFile.objects.filter(website=website)
    return [file for file in drive_files if file.file_id not in gdrive_file_ids]


def delete_drive_file(drive_file: DriveFile, sync_datetime: datetime, user_pk=None):
    """
    Deletes `drive_file` only if it is not being used in a page type content.

    Args:
        drive_file (DriveFile): A drive file.
    """  # noqa: D401
    dependencies = drive_file.get_content_dependencies()

    if dependencies:
        error_message = f"Cannot delete file {drive_file} because it is being used by {dependencies}."  # noqa: E501
        log.info(error_message)
        drive_file.sync_error = error_message
        drive_file.sync_dt = sync_datetime
        drive_file.save()
        return

    log.info("Deleting file %s", drive_file)

    if drive_file.resource:
        if user_pk:
            drive_file.resource.updated_by_id = user_pk
        log.info("Deleting resource %s", drive_file.resource)
        drive_file.resource.delete()

    if drive_file.video:
        log.info("Deleting video %s", drive_file.video)
        drive_file.video.delete()

    drive_file.delete()
