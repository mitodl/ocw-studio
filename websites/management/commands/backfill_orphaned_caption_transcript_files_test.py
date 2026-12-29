"""Tests for the backfill_orphaned_caption_transcript_files management command"""  # noqa: INP001

import importlib
from io import StringIO

import pytest
from botocore.exceptions import ClientError
from django.core.management import call_command
from django.db import connection
from django.test.utils import CaptureQueriesContext

from websites.constants import CONTENT_FILENAME_MAX_LEN, CONTENT_TITLE_MAX_LEN
from websites.factories import (
    WebsiteContentFactory,
    WebsiteFactory,
    WebsiteStarterFactory,
)
from websites.models import WebsiteContent

pytestmark = pytest.mark.django_db


class TransientS3Error(Exception):
    """Simulates a transient S3 failure (e.g. throttling) mid-run."""


def _run(**kwargs):
    """Invoke the command, returning captured stdout."""
    out = StringIO()
    call_command("backfill_orphaned_caption_transcript_files", stdout=out, **kwargs)
    return out.getvalue()


def test_removes_empty_string_leftovers(storage):
    """Empty-string _file values are removed with no resource created."""
    video = WebsiteContentFactory.create(
        filename="lecture1_mp4",
        metadata={
            "resourcetype": "Video",
            "video_files": {
                "video_captions_file": "",
                "video_transcript_file": "",
            },
        },
    )

    _run()

    video.refresh_from_db()
    vf = video.metadata["video_files"]
    assert "video_captions_file" not in vf
    assert "video_transcript_file" not in vf
    assert "video_captions_resources" not in vf
    assert "video_transcript_resources" not in vf


def test_creates_resource_for_existing_s3_object(storage):
    """A real orphan path with an existing S3 object gets a new resource created."""
    website = WebsiteFactory.create()
    caption_key = f"courses/{website.name}/1AbCdEf_transcript.webvtt"
    storage.put(caption_key, b"WEBVTT")

    video = WebsiteContentFactory.create(
        website=website,
        filename="lecture1_mp4",
        dirpath="content/resources",
        title="Lecture 1",
        metadata={
            "resourcetype": "Video",
            "video_files": {"video_captions_file": f"/{caption_key}"},
        },
    )

    _run()

    video.refresh_from_db()
    vf = video.metadata["video_files"]
    assert "video_captions_file" not in vf
    resources = vf["video_captions_resources"]
    assert resources["website"] == website.name
    assert len(resources["content"]) == 1

    created = WebsiteContent.objects.get(text_id=resources["content"][0])
    # Named with GDrive's convention: the video's base stem ("lecture1_mp4" ->
    # "lecture1") plus the suffix plus the real extension. This is what makes
    # the resource discoverable by the auto-link and 3Play gate lookups, which
    # both search the "{base_stem}_captions" prefix.
    assert created.filename == "lecture1_captions_webvtt"
    assert created.dirpath == "content/resources"
    assert created.file.name == caption_key
    assert created.metadata["resourcetype"] == "Other"
    assert created.metadata["file"] == f"/{caption_key}"
    # Schema-defaulted metadata (from the site config, same as GDrive sync
    # uses), not just the bare {file, resourcetype} shape.
    assert created.metadata["file_type"] == "application/x-subrip"
    assert created.metadata["file_size"] == len(b"WEBVTT")
    assert created.metadata["license"] == "default_license_specificed_in_config"


def test_created_resource_relation_fields_use_widget_shape(storage, ocw_course_config):
    """A resource this command creates is editable in the CMS afterwards.

    Its own blank relation fields have to carry the widget's shape, not a
    bare container, or the content form rejects them as a type error and
    reports a false required-field error that blocks every save.
    """
    website = WebsiteFactory.create(
        starter=WebsiteStarterFactory.create(config=ocw_course_config)
    )
    caption_key = f"courses/{website.name}/1AbCdEf_transcript.webvtt"
    storage.put(caption_key, b"WEBVTT")
    video = WebsiteContentFactory.create(
        website=website,
        filename="lecture1_mp4",
        dirpath="content/resources",
        title="Lecture 1",
        metadata={
            "resourcetype": "Video",
            "video_files": {"video_captions_file": f"/{caption_key}"},
        },
    )

    _run()

    video.refresh_from_db()
    created = WebsiteContent.objects.get(
        text_id=video.metadata["video_files"]["video_captions_resources"]["content"][0]
    )
    for field in ("video_captions_resources", "video_transcript_resources"):
        assert created.metadata["video_files"][field] == {
            "content": [],
            "website": website.name,
        }


def test_backfill_names_resource_after_extensionless_video(storage):
    """A video name with no extension names the created resource after the full name"""
    website = WebsiteFactory.create()
    caption_key = f"courses/{website.name}/1AbCdEf_transcript.vtt"
    storage.put(caption_key, b"WEBVTT")

    video = WebsiteContentFactory.create(
        website=website,
        filename="mitesd_932s06_lec03",
        dirpath="content/resources",
        metadata={
            "resourcetype": "Video",
            "video_files": {"video_captions_file": f"/{caption_key}"},
        },
    )

    _run()

    video.refresh_from_db()
    resources = video.metadata["video_files"]["video_captions_resources"]
    created = WebsiteContent.objects.get(text_id=resources["content"][0])
    assert created.filename == "mitesd_932s06_lec03_captions_vtt"


def test_converts_url_path_relative_orphan_to_storage_key(storage):
    """An orphan path stored relative to url_path is looked up via s3_path.

    Regression test for hq#12436: the legacy _file path is relative to the
    publish bucket (prefixed by url_path), not the storage bucket (prefixed
    by s3_path). When the two differ, the raw path must be converted before
    any S3 lookup or resource creation, or an object that genuinely exists
    gets reported as missing and left orphaned.
    """
    website = WebsiteFactory.create()
    assert website.url_path != website.s3_path  # sanity: factory defaults differ

    storage_key = f"{website.s3_path}/1AbCdEf_transcript.webvtt"
    storage.put(storage_key, b"WEBVTT")

    orphan_path = f"/{website.url_path}/1AbCdEf_transcript.webvtt"
    video = WebsiteContentFactory.create(
        website=website,
        filename="lecture1_mp4",
        dirpath="content/resources",
        metadata={
            "resourcetype": "Video",
            "video_files": {"video_captions_file": orphan_path},
        },
    )

    output = _run()

    assert "Skipping missing S3 object" not in output
    video.refresh_from_db()
    vf = video.metadata["video_files"]
    assert "video_captions_file" not in vf
    resources = vf["video_captions_resources"]
    assert len(resources["content"]) == 1

    created = WebsiteContent.objects.get(text_id=resources["content"][0])
    assert created.file.name == storage_key
    assert created.metadata["file"] == orphan_path


def test_reuses_existing_resource_via_corrected_storage_key(storage):
    """An orphan path resolves to an existing resource keyed by s3_path.

    Same hq#12436 scenario as above, but the resource already exists (e.g.
    created by a prior GDrive sync, which always keys new uploads by
    s3_path) rather than needing to be created fresh.
    """
    website = WebsiteFactory.create()
    storage_key = f"{website.s3_path}/1AbCdEf_transcript.webvtt"
    already_linked = WebsiteContentFactory.create(
        website=website,
        filename="lecture1_captions_webvtt",
        file=storage_key,
    )

    orphan_path = f"/{website.url_path}/1AbCdEf_transcript.webvtt"
    video = WebsiteContentFactory.create(
        website=website,
        filename="lecture1_mp4",
        dirpath="content/resources",
        metadata={
            "resourcetype": "Video",
            "video_files": {"video_captions_file": orphan_path},
        },
    )

    _run()

    video.refresh_from_db()
    vf = video.metadata["video_files"]
    assert "video_captions_file" not in vf
    resources = vf["video_captions_resources"]
    assert resources["content"] == [str(already_linked.text_id)]
    assert WebsiteContent.objects.filter(website=website, file=storage_key).count() == 1


def test_no_key_swap_when_url_path_unset(storage):
    """No prefix swap is attempted when the website has no url_path set."""
    website = WebsiteFactory.create(url_path=None)
    storage_key = f"{website.s3_path}/1AbCdEf_transcript.webvtt"
    storage.put(storage_key, b"WEBVTT")

    video = WebsiteContentFactory.create(
        website=website,
        filename="lecture1_mp4",
        dirpath="content/resources",
        metadata={
            "resourcetype": "Video",
            "video_files": {"video_captions_file": f"/{storage_key}"},
        },
    )

    _run()

    video.refresh_from_db()
    vf = video.metadata["video_files"]
    assert "video_captions_file" not in vf
    resources = vf["video_captions_resources"]
    created = WebsiteContent.objects.get(text_id=resources["content"][0])
    assert created.file.name == storage_key


def test_no_key_swap_when_starter_is_none(storage):
    """The swap is skipped, not crashed, when the website has no starter.

    s3_path can't be computed without a starter's site config, so the raw
    path is used as-is rather than raising. Schema-defaulted metadata also
    can't be computed without a starter, so it falls back to the bare
    {file, resourcetype, ...} shape instead of crashing.
    """
    website = WebsiteFactory.create(starter=None, url_path="courses/some-path")
    raw_key = f"{website.url_path}/1AbCdEf_transcript.webvtt"
    storage.put(raw_key, b"WEBVTT")

    video = WebsiteContentFactory.create(
        website=website,
        filename="lecture1_mp4",
        dirpath="content/resources",
        metadata={
            "resourcetype": "Video",
            "video_files": {"video_captions_file": f"/{raw_key}"},
        },
    )

    _run()

    video.refresh_from_db()
    vf = video.metadata["video_files"]
    assert "video_captions_file" not in vf
    resources = vf["video_captions_resources"]
    created = WebsiteContent.objects.get(text_id=resources["content"][0])
    assert created.file.name == raw_key
    assert created.metadata["file"] == f"/{raw_key}"
    assert created.metadata["resourcetype"] == "Other"
    assert created.metadata["file_type"] == "application/x-subrip"
    assert created.metadata["file_size"] == len(b"WEBVTT")


def test_no_key_swap_when_url_path_not_a_prefix(storage):
    """The swap only applies when url_path is the actual leading prefix.

    Regression test: a naive substring replace could corrupt a path where
    url_path's value happens to appear later in the string (e.g. embedded in
    an opaque legacy filename) even though the path is already s3_path-
    relative and was never url_path-relative to begin with.
    """
    website = WebsiteFactory.create()
    storage_key = (
        f"{website.s3_path}/backup-of-{website.url_path}-file_transcript.webvtt"
    )
    storage.put(storage_key, b"WEBVTT")

    video = WebsiteContentFactory.create(
        website=website,
        filename="lecture1_mp4",
        dirpath="content/resources",
        metadata={
            "resourcetype": "Video",
            "video_files": {"video_transcript_file": f"/{storage_key}"},
        },
    )

    _run()

    video.refresh_from_db()
    vf = video.metadata["video_files"]
    assert "video_transcript_file" not in vf
    resources = vf["video_transcript_resources"]
    created = WebsiteContent.objects.get(text_id=resources["content"][0])
    assert created.file.name == storage_key


def test_skips_missing_s3_object(storage):
    """A real orphan path whose S3 object no longer exists is left untouched."""
    website = WebsiteFactory.create()
    transcript_path = f"/courses/{website.name}/1Missing_transcript.pdf"

    video = WebsiteContentFactory.create(
        website=website,
        filename="lecture1_mp4",
        metadata={
            "resourcetype": "Video",
            "video_files": {"video_transcript_file": transcript_path},
        },
    )

    output = _run()

    video.refresh_from_db()
    vf = video.metadata["video_files"]
    assert vf["video_transcript_file"] == transcript_path
    assert "video_transcript_resources" not in vf
    assert "Skipping missing S3 object" in output


def test_other_s3_errors_stop_the_run(storage, s3_requests):
    """A refused lookup says nothing about the file, so it must not count as missing."""
    path = "/courses/a/lecture1_transcript.pdf"
    video = WebsiteContentFactory.create(
        filename="lecture1_mp4",
        metadata={
            "resourcetype": "Video",
            "video_files": {"video_transcript_file": path},
        },
    )
    s3_requests.refuse("HeadObject", code="403")

    with pytest.raises(ClientError):
        _run()

    video.refresh_from_db()
    assert video.metadata["video_files"] == {"video_transcript_file": path}


def test_appends_to_existing_resources(storage):
    """A backfilled resource is appended to an existing _resources content list."""
    website = WebsiteFactory.create()
    fr_caption = WebsiteContentFactory.create(
        website=website,
        filename="lecture1_captions_fr_vtt",
        file=f"courses/{website.name}/lecture1_captions-fr.vtt",
    )
    en_key = f"courses/{website.name}/1EnglishId_transcript.webvtt"
    storage.put(en_key, b"WEBVTT")

    video = WebsiteContentFactory.create(
        website=website,
        filename="lecture1_mp4",
        dirpath="content/resources",
        metadata={
            "resourcetype": "Video",
            "video_files": {
                "video_captions_file": f"/{en_key}",
                "video_captions_resources": {
                    "content": [str(fr_caption.text_id)],
                    "website": website.name,
                },
            },
        },
    )

    _run()

    video.refresh_from_db()
    content = video.metadata["video_files"]["video_captions_resources"]["content"]
    assert str(fr_caption.text_id) in content
    assert len(content) == 2


def test_appends_to_existing_scalar_string_content(storage):
    """A legacy scalar-string _resources.content value is preserved, not dropped."""
    website = WebsiteFactory.create()
    fr_caption = WebsiteContentFactory.create(
        website=website,
        filename="lecture1_captions_fr_vtt",
        file=f"courses/{website.name}/lecture1_captions-fr.vtt",
    )
    en_key = f"courses/{website.name}/1EnglishId_transcript.webvtt"
    storage.put(en_key, b"WEBVTT")

    video = WebsiteContentFactory.create(
        website=website,
        filename="lecture1_mp4",
        dirpath="content/resources",
        metadata={
            "resourcetype": "Video",
            "video_files": {
                "video_captions_file": f"/{en_key}",
                "video_captions_resources": {
                    "content": str(fr_caption.text_id),
                    "website": website.name,
                },
            },
        },
    )

    _run()

    video.refresh_from_db()
    content = video.metadata["video_files"]["video_captions_resources"]["content"]
    assert isinstance(content, list)
    assert str(fr_caption.text_id) in content
    assert len(content) == 2


def test_reuses_existing_resource_for_same_s3_key(storage):
    """An orphan path matching an already-created resource is linked, not duplicated."""
    website = WebsiteFactory.create()
    key = f"courses/{website.name}/1AbCdEf_transcript.webvtt"
    already_linked = WebsiteContentFactory.create(
        website=website,
        filename="lecture1_captions_webvtt",
        file=key,
    )

    video = WebsiteContentFactory.create(
        website=website,
        filename="lecture1_mp4",
        dirpath="content/resources",
        metadata={
            "resourcetype": "Video",
            "video_files": {"video_captions_file": f"/{key}"},
        },
    )

    _run()

    video.refresh_from_db()
    vf = video.metadata["video_files"]
    assert "video_captions_file" not in vf
    resources = vf["video_captions_resources"]
    assert resources["content"] == [str(already_linked.text_id)]

    assert WebsiteContent.objects.filter(website=website, file=key).count() == 1


def test_reusing_resources_costs_one_query_per_resource(storage):
    """Reusing an existing resource costs one query per resource, not two.

    Regression test: the reused-resource lookup has no select_related, so
    reading its website through it (`resource.website.name`) costs an extra
    query per resource on top of the lookup itself, unlike reading the
    website through the already select_related video (`content.website.name`).
    A second reused resource should add exactly one query (its own lookup),
    not two.
    """

    def _reused_resource_query_count(website, video_count):
        for i in range(video_count):
            key = f"courses/{website.name}/{i}_transcript.webvtt"
            WebsiteContentFactory.create(
                website=website, filename=f"l{i}_captions", file=key
            )
            WebsiteContentFactory.create(
                website=website,
                filename=f"lecture{i}_mp4",
                dirpath="content/resources",
                metadata={
                    "resourcetype": "Video",
                    "video_files": {"video_captions_file": f"/{key}"},
                },
            )
        with CaptureQueriesContext(connection) as ctx:
            _run(filter=website.name)
        return len(ctx.captured_queries)

    one_video_queries = _reused_resource_query_count(WebsiteFactory.create(), 1)
    two_video_queries = _reused_resource_query_count(WebsiteFactory.create(), 2)

    assert two_video_queries - one_video_queries == 1


def test_partial_progress_persists_on_mid_run_failure(
    storage, s3_requests, monkeypatch
):
    """A crash partway through only loses the current unflushed batch.

    Regression test for periodic batch flushing: rows already flushed before
    a transient failure (e.g. an S3 throttling error) stay persisted, so a
    retry only has to redo the unflushed remainder, not the whole run.
    """
    cmd_module = importlib.import_module(
        "websites.management.commands.backfill_orphaned_caption_transcript_files"
    )
    monkeypatch.setattr(cmd_module, "_BULK_UPDATE_BATCH_SIZE", 1)

    website = WebsiteFactory.create()
    videos = []
    for i in range(3):
        key = f"courses/{website.name}/{i}_transcript.webvtt"
        storage.put(key, b"WEBVTT")
        video = WebsiteContentFactory.create(
            website=website,
            filename=f"lecture{i}_mp4",
            dirpath="content/resources",
            metadata={
                "resourcetype": "Video",
                "video_files": {"video_captions_file": f"/{key}"},
            },
        )
        videos.append(video)

    checked = set()

    def _fail_on_third_file(params):
        checked.add(params["Key"])
        if len(checked) == 3:
            raise TransientS3Error

    s3_requests.on("HeadObject", _fail_on_third_file)

    with pytest.raises(TransientS3Error):
        _run(filter=website.name)

    for video in videos:
        video.refresh_from_db()
    processed_count = sum(
        1
        for video in videos
        if "video_captions_file" not in video.metadata["video_files"]
    )
    assert processed_count == 2


def test_deduplicates_filename_collision(storage):
    """Filename collisions in the same (website, dirpath) get a numeric suffix."""
    website = WebsiteFactory.create()
    WebsiteContentFactory.create(
        website=website,
        filename="lecture1_captions_webvtt",
        dirpath="content/resources",
    )
    key = f"courses/{website.name}/1AbC_transcript.webvtt"
    storage.put(key, b"WEBVTT")

    video = WebsiteContentFactory.create(
        website=website,
        filename="lecture1_mp4",
        dirpath="content/resources",
        metadata={
            "resourcetype": "Video",
            "video_files": {"video_captions_file": f"/{key}"},
        },
    )

    _run()

    video.refresh_from_db()
    resources = video.metadata["video_files"]["video_captions_resources"]
    created = WebsiteContent.objects.get(text_id=resources["content"][0])
    assert created.filename == "lecture1_captions_webvtt2"


def test_skips_non_video_content(storage):
    """Content without resourcetype=Video is not modified even if it has video_files."""
    content = WebsiteContentFactory.create(
        metadata={
            "resourcetype": "Document",
            "video_files": {"video_captions_file": ""},
        }
    )

    _run()

    content.refresh_from_db()
    # Non-video content is untouched because the queryset filters to resourcetype=Video
    assert "video_captions_file" in content.metadata["video_files"]


def test_backfills_both_captions_and_transcript_for_same_video(storage):
    """A video with both orphaned fields gets both backfilled in the same run."""
    website = WebsiteFactory.create()
    captions_key = f"courses/{website.name}/1Caption_transcript.webvtt"
    transcript_key = f"courses/{website.name}/1Transcript_transcript.pdf"
    storage.put(captions_key, b"WEBVTT")
    storage.put(transcript_key, b"%PDF")

    video = WebsiteContentFactory.create(
        website=website,
        filename="lecture1_mp4",
        dirpath="content/resources",
        metadata={
            "resourcetype": "Video",
            "video_files": {
                "video_captions_file": f"/{captions_key}",
                "video_transcript_file": f"/{transcript_key}",
            },
        },
    )

    _run()

    video.refresh_from_db()
    vf = video.metadata["video_files"]
    assert "video_captions_file" not in vf
    assert "video_transcript_file" not in vf

    captions_resource = WebsiteContent.objects.get(
        text_id=vf["video_captions_resources"]["content"][0]
    )
    transcript_resource = WebsiteContent.objects.get(
        text_id=vf["video_transcript_resources"]["content"][0]
    )
    assert captions_resource.filename == "lecture1_captions_webvtt"
    assert transcript_resource.filename == "lecture1_transcript_pdf"
    assert captions_resource.metadata["resourcetype"] == "Other"
    assert transcript_resource.metadata["resourcetype"] == "Document"


def test_filter_by_website(storage):
    """--filter restricts the backfill to the named website(s)."""
    included = WebsiteFactory.create()
    excluded = WebsiteFactory.create()
    for website in (included, excluded):
        WebsiteContentFactory.create(
            website=website,
            filename="lecture1_mp4",
            metadata={
                "resourcetype": "Video",
                "video_files": {"video_captions_file": ""},
            },
        )

    _run(filter=included.name)

    included_video = WebsiteContent.objects.get(
        website=included, filename="lecture1_mp4"
    )
    excluded_video = WebsiteContent.objects.get(
        website=excluded, filename="lecture1_mp4"
    )
    assert "video_captions_file" not in included_video.metadata["video_files"]
    assert "video_captions_file" in excluded_video.metadata["video_files"]


def test_truncates_long_video_filename_to_fit_length_limit(storage):
    """
    A video filename already at the length limit must not produce a
    too-long filename when suffixed with _captions/_transcript (the actual
    staging DataError this command was written to fix).
    """
    website = WebsiteFactory.create()
    long_filename = "a" * CONTENT_FILENAME_MAX_LEN
    key = f"courses/{website.name}/1AbCdEf_transcript.webvtt"
    storage.put(key, b"WEBVTT")

    video = WebsiteContentFactory.create(
        website=website,
        filename=long_filename,
        dirpath="content/resources",
        metadata={
            "resourcetype": "Video",
            "video_files": {"video_captions_file": f"/{key}"},
        },
    )

    _run()

    video.refresh_from_db()
    resources = video.metadata["video_files"]["video_captions_resources"]
    created = WebsiteContent.objects.get(text_id=resources["content"][0])
    assert len(created.filename) <= CONTENT_FILENAME_MAX_LEN
    assert created.filename.endswith("_captions_webvtt")


def test_truncates_long_video_title_to_fit_length_limit(storage):
    """
    A video title already at the length limit must not produce a too-long
    title when suffixed with captions/transcript.
    """
    website = WebsiteFactory.create()
    long_title = "a" * CONTENT_TITLE_MAX_LEN
    key = f"courses/{website.name}/1AbCdEf_transcript.webvtt"
    storage.put(key, b"WEBVTT")

    video = WebsiteContentFactory.create(
        website=website,
        filename="lecture1_mp4",
        dirpath="content/resources",
        title=long_title,
        metadata={
            "resourcetype": "Video",
            "video_files": {"video_captions_file": f"/{key}"},
        },
    )

    _run()

    video.refresh_from_db()
    resources = video.metadata["video_files"]["video_captions_resources"]
    created = WebsiteContent.objects.get(text_id=resources["content"][0])
    assert len(created.title) <= CONTENT_TITLE_MAX_LEN
    assert created.title.endswith(" captions")
