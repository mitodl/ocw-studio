"""Tests for videos.course_tag_removal"""

import pytest

from videos.course_tag_removal import iter_course_tag_candidates, strip_course_tags
from videos.utils import get_course_tag
from websites.constants import RESOURCE_TYPE_VIDEO
from websites.factories import WebsiteContentFactory, WebsiteFactory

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
