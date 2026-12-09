"""Tests for videos.course_tag_removal"""

from unittest.mock import MagicMock

import pytest
from googleapiclient.errors import HttpError

from videos.conftest import MockHttpErrorResponse
from videos.course_tag_removal import (
    CourseTagRemovalSummary,
    iter_course_tag_candidates,
    remove_course_tags,
    strip_course_tags,
)
from videos.utils import get_course_tag
from videos.youtube import API_QUOTA_ERROR_MSG
from websites.constants import PUBLISH_STATUS_SUCCEEDED, RESOURCE_TYPE_VIDEO
from websites.factories import (
    WebsiteContentFactory,
    WebsiteFactory,
    WebsiteStarterFactory,
)
from websites.models import Website, WebsiteContent, WebsiteStarter

pytestmark = pytest.mark.django_db


def make_video(website, youtube_id, tags, resourcetype=RESOURCE_TYPE_VIDEO):
    """Create a resource with the given YouTube ID and Studio tags"""
    video_metadata = {"video_tags": tags}
    if youtube_id:
        video_metadata["youtube_id"] = youtube_id
    return WebsiteContentFactory.create(
        website=website,
        metadata={"resourcetype": resourcetype, "video_metadata": video_metadata},
    )


@pytest.mark.parametrize(
    ("tags", "expected"),
    [
        (["Python", "18-01-fall-2020", "Django"], ["Python", "Django"]),
        (["Python, Django, 18-01-FALL-2020"], ["Python", "Django"]),
        (
            ["18-01-fall-2020-notes", "about 18-01-fall-2020"],
            ["18-01-fall-2020-notes", "about 18-01-fall-2020"],
        ),
        (["Python", " ", ""], ["Python"]),
        ([], []),
    ],
)
def test_strip_course_tags(tags, expected):
    """Only whole tags equal to a slug are dropped, the rest keep their text"""
    assert strip_course_tags(tags, {"18-01-fall-2020"}) == expected


def test_iter_course_tag_candidates():
    """Only videos whose Studio tags hold their own course slug are listed, once each"""
    site_a = WebsiteFactory.create(name="a-course", url_path="courses/a-course")
    site_b = WebsiteFactory.create(name="b-course", url_path="courses/b-course")
    slug_a = get_course_tag(site_a)
    slug_b = get_course_tag(site_b)

    make_video(site_b, "yt_b1", f"Physics, {slug_b}")
    make_video(site_a, "yt_a1", f"Lecture, {slug_a.upper()}")
    make_video(site_a, "yt_a2", "Lecture")
    make_video(site_a, None, slug_a)
    make_video(site_b, "yt_a1", slug_b)
    make_video(site_a, "yt_page", slug_a, resourcetype="Document")

    assert list(iter_course_tag_candidates()) == ["yt_a1", "yt_b1"]


def test_iter_course_tag_candidates_skips_site_without_slug():
    """A site with no URL path has no slug to remove"""
    site = WebsiteFactory.create(name="no-path", url_path=None)
    make_video(site, "yt_1", "Lecture")

    assert list(iter_course_tag_candidates()) == []


def mock_youtube(snippets, update_errors=None):
    """Make a YouTubeApi stand-in: list returns these snippets, update raises for some IDs"""
    youtube = MagicMock()
    videos = youtube.client.videos.return_value
    videos.list.return_value.execute.return_value = {
        "items": [
            {"id": youtube_id, "snippet": snippet}
            for youtube_id, snippet in snippets.items()
        ]
    }
    errors = update_errors or {}

    def update(part, body):
        request = MagicMock()
        if body["id"] in errors:
            request.execute.side_effect = errors[body["id"]]
        return request

    videos.update.side_effect = update
    return youtube


def sent_tags(youtube):
    """Return the tags each videos.update call sent, by YouTube ID"""
    return {
        call.kwargs["body"]["id"]: call.kwargs["body"]["snippet"]["tags"]
        for call in youtube.client.videos.return_value.update.call_args_list
    }


def studio_tags(resource):
    """Return the resource's Studio tags as saved"""
    resource.refresh_from_db()
    return resource.metadata["video_metadata"]["video_tags"]


@pytest.fixture
def site():
    """Create a course site with a URL slug"""
    return WebsiteFactory.create(name="a-course", url_path="courses/a-course")


def test_remove_course_tags_youtube_then_studio(site):
    """The slug leaves YouTube and Studio, other tags and fields stay"""
    slug = get_course_tag(site)
    resource = make_video(site, "yt_1", f"Lecture, {slug}")
    youtube = mock_youtube(
        {"yt_1": {"title": "Lecture 1", "categoryId": "27", "tags": ["Lecture", slug]}}
    )

    summary = remove_course_tags(youtube, quota_limit=6500)

    update = youtube.client.videos.return_value.update
    assert update.call_args.kwargs["part"] == "snippet"
    assert update.call_args.kwargs["body"]["snippet"]["title"] == "Lecture 1"
    assert sent_tags(youtube) == {"yt_1": ["Lecture"]}
    assert studio_tags(resource) == "Lecture"
    assert summary == CourseTagRemovalSummary(youtube_updated=1, quota_used=51)


def test_remove_course_tags_studio_only_when_youtube_clean(site):
    """No YouTube update is spent when only Studio has the slug"""
    resource = make_video(site, "yt_1", f"Lecture, {get_course_tag(site)}")
    youtube = mock_youtube({"yt_1": {"title": "Lecture 1", "tags": ["Lecture"]}})

    summary = remove_course_tags(youtube, quota_limit=6500)

    assert sent_tags(youtube) == {}
    assert studio_tags(resource) == "Lecture"
    assert summary == CourseTagRemovalSummary(studio_only=1, quota_used=1)


def test_remove_course_tags_video_missing_on_youtube(site):
    """Studio is cleaned when the video is gone from YouTube, so it is not listed again"""
    resource = make_video(site, "yt_gone", f"{get_course_tag(site)}, Lecture")
    youtube = mock_youtube({})

    summary = remove_course_tags(youtube, quota_limit=6500)

    assert sent_tags(youtube) == {}
    assert studio_tags(resource) == "Lecture"
    assert summary == CourseTagRemovalSummary(studio_only=1, quota_used=1)
    assert list(iter_course_tag_candidates()) == []


def test_remove_course_tags_shared_video(site):
    """A video used by two courses loses both slugs, on YouTube and in both resources"""
    other_site = WebsiteFactory.create(name="b-course", url_path="courses/b-course")
    slug_a, slug_b = get_course_tag(site), get_course_tag(other_site)
    resource_a = make_video(site, "yt_1", f"Lecture, {slug_a}")
    resource_b = make_video(other_site, "yt_1", f"{slug_b}, Physics")
    youtube = mock_youtube(
        {"yt_1": {"title": "T", "tags": ["Lecture", slug_a, slug_b, "Physics"]}}
    )

    summary = remove_course_tags(youtube, quota_limit=6500)

    assert sent_tags(youtube) == {"yt_1": ["Lecture", "Physics"]}
    assert studio_tags(resource_a) == "Lecture"
    assert studio_tags(resource_b) == "Physics"
    assert summary.youtube_updated == 1


def test_remove_course_tags_error_keeps_studio(site):
    """A failed YouTube update leaves Studio as it was and the run goes on"""
    slug = get_course_tag(site)
    failing = make_video(site, "yt_1", f"Lecture, {slug}")
    working = make_video(site, "yt_2", f"Lab, {slug}")
    youtube = mock_youtube(
        {
            "yt_1": {"title": "T1", "tags": [slug]},
            "yt_2": {"title": "T2", "tags": ["Lab", slug]},
        },
        update_errors={"yt_1": HttpError(MockHttpErrorResponse(500), b"backend")},
    )

    summary = remove_course_tags(youtube, quota_limit=6500)

    assert studio_tags(failing) == f"Lecture, {slug}"
    assert studio_tags(working) == "Lab"
    assert summary == CourseTagRemovalSummary(
        youtube_updated=1, errors=1, quota_used=101
    )


def test_remove_course_tags_quota_error_stops(site):
    """A YouTube quota error ends the run, leaving Studio as it was"""
    slug = get_course_tag(site)
    first = make_video(site, "yt_1", f"Lecture, {slug}")
    second = make_video(site, "yt_2", f"Lab, {slug}")
    youtube = mock_youtube(
        {"yt_1": {"tags": [slug]}, "yt_2": {"tags": [slug]}},
        update_errors={
            "yt_1": HttpError(
                MockHttpErrorResponse(403), str.encode(API_QUOTA_ERROR_MSG, "utf-8")
            )
        },
    )

    summary = remove_course_tags(youtube, quota_limit=6500)

    assert list(sent_tags(youtube)) == ["yt_1"]
    assert studio_tags(first) == f"Lecture, {slug}"
    assert studio_tags(second) == f"Lab, {slug}"
    assert summary.youtube_updated == 0
    assert summary.remaining == 2


@pytest.mark.parametrize(
    ("quota_limit", "updated", "remaining"), [(101, 2, 1), (50, 0, 3), (0, 0, 3)]
)
def test_remove_course_tags_budget(site, quota_limit, updated, remaining):
    """The run stops before a call would pass the quota limit"""
    slug = get_course_tag(site)
    resources = [make_video(site, f"yt_{n}", f"Lecture, {slug}") for n in range(3)]
    youtube = mock_youtube({f"yt_{n}": {"tags": ["Lecture", slug]} for n in range(3)})

    summary = remove_course_tags(youtube, quota_limit=quota_limit)

    assert summary.youtube_updated == updated
    assert summary.remaining == remaining
    assert summary.quota_used <= quota_limit
    assert [studio_tags(r) for r in resources].count("Lecture") == updated


def test_iter_course_tag_candidates_loads_each_starter_once(mocker):
    """Sites sharing a starter share one parsed starter config"""
    starter = WebsiteStarterFactory.create()
    for name in ("a-course", "b-course"):
        site = WebsiteFactory.create(
            name=name, url_path=f"courses/{name}", starter=starter
        )
        make_video(site, f"yt_{name}", get_course_tag(site))
    spy = mocker.spy(WebsiteStarter, "from_db")

    assert list(iter_course_tag_candidates()) == ["yt_a-course", "yt_b-course"]
    assert spy.call_count == 1


def test_remove_course_tags_keeps_concurrent_changes(site):
    """Changes made while YouTube is updated survive the Studio write"""
    slug = get_course_tag(site)
    resource = make_video(site, "yt_1", f"Lecture, {slug}")
    youtube = mock_youtube({"yt_1": {"title": "T", "tags": ["Lecture", slug]}})

    def publish_and_edit(part, body):
        Website.objects.filter(pk=site.pk).update(
            live_publish_status=PUBLISH_STATUS_SUCCEEDED
        )
        edited = {**resource.metadata, "description": "Edited meanwhile"}
        WebsiteContent.objects.filter(pk=resource.pk).update(metadata=edited)
        return MagicMock()

    youtube.client.videos.return_value.update.side_effect = publish_and_edit

    remove_course_tags(youtube, quota_limit=6500)

    site.refresh_from_db()
    assert site.live_publish_status == PUBLISH_STATUS_SUCCEEDED
    assert studio_tags(resource) == "Lecture"
    assert resource.metadata["description"] == "Edited meanwhile"


def test_remove_course_tags_skips_caption_sync(site, mocker):
    """The Studio write does not start caption or file size syncs"""
    mock_sync = mocker.patch("videos.signals.sync_video_captions_and_transcripts")
    mock_file_size = mocker.patch("videos.signals.populate_video_file_size")
    slug = get_course_tag(site)
    resource = WebsiteContentFactory.create(
        website=site,
        metadata={
            "resourcetype": RESOURCE_TYPE_VIDEO,
            "video_metadata": {
                "youtube_id": "yt_1",
                "video_tags": f"Lecture, {slug}",
                "source": "youtube",
            },
            "video_files": {"archive_url": "https://archive.org/video.mp4"},
        },
    )
    mock_sync.reset_mock()
    mock_file_size.reset_mock()

    remove_course_tags(mock_youtube({"yt_1": {"tags": [slug]}}), quota_limit=6500)

    assert studio_tags(resource) == "Lecture"
    mock_sync.assert_not_called()
    mock_file_size.delay.assert_not_called()


def test_remove_course_tags_charges_failed_list_calls(site):
    """Failed videos.list calls count toward the quota, so errors cannot overspend"""
    slug = get_course_tag(site)
    for n in range(101):
        make_video(site, f"yt_{n}", f"Lecture, {slug}")
    youtube = mock_youtube({})
    list_call = youtube.client.videos.return_value.list
    list_call.return_value.execute.side_effect = HttpError(
        MockHttpErrorResponse(500), b"backend"
    )

    summary = remove_course_tags(youtube, quota_limit=2)

    assert list_call.call_count == 2
    assert summary.quota_used == 2
    assert summary.errors == 100
    assert summary.remaining == 1


def test_remove_course_tags_nothing_left(site):
    """With no tagged videos left, a run makes no YouTube calls and spends no quota"""
    make_video(site, "yt_clean", "Lecture")
    youtube = mock_youtube({})

    summary = remove_course_tags(youtube, quota_limit=6500)

    youtube.client.videos.return_value.list.assert_not_called()
    youtube.client.videos.return_value.update.assert_not_called()
    assert summary == CourseTagRemovalSummary()
