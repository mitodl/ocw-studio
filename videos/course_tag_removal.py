"""Remove the course URL slug tag that Studio used to add to YouTube videos"""

from typing import TYPE_CHECKING

from django.conf import settings
from django.db.models.fields.json import KT

from videos.utils import get_course_tag, parse_tags
from websites.constants import RESOURCE_TYPE_VIDEO
from websites.models import Website, WebsiteContent
from websites.utils import get_dict_query_field

if TYPE_CHECKING:
    from collections.abc import Iterator


def strip_course_tags(tags: list[str], slugs: set[str]) -> list[str]:
    """
    Drop every tag equal to one of the slugs, ignoring case.

    Entries holding several comma-separated tags are split into separate tags.
    All other tags keep their text, case and order.

    Args:
        tags (list[str]): Tags as YouTube or Studio holds them
        slugs (set[str]): Lowercase course slugs to drop

    Returns:
        list[str]: The remaining tags
    """
    return [
        part
        for tag in tags
        for part in (piece.strip() for piece in tag.split(","))
        if part and part.lower() not in slugs
    ]


def iter_course_tag_candidates() -> Iterator[str]:
    """
    Yield the YouTube IDs of videos whose Studio tags still hold their course slug.

    Ordered by site name, then resource, so sites are finished one at a time.
    Each YouTube ID is yielded once, even when several resources use it.
    """
    id_field = get_dict_query_field("metadata", settings.YT_FIELD_ID)
    tags_field = get_dict_query_field("metadata", settings.YT_FIELD_TAGS)
    rows = list(
        WebsiteContent.objects.filter(metadata__resourcetype=RESOURCE_TYPE_VIDEO)
        .annotate(youtube_id=KT(id_field), studio_tags=KT(tags_field))
        .exclude(youtube_id__isnull=True)
        .exclude(youtube_id="")
        .exclude(studio_tags__isnull=True)
        .exclude(studio_tags="")
        .order_by("website__name", "id")
        .values_list("website_id", "youtube_id", "studio_tags")
    )
    sites = Website.objects.filter(pk__in={row[0] for row in rows}).select_related(
        "starter"
    )
    slugs = {site.pk: get_course_tag(site).lower() for site in sites}

    seen = set()
    for website_id, youtube_id, studio_tags in rows:
        slug = slugs.get(website_id)
        if slug and youtube_id not in seen and slug in parse_tags(studio_tags):
            seen.add(youtube_id)
            yield youtube_id
