"""Content sync utility functionality tests"""

import os
import re

import pytest
from botocore.exceptions import ClientError
from django.db import connection
from django.test.utils import CaptureQueriesContext
from moto import mock_aws

from content_sync.constants import (
    DEV_END,
    DEV_ENDPOINT_URL,
    DEV_START,
    NON_DEV_END,
    NON_DEV_START,
    OCW_HUGO_PRODUCTION_TAG_REGEX,
    OCW_HUGO_RC_TAG_REGEX,
    TARGET_OFFLINE,
    TARGET_ONLINE,
    VERSION_DRAFT,
    VERSION_LIVE,
)
from content_sync.models import ContentSyncState
from content_sync.pipelines.definitions.concourse.remove_unpublished_sites import (
    UnpublishedSiteRemovalPipelineDefinition,
)
from content_sync.pipelines.definitions.concourse.s3_bucket_sync_pipeline import (
    S3BucketSyncPipelineDefinition,
)
from content_sync.pipelines.definitions.concourse.theme_assets_pipeline import (
    ThemeAssetsPipelineDefinition,
)
from content_sync.test_constants import (
    EVEN_TAGS_TEST_FILE,
    EXPECTED_REMAINING_STRING_DEV,
    EXPECTED_REMAINING_STRING_NON_DEV,
    HUGO_ARG_TEST_OVERRIDES,
    TEST_DEFAULT_HUGO_ARGS,
    UNEVEN_TAGS_TEST_FILE,
)
from content_sync.utils import (
    check_matching_tags,
    finish_content_delete,
    get_cli_endpoint_url,
    get_common_pipeline_vars,
    get_destination_filepath,
    get_destination_url,
    get_extra_course_themes,
    get_hugo_arg_string,
    get_hugo_tag_regex,
    get_ocw_studio_api_url,
    get_publishable_sites,
    get_site_content_branch,
    is_extra_theme,
    move_s3_object,
    strip_lines_between,
)
from main.s3_utils import get_boto3_client
from videos.conftest import MOCK_BUCKET_NAME, setup_s3
from websites.constants import CONTENT_TYPE_METADATA
from websites.factories import (
    WebsiteContentFactory,
    WebsiteFactory,
    WebsiteStarterFactory,
)
from websites.models import WebsiteContent
from websites.site_config_api import ConfigItem, SiteConfig

pytestmark = pytest.mark.django_db


@pytest.mark.parametrize(
    ("has_missing_name", "is_bad_config_item"),
    [
        (True, False),
        (False, True),
    ],
)
def test_get_destination_filepath_errors(mocker, has_missing_name, is_bad_config_item):
    """
    get_destination_filepath should log an error and return None if the site config is missing the given name, or if
    the config item does not have a properly configured destination.
    """
    patched_log = mocker.patch("content_sync.utils.log")
    # From basic-site-config.yml
    config_item_name = "blog"
    if is_bad_config_item:
        mocker.patch.object(
            SiteConfig,
            "find_item_by_name",
            return_value=ConfigItem(
                item={"name": config_item_name, "poorly": "configured"}
            ),
        )
    starter = WebsiteStarterFactory.build()
    content = WebsiteContentFactory.build(
        is_page_content=False,
        type="non-existent-config-name" if has_missing_name else config_item_name,
    )
    return_value = get_destination_filepath(
        content=content, site_config=SiteConfig(starter.config)
    )
    patched_log.error.assert_called_once()
    assert return_value is None


def test_get_destination_url_errors(mocker):
    """
    get_destination_url should log an error if it is called with a a WebsiteContent object without
    is_page_content set to true
    """
    patched_log = mocker.patch("content_sync.utils.log")
    # From basic-site-config.yml
    config_item_name = "blog"
    starter = WebsiteStarterFactory.build()
    content = WebsiteContentFactory.build(
        is_page_content=False,
        type=config_item_name,
    )
    return_value = get_destination_url(
        content=content, site_config=SiteConfig(starter.config)
    )
    patched_log.error.assert_called_once()
    assert return_value is None


@pytest.mark.parametrize(
    ("is_page_content", "dirpath", "filename", "expected"),
    [
        (True, "content/pages", "_index", "/pages/"),
        (True, "content/pages", "hx_network", "/pages/hx_network"),
        (
            True,
            "content/pages/lecture-notes",
            "java_3d_lecture",
            "/pages/lecture-notes/java_3d_lecture",
        ),
        (True, "content/resources", "image", "/resources/image"),
        (False, "", "", None),
    ],
)
def test_get_destination_url(is_page_content, dirpath, filename, expected):
    """get_destination_url should create a url for a piece of content"""
    content = WebsiteContentFactory.create(
        is_page_content=is_page_content, dirpath=dirpath, filename=filename
    )
    assert (
        get_destination_url(content, SiteConfig(content.website.starter.config))
        == expected
    )


@pytest.mark.parametrize(
    ("is_page_content", "dirpath", "filename", "expected"),
    [
        (True, "content/pages", "_index", "content/pages/_index.md"),
        (
            True,
            "content/pages",
            "hx_network",
            "content/pages/hx_network.md",
        ),
        (
            True,
            "content/pages/lecture-notes",
            "java_3d_lecture",
            "content/pages/lecture-notes/java_3d_lecture.md",
        ),
        (
            True,
            "content/resources",
            "image",
            "content/resources/image.md",
        ),
        (False, "", "", None),
        (False, "config/_default/menus.yaml", "menus.yaml", None),
    ],
)
def test_get_destination_filepath(is_page_content, dirpath, filename, expected):
    """get_destination_filepath should create the filepath for a piece of content"""
    content = WebsiteContentFactory.create(
        is_page_content=is_page_content, dirpath=dirpath, filename=filename
    )
    assert (
        get_destination_filepath(content, SiteConfig(content.website.starter.config))
        == expected
    )


@mock_aws
def test_move_s3_object(settings):
    """S3 key for a moved object should be changed as expected"""
    settings.AWS_STORAGE_BUCKET_NAME = MOCK_BUCKET_NAME
    test_files = {"biology/config/_default/menus.yaml": "menu content"}
    setup_s3(settings, test_files)
    client = get_boto3_client("s3")
    from_path = "biology/config/_default/menus.yaml"
    to_path = "courses/mycourse/_default/menus.yaml"
    assert client.get_object(Bucket=MOCK_BUCKET_NAME, Key=from_path) is not None
    with pytest.raises(ClientError):
        client.get_object(Bucket=MOCK_BUCKET_NAME, Key=to_path)
    move_s3_object(from_path, to_path)
    with pytest.raises(ClientError):
        client.get_object(Bucket=MOCK_BUCKET_NAME, Key=from_path)
    assert client.get_object(Bucket=MOCK_BUCKET_NAME, Key=to_path) is not None


@pytest.mark.parametrize("is_dev", [True, False])
def test_get_common_pipeline_vars(settings, mocker, is_dev):
    """get_common_pipeline_vars should return the correct values based on environment"""
    if is_dev:
        settings.ENVIRONMENT = "dev"
        settings.OCW_STUDIO_DRAFT_URL = "http://localhost:8044"
        settings.OCW_STUDIO_LIVE_URL = "http://localhost:8045"
        settings.STATIC_API_BASE_URL_DRAFT = "http://draft.ocw.mit.edu"
        settings.STATIC_API_BASE_URL_LIVE = "http://ocw.mit.edu"
        settings.STATIC_API_BASE_URL_TEST = "http://test.ocw.mit.edu"
    else:
        settings.ENVIRONMENT = "not_dev"
    pipeline_vars = get_common_pipeline_vars()
    assert pipeline_vars["preview_bucket_name"] == settings.AWS_PREVIEW_BUCKET_NAME
    assert pipeline_vars["publish_bucket_name"] == settings.AWS_PUBLISH_BUCKET_NAME
    assert (
        pipeline_vars["offline_preview_bucket_name"]
        == settings.AWS_OFFLINE_PREVIEW_BUCKET_NAME
    )
    assert (
        pipeline_vars["offline_publish_bucket_name"]
        == settings.AWS_OFFLINE_PUBLISH_BUCKET_NAME
    )
    assert pipeline_vars["storage_bucket_name"] == settings.AWS_STORAGE_BUCKET_NAME
    assert pipeline_vars["artifacts_bucket_name"] == settings.AWS_ARTIFACTS_BUCKET_NAME
    if is_dev:
        assert (
            pipeline_vars["static_api_base_url_draft"]
            == settings.STATIC_API_BASE_URL_DRAFT
        )
        assert (
            pipeline_vars["static_api_base_url_live"]
            == settings.STATIC_API_BASE_URL_LIVE
        )
        assert (
            pipeline_vars["static_api_base_url_test"]
            == settings.STATIC_API_BASE_URL_TEST
        )
        assert (
            pipeline_vars["resource_base_url_draft"] == settings.RESOURCE_BASE_URL_DRAFT
        )
        assert (
            pipeline_vars["resource_base_url_live"] == settings.RESOURCE_BASE_URL_LIVE
        )
    else:
        assert (
            pipeline_vars["static_api_base_url_draft"] == settings.OCW_STUDIO_DRAFT_URL
        )
        assert pipeline_vars["static_api_base_url_live"] == settings.OCW_STUDIO_LIVE_URL
        assert pipeline_vars["resource_base_url_draft"] == ""
        assert pipeline_vars["resource_base_url_live"] == ""


@pytest.mark.parametrize("is_dev", [True, False])
def test_get_cli_endpoint_url(settings, mocker, is_dev):
    """get_cli_endpoint_url should return the correct value based on environment"""
    settings.AWS_S3_ENDPOINT_URL = None
    mock_is_dev = mocker.patch("content_sync.utils.is_dev")
    mock_is_dev.return_value = is_dev
    cli_endpoint_url = get_cli_endpoint_url()
    expected_cli_endpoint_url = f" --endpoint-url {DEV_ENDPOINT_URL}" if is_dev else ""
    assert cli_endpoint_url == expected_cli_endpoint_url


@pytest.mark.parametrize("is_dev", [True, False])
def test_get_cli_endpoint_url_configured(settings, mocker, is_dev):
    """AWS_S3_ENDPOINT_URL should win in any environment"""
    settings.AWS_S3_ENDPOINT_URL = "http://rustfs.local-infra.svc.cluster.local:9000"
    mock_is_dev = mocker.patch("content_sync.utils.is_dev")
    mock_is_dev.return_value = is_dev
    assert get_cli_endpoint_url() == (
        " --endpoint-url http://rustfs.local-infra.svc.cluster.local:9000"
    )


@pytest.mark.parametrize("is_dev", [True, False])
def test_get_ocw_studio_api_url(settings, mocker, is_dev):
    """get_cli_endpoint_url should return the correct value based on environment"""
    settings.OCW_STUDIO_PIPELINE_API_URL = None
    mock_is_dev = mocker.patch("content_sync.utils.is_dev")
    mock_is_dev.return_value = is_dev
    ocw_studio_api_url = get_ocw_studio_api_url()
    expected_ocw_studio_api_url = (
        "http://10.1.0.102:8043" if is_dev else settings.SITE_BASE_URL
    )
    assert ocw_studio_api_url == expected_ocw_studio_api_url


def test_get_ocw_studio_api_url_configured(settings, mocker):
    """OCW_STUDIO_PIPELINE_API_URL should override the compose address in dev"""
    settings.OCW_STUDIO_PIPELINE_API_URL = "https://studio.ocw.example.test"
    mocker.patch("content_sync.utils.is_dev", return_value=True)
    assert get_ocw_studio_api_url() == "https://studio.ocw.example.test"


@pytest.mark.parametrize("version", [VERSION_DRAFT, VERSION_LIVE])
@pytest.mark.parametrize("offline", [False, True])
def test_get_publishable_sites(settings, mocker, mass_build_websites, version, offline):
    """get_publishable_sites should return a queryset of sites that have been published before"""
    unpublished_site = mass_build_websites[0]
    if version == VERSION_DRAFT:
        unpublished_site.draft_publish_date = None
    else:
        unpublished_site.publish_date = None
    unpublished_site.save()
    for index, test_site_slug in enumerate(settings.OCW_TEST_SITE_SLUGS):
        test_site = mass_build_websites[index + 1]
        test_site.name = test_site_slug
        test_site.save()
    assert len(mass_build_websites) == 7

    publishable_sites_count = 4

    if offline:
        WebsiteContentFactory.create(
            type=CONTENT_TYPE_METADATA,
            metadata={"hide_download": True},
            website=mass_build_websites[4],
        )
        publishable_sites_count = 3

    publishable_sites = get_publishable_sites(version, is_offline=offline)
    assert publishable_sites.count() == publishable_sites_count


@pytest.mark.parametrize("version", [VERSION_DRAFT, VERSION_LIVE])
def test_get_site_content_branch(settings, mocker, mass_build_websites, version):
    """get_publishable_sites should return the proper git branch based on version"""
    site_content_branch = get_site_content_branch(version)
    if version == VERSION_DRAFT:
        assert site_content_branch == settings.GIT_BRANCH_PREVIEW
    else:
        assert site_content_branch == settings.GIT_BRANCH_RELEASE


@pytest.mark.parametrize("build_target", [TARGET_OFFLINE, TARGET_ONLINE])
@pytest.mark.parametrize("pipeline_name", [VERSION_DRAFT, VERSION_LIVE])
@pytest.mark.parametrize("default_args", [TEST_DEFAULT_HUGO_ARGS])
@pytest.mark.parametrize("override_args", HUGO_ARG_TEST_OVERRIDES)
def test_get_hugo_arg_string(build_target, pipeline_name, default_args, override_args):
    """get_hugo_arg_string should return a string that can be passed to the hugo executable with the appropriate overrides if specified"""
    override_string = override_args["input"]
    expected_overrides = override_args["output"]
    arg_string = get_hugo_arg_string(
        build_target, pipeline_name, default_args, override_string
    )
    for key in default_args:
        value = default_args[key]
        expected_string = f"{key} {value}" if value != "" else key
        if key not in expected_overrides:
            assert expected_string in arg_string
        else:
            assert expected_string not in arg_string
    for key in expected_overrides:
        value = expected_overrides[key]
        expected_string = f"{key} {value}" if value != "" else key
        assert expected_string in arg_string


def test_check_matching_tags():
    """check_matching_tags should throw an exception if the tags don't match"""
    uneven_tags_test_file = os.path.join(  # noqa: PTH118
        os.path.dirname(__file__),  # noqa: PTH120
        UNEVEN_TAGS_TEST_FILE,
    )
    even_tags_test_file = os.path.join(  # noqa: PTH118
        os.path.dirname(__file__),  # noqa: PTH120
        EVEN_TAGS_TEST_FILE,
    )
    with open(  # noqa: PTH123
        uneven_tags_test_file, encoding="utf-8"
    ) as test_config_file:
        test_config = test_config_file.read()
        with pytest.raises(ValueError):  # noqa: PT011
            check_matching_tags(test_config, DEV_START, DEV_END)
        assert check_matching_tags(test_config, NON_DEV_START, NON_DEV_END) is True
    with open(  # noqa: PTH123
        even_tags_test_file, encoding="utf-8"
    ) as test_config_file:
        test_config = test_config_file.read()
        assert check_matching_tags(test_config, DEV_START, DEV_END) is True
        assert check_matching_tags(test_config, NON_DEV_START, NON_DEV_END) is True


@pytest.mark.parametrize(
    ("start_tag", "end_tag", "expected"),
    [
        (DEV_START, DEV_END, EXPECTED_REMAINING_STRING_DEV),
        (NON_DEV_START, NON_DEV_END, EXPECTED_REMAINING_STRING_NON_DEV),
    ],
)
def test_strip_lines_between(start_tag, end_tag, expected):
    """Check that strip_lines_between strips the expected content"""
    even_tags_test_file = os.path.join(  # noqa: PTH118
        os.path.dirname(__file__),  # noqa: PTH120
        EVEN_TAGS_TEST_FILE,
    )
    with open(  # noqa: PTH123
        even_tags_test_file, encoding="utf-8"
    ) as test_config_file:
        test_config = test_config_file.read()
        assert expected == strip_lines_between(test_config, start_tag, end_tag)


@pytest.mark.parametrize(
    ("start_tag", "end_tag"),
    [
        ("# DEV START", "# DEV END"),
        ("# STARTT DEV", "# END DEV"),
        ("# START DEV", "# ENDD DEV"),
        ("#START DEV", "# END DEV"),
        ("# START DEV", "#END DEV"),
        ("# START PROD", "# END DEV"),
        ("# START DEV", "# END PROD"),
    ],
)
def test_bad_tags(start_tag, end_tag):
    """Make sure errors are thrown if a bad combination of start_tag and end_tag are passed"""
    even_tags_test_file = os.path.join(  # noqa: PTH118
        os.path.dirname(__file__),  # noqa: PTH120
        EVEN_TAGS_TEST_FILE,
    )
    with open(  # noqa: PTH123
        even_tags_test_file, encoding="utf-8"
    ) as test_config_file:
        test_config = test_config_file.read()
        with pytest.raises(ValueError):  # noqa: PT011
            check_matching_tags(test_config, start_tag, end_tag)


@pytest.mark.parametrize(
    ("theme_slug", "extra_themes", "expected"),
    [
        (None, ["ocw-course-v3"], False),
        ("", ["ocw-course-v3"], False),
        ("ocw-course-v3", ["ocw-course-v3"], True),
        ("ocw-course-v3", ["ocw-course-v3", "ocw-course-v4"], True),
        ("ocw-course-v2", ["ocw-course-v3"], False),
        ("ocw-course-v3", [], False),
    ],
)
def test_is_extra_theme(settings, theme_slug, extra_themes, expected):
    """is_extra_theme should return True only if theme_slug is in OCW_EXTRA_COURSE_THEMES"""
    settings.OCW_EXTRA_COURSE_THEMES = extra_themes
    assert is_extra_theme(theme_slug) == expected


@pytest.mark.parametrize(
    ("starter_slug", "expected"),
    [
        ("ocw-course-v2", ["ocw-course-v3", "ocw-course-v4"]),
        ("ocw-www", []),
        (None, []),
    ],
)
def test_get_extra_course_themes(settings, starter_slug, expected):
    """Only sites on the default course theme should also be built with the extra themes"""
    settings.OCW_DEFAULT_COURSE_THEME = "ocw-course-v2"
    settings.OCW_EXTRA_COURSE_THEMES = ["ocw-course-v3", "ocw-course-v4"]
    website = WebsiteFactory.create(
        starter=WebsiteStarterFactory.create(slug=starter_slug)
        if starter_slug
        else None
    )
    assert get_extra_course_themes(website) == expected


def _compose_address_excerpts(rendered, context=40):
    """Return short excerpts around each compose address in a rendered pipeline.

    Rendered pipelines are a single JSON line, so reporting the matching line
    means dumping the whole definition into the failure output.
    """
    excerpts = []
    start = 0
    while (found := rendered.find("10.1.0.", start)) != -1:
        excerpts.append(
            rendered[max(0, found - context) : found + context].replace("\n", " ")
        )
        start = found + 1
    return excerpts


def test_no_compose_addresses_in_rendered_pipelines(settings, mocker):
    """No pipeline definition should render a docker-compose address.

    Every hardcoded 10.1.0.x in this codebase is a docker-compose network IP
    that exists only in that setup, so a pipeline that embeds one hangs against
    an address that never answers. Asserting on the rendered definitions rather
    than on the accessors is what makes this a guard: it fails for a pipeline
    that bypasses the accessors, or that resolves an endpoint at import time
    and so never sees the configured value.

    SitePipelineDefinition is covered in its own test, where the config object
    it needs is already built.
    """
    mocker.patch("content_sync.utils.is_dev", return_value=True)
    settings.AWS_S3_ENDPOINT_URL = "http://objectstore.test:9000"
    settings.OCW_STUDIO_PIPELINE_API_URL = "https://studio.test"
    settings.STATIC_API_BASE_URL_DRAFT = "https://draft.test"
    settings.STATIC_API_BASE_URL_LIVE = "https://live.test"
    settings.STATIC_API_BASE_URL_TEST = "https://test.test"

    definitions = {
        "theme_assets": ThemeAssetsPipelineDefinition(
            artifacts_bucket="artifacts_bucket",
            preview_bucket="preview_bucket",
            publish_bucket="publish_bucket",
            test_bucket="test_bucket",
            ocw_hugo_themes_branch="main",
        ),
        "s3_bucket_sync": S3BucketSyncPipelineDefinition(
            import_bucket="import_bucket",
            storage_bucket="storage_bucket",
        ),
        "remove_unpublished_sites": UnpublishedSiteRemovalPipelineDefinition(),
    }

    offenders = {
        name: _compose_address_excerpts(definition.json())
        for name, definition in definitions.items()
    }
    offenders = {name: hits for name, hits in offenders.items() if hits}
    assert offenders == {}, f"compose addresses leaked through: {offenders}"


def test_configured_endpoint_reaches_rendered_pipelines(settings, mocker):
    """The configured endpoint should appear in the pipelines that use it."""
    mocker.patch("content_sync.utils.is_dev", return_value=True)
    settings.AWS_S3_ENDPOINT_URL = "http://objectstore.test:9000"

    theme_assets = ThemeAssetsPipelineDefinition(
        artifacts_bucket="artifacts_bucket",
        preview_bucket="preview_bucket",
        publish_bucket="publish_bucket",
        test_bucket="test_bucket",
        ocw_hugo_themes_branch="main",
    )
    bucket_sync = S3BucketSyncPipelineDefinition(
        import_bucket="import_bucket",
        storage_bucket="storage_bucket",
    )

    assert "objectstore.test:9000" in theme_assets.json()
    assert "objectstore.test:9000" in bucket_sync.json()

    remove_unpublished = UnpublishedSiteRemovalPipelineDefinition()
    assert "objectstore.test:9000" in remove_unpublished.json()


@pytest.mark.parametrize(
    ("tag_releases", "dev", "pointer", "expected"),
    [
        (True, False, "release-candidate", OCW_HUGO_RC_TAG_REGEX),
        (True, False, "release", OCW_HUGO_PRODUCTION_TAG_REGEX),
        (False, False, "release-candidate", None),
        (False, False, "release", None),
        (True, True, "release-candidate", None),
        (True, False, "main", None),
        (True, False, "", None),
        (True, False, None, None),
    ],
)
def test_get_hugo_tag_regex(  # noqa: PLR0913, PLR0917
    mocker, settings, tag_releases, dev, pointer, expected
):
    """Only a release pointer outside dev follows tags, and only when tag releases are on"""
    settings.OCW_HUGO_TAG_RELEASES = tag_releases
    mocker.patch("content_sync.utils.is_dev", return_value=dev)
    assert get_hugo_tag_regex(pointer) == expected


@pytest.mark.parametrize(
    ("regex", "tag", "matches"),
    [
        (OCW_HUGO_RC_TAG_REGEX, "2026.11.3.1", True),
        (OCW_HUGO_RC_TAG_REGEX, "2026.11.3", False),
        (OCW_HUGO_RC_TAG_REGEX, "v1.164.0", False),
        (OCW_HUGO_RC_TAG_REGEX, "production/2026.11.3.1", False),
        (OCW_HUGO_RC_TAG_REGEX, "abandoned/2026.11.3.1", False),
        (OCW_HUGO_PRODUCTION_TAG_REGEX, "production/2026.11.3.1", True),
        (OCW_HUGO_PRODUCTION_TAG_REGEX, "2026.11.3.1", False),
        (OCW_HUGO_PRODUCTION_TAG_REGEX, "production/v1.164.0", False),
        (OCW_HUGO_PRODUCTION_TAG_REGEX, "xproduction/2026.11.3.1", False),
    ],
)
def test_hugo_tag_regexes(regex, tag, matches):
    """Release tags match the RC pattern and only production/ tags match the production one"""
    assert bool(re.search(regex, tag)) is matches


@pytest.mark.django_db
def test_finish_content_delete_removes_deleted_content():
    """Content that is still deleted is removed for good"""
    content = WebsiteContentFactory.create()
    content.delete()
    assert finish_content_delete(content.pk) is True
    assert not WebsiteContent.all_objects.filter(pk=content.pk).exists()
    # Already gone: nothing to do, and nothing to keep.
    assert finish_content_delete(content.pk) is True


@pytest.mark.django_db
def test_finish_content_delete_keeps_restored_content():
    """Content restored while its file was being removed is kept"""
    content = WebsiteContentFactory.create()
    content.delete()
    content.undelete()
    ContentSyncState.objects.update_or_create(
        content=content,
        defaults={"synced_checksum": "abc", "data": {"filepath": "content/a.md"}},
    )
    with CaptureQueriesContext(connection) as queries:
        assert finish_content_delete(content.pk) is False
    assert WebsiteContent.objects.filter(pk=content.pk).exists()
    # The next sync has to write the file back.
    sync_state = ContentSyncState.objects.get(content=content)
    assert sync_state.synced_checksum is None
    assert sync_state.data is None
    assert any("FOR UPDATE" in query["sql"] for query in queries.captured_queries)
