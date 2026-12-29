"""Tests for videos.utils"""

from uuid import uuid4

import pytest
from botocore.exceptions import ClientError
from django.core.files.uploadedfile import SimpleUploadedFile

from gdrive_sync.factories import DriveFileFactory
from videos.utils import (
    clean_uuid_filename,
    copy_obj_s3,
    create_new_content,
    generate_s3_path,
    get_content_dirpath,
    get_video_base_filename,
    normalize_tags,
    parse_caption_language_locale,
    resolve_language_locale,
    resource_file_paths,
    update_metadata,
)
from websites.factories import (
    WebsiteContentFactory,
    WebsiteFactory,
    WebsiteStarterFactory,
    site_config_with_resource_languages,
)

# pylint:disable=redefined-outer-name
pytestmark = pytest.mark.django_db


@pytest.mark.parametrize("use_content", [True, False])
@pytest.mark.parametrize(
    ("file_extension", "expected_postfix"),
    [("vtt", "_captions"), ("webvtt", "_captions"), ("pdf", "_transcript")],
)
def test_generate_s3_path(use_content, file_extension, expected_postfix):
    """Test generate_s3_path generates appropriate paths for captions."""

    website = WebsiteFactory.create()
    filename = str(uuid4())
    file = SimpleUploadedFile(
        f"/courses/{website.name}/{filename}-file.{file_extension}", b"Nothing here."
    )
    expected_new_path = f"{website.s3_path.strip('/')}/{filename}-file{expected_postfix}.{file_extension}"

    if use_content:
        file_or_content = WebsiteContentFactory.create(website=website, file=file)
    else:
        file_or_content = file

    new_path = generate_s3_path(file_or_content, website)

    assert new_path == expected_new_path


@pytest.mark.parametrize(
    ("filename", "expected_result"),
    [
        # A fixed UUID: a random one changes the test id on every collection,
        # which pytest-xdist rejects because its workers must agree on ids.
        ("ab3d47d3-8be9-46c4-aec6-58c10ecad29e_file.ext", "file.ext"),
        ("file.ext", "file.ext"),
    ],
)
def test_clean_uuid_filename(filename, expected_result):
    """Test clean_uuid_filename strips uuid from filename"""
    assert clean_uuid_filename(filename) == expected_result


def test_get_content_dirpath():
    """Test get_content_dirpath returns the folder of the collection_type"""
    starter = WebsiteStarterFactory.create()

    dirpath = get_content_dirpath(starter.slug, "resource")

    assert dirpath == "content/resource"


@pytest.mark.parametrize("prefix", ["", "/"], ids=["plain", "leading_slash"])
def test_copy_obj_s3(storage, prefix):
    """The file should be copied to the other course under its captions name"""
    source = WebsiteContentFactory.create(file=f"{prefix}courses/a/lecture.vtt")
    destination_course = WebsiteFactory.create()
    storage.put("courses/a/lecture.vtt", b"WEBVTT", ContentType="text/vtt")

    new_key = copy_obj_s3(source, destination_course)

    assert new_key == f"{destination_course.s3_path}/lecture_captions.vtt"
    assert storage.contents() == {
        "courses/a/lecture.vtt": b"WEBVTT",
        new_key: b"WEBVTT",
    }
    assert storage.head(new_key)["ContentType"] == "text/vtt"
    assert storage.is_public(new_key)


def test_copy_obj_s3_missing_file(storage):
    """A failed copy should be raised, so no resource is made for it"""
    source = WebsiteContentFactory.create(file="courses/a/missing.vtt")
    with pytest.raises(ClientError):
        copy_obj_s3(source, WebsiteFactory.create())
    assert storage.keys() == set()


def test_copy_obj_s3_permissions(storage):
    """The copy should not take over the original's public permission"""
    source = WebsiteContentFactory.create(file="courses/a/lecture.vtt")
    storage.put("courses/a/lecture.vtt", b"WEBVTT", ACL="public-read")
    assert not storage.is_public(copy_obj_s3(source, WebsiteFactory.create()))


def test_create_new_content(mocker):
    """Test that create_new_content creates or updates the resource correctly."""
    source_course = WebsiteFactory.create()
    destination_course = WebsiteFactory.create()
    source_content = WebsiteContentFactory.create(
        website=source_course, file="source_file"
    )

    mock_copy_obj_s3 = mocker.patch(
        "videos.utils.copy_obj_s3", return_value="new_s3_loc"
    )
    mock_get_dirpath_and_filename = mocker.patch(
        "videos.utils.get_dirpath_and_filename",
        return_value=["new_dirpath", "new_filename"],
    )
    mock_uuid_string = mocker.patch("videos.utils.uuid_string", return_value="new-uuid")
    new_content = create_new_content(source_content, destination_course)

    assert new_content.website == destination_course
    assert new_content.title == source_content.title
    assert new_content.type == source_content.type
    assert new_content.text_id == "new-uuid"
    expected_metadata = update_metadata(source_content, "new-uuid", "new_s3_loc")
    assert new_content.metadata == expected_metadata
    assert new_content.file.name == "new_s3_loc"
    assert new_content.dirpath == "content/resources"
    assert new_content.filename == "new_filename"

    mock_copy_obj_s3.assert_called_once_with(source_content, destination_course)
    mock_get_dirpath_and_filename.assert_called_once_with("new_s3_loc")
    mock_uuid_string.assert_called_once()


@pytest.mark.parametrize(
    ("tags", "expected"),
    [
        ("Calculus, MATHEMATICS", "calculus, mathematics"),
        ("Python, python, PYTHON, django", "django, python"),
        ("  Python  ,  Django  ,  AI  ", "ai, django, python"),
        ("Python, , Django,", "django, python"),
        ("", ""),
        (None, ""),
    ],
)
def test_normalize_tags(tags, expected):
    """normalize_tags lowercases, strips, de-duplicates and sorts tags."""
    assert normalize_tags(tags) == expected


@pytest.mark.parametrize(
    ("filename", "expected"),
    [
        # Legacy convention without a language suffix — defaults to English
        ("lecture1_captions_vtt", ("en", None)),
        ("lecture1_transcript_pdf", ("en", None)),
        # GDrive pattern: <base>_captions-<lang>-<locale>.<ext> (slugified) —
        # locale returned uppercase
        ("lecture1_captions-en-us_vtt", ("en", "US")),
        ("lecture1_captions-fr-ca_vtt", ("fr", "CA")),
        ("lecture1_captions-zh-cn_webvtt", ("zh", "CN")),
        ("lecture1_captions-es-mx_srt", ("es", "MX")),
        ("lecture1_transcript-en-us_pdf", ("en", "US")),
        ("lecture1_transcript-fr-gb_pdf", ("fr", "GB")),
        # Longer filename still parsed correctly
        ("my_long_course_lecture_03_captions-pt-br_vtt", ("pt", "BR")),
        # Language-only suffix, no locale — locale group is optional
        ("lecture1_captions-fr_vtt", ("fr", None)),
        # No recognised suffix -> defaults to English, no locale
        ("some_random_file_pdf", ("en", None)),
        ("lecture1_vtt", ("en", None)),
    ],
)
def test_parse_caption_language_locale(filename, expected):
    """parse_caption_language_locale returns (language, locale) from slugified filename."""
    assert parse_caption_language_locale(filename) == expected


@pytest.mark.parametrize(
    ("metadata", "file_name", "expected"),
    [
        # explicit metadata wins over the filename
        ({"language": "es"}, "courses/s/l1_captions-fr.vtt", ("es", None)),
        # explicit language with no locale does not inherit the parsed region
        ({"language": "es"}, "courses/s/l1_captions-fr-CA.vtt", ("es", None)),
        # explicit locale wins while language still comes from the filename
        ({"locale": "BR"}, "courses/s/l1_captions-pt.vtt", ("pt", "BR")),
        ({"locale": "BR"}, "courses/s/l1_captions-pt-PT.vtt", ("pt", "BR")),
        # both explicit
        ({"language": "pt", "locale": "BR"}, "courses/s/l1_captions.vtt", ("pt", "BR")),
        # no metadata: parsed from the filename
        ({}, "courses/s/l1_captions-fr.vtt", ("fr", None)),
        ({}, "courses/s/l1_captions-en-US.vtt", ("en", "US")),
        # no metadata and no language suffix: the "en" default
        ({}, "courses/s/l1_captions.vtt", ("en", None)),
        # empty-string metadata is treated as unset, not as a language
        ({"language": "", "locale": ""}, "courses/s/l1_captions-fr.vtt", ("fr", None)),
        # explicit codes are normalized to match what the filename parse yields
        ({"language": "EN"}, "courses/s/l1_captions-fr.vtt", ("en", None)),
        ({"language": "pt", "locale": "br"}, "courses/s/l1_captions.vtt", ("pt", "BR")),
        # unusable values are unset, never a crash and never published as-is
        ({"language": "   "}, "courses/s/l1_captions-fr.vtt", ("fr", None)),
        ({"language": 5}, "courses/s/l1_captions-fr.vtt", ("fr", None)),
        ({"language": ["fr"]}, "courses/s/l1_captions-fr.vtt", ("fr", None)),
    ],
)
def test_resolve_language_locale(metadata, file_name, expected):
    """Explicit metadata wins, otherwise the filename is parsed, otherwise 'en'."""
    resource = WebsiteContentFactory.build(metadata=metadata, file=file_name)
    assert resolve_language_locale(resource) == expected


def test_resolve_language_locale_without_file():
    """A resource with no uploaded file falls back to the 'en' default."""
    resource = WebsiteContentFactory.build(metadata={}, file=None)
    assert resolve_language_locale(resource) == ("en", None)


@pytest.mark.parametrize("metadata", [None, "en", ["en"], 42])
def test_resolve_language_locale_non_dict_metadata(metadata):
    """Metadata that is not a dict is treated as absent rather than raising."""
    resource = WebsiteContentFactory.build(
        metadata=metadata, file="courses/s/l1_captions-fr.vtt"
    )
    assert resolve_language_locale(resource) == ("fr", None)


def _caption_resource(file_name, metadata=None):
    """Create a resource on a site whose starter offers en and es"""
    website = WebsiteFactory.create(
        starter=WebsiteStarterFactory.create(
            config=site_config_with_resource_languages("en", "es")
        )
    )
    return WebsiteContentFactory.create(
        website=website,
        metadata=metadata or {},
        file=f"{website.s3_path}/{file_name}",
    )


@pytest.mark.django_db
def test_resolve_language_locale_language_before_keyword():
    """A site language right before the keyword is the file's language"""
    resource = _caption_resource("lecture-1_es_captions.vtt")
    assert resolve_language_locale(resource) == ("es", None)


@pytest.mark.django_db
def test_resolve_language_locale_dot_form_from_drive_name():
    """The original Drive name keeps the dot form the S3 key loses"""
    resource = _caption_resource("lecture-1_captionses.vtt")
    DriveFileFactory.create(
        website=resource.website, resource=resource, name="lecture-1_captions.es.vtt"
    )
    assert resolve_language_locale(resource) == ("es", None)


@pytest.mark.django_db
def test_resolve_language_locale_code_outside_site_list():
    """A code the site doesn't offer keeps the label the strict form gives it"""
    resource = _caption_resource("lecture-1_captions-ga.vtt")
    assert resolve_language_locale(resource) == ("ga", None)


@pytest.mark.django_db
def test_resolve_language_locale_metadata_still_wins():
    """An explicit language in Studio wins over the file name"""
    resource = _caption_resource(
        "lecture-1_captions-es.vtt", metadata={"language": "fr"}
    )
    assert resolve_language_locale(resource) == ("fr", None)


def test_resource_file_paths_honors_metadata_override():
    """An explicit language overrides what the filename says."""
    resource = WebsiteContentFactory.build(
        metadata={"language": "es", "locale": "MX"},
        file="courses/s/lecture1_captions-fr.vtt",
    )
    assert resource_file_paths([resource]) == [
        {
            "file": "/courses/s/lecture1_captions-fr.vtt",
            "language": "es",
            "locale": "MX",
        }
    ]


def test_resource_file_paths_falls_back_to_filename():
    """With no metadata language, output is unchanged from before this feature."""
    resource = WebsiteContentFactory.build(
        metadata={}, file="courses/s/lecture1_captions-fr.vtt"
    )
    assert resource_file_paths([resource]) == [
        {"file": "/courses/s/lecture1_captions-fr.vtt", "language": "fr"}
    ]


def test_resource_file_paths_skips_fileless_resource_with_language():
    """A metadata language alone is not enough to publish an entry.

    There is no file to point at, so the resource is omitted exactly as it was
    before the language override existed.
    """
    resource = WebsiteContentFactory.build(metadata={"language": "es"}, file="")
    assert resource_file_paths([resource]) == []


def test_resource_file_paths_omits_locale_when_absent():
    """The locale key is only present when there is a locale to publish."""
    resource = WebsiteContentFactory.build(
        metadata={"language": "de"}, file="courses/s/lecture1_captions.vtt"
    )
    assert resource_file_paths([resource]) == [
        {"file": "/courses/s/lecture1_captions.vtt", "language": "de"}
    ]


@pytest.mark.parametrize(
    ("filename", "expected"),
    [
        ("lecture-1_mp4", "lecture-1"),
        ("lecture-1_mp42", "lecture-1"),
        ("6100l-lecture-1-version-2_mp4", "6100l-lecture-1-version-2"),
        ("lecture_MOV", "lecture"),
        ("mitesd_932s06_lec03", "mitesd_932s06_lec03"),
        ("mitmas_531f09_lec06_2", "mitmas_531f09_lec06_2"),
        ("lecture1_pdf", "lecture1_pdf"),
        ("my-file-3_ext", "my-file-3_ext"),
        ("mp4", "mp4"),
        ("", ""),
    ],
)
def test_get_video_base_filename(filename, expected):
    """get_video_base_filename should strip only a trailing video extension"""
    assert get_video_base_filename(filename) == expected
