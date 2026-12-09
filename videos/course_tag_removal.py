"""Remove the course URL slug tag that Studio used to add to YouTube videos"""

import logging
from collections import defaultdict
from dataclasses import dataclass
from itertools import batched
from typing import TYPE_CHECKING

from django.conf import settings
from django.db.models.fields.json import KT
from googleapiclient.errors import HttpError

from videos.constants import (
    QUOTA_COST_VIDEO_LIST,
    QUOTA_COST_VIDEO_UPDATE,
    YT_LIST_BATCH_SIZE,
)
from videos.utils import fetch_youtube_snippets, get_course_tag, parse_tags
from videos.youtube import API_QUOTA_ERROR_MSG
from websites.constants import RESOURCE_TYPE_VIDEO
from websites.models import Website, WebsiteContent
from websites.utils import get_dict_field, get_dict_query_field, set_dict_field

if TYPE_CHECKING:
    from collections.abc import Iterator

    from videos.youtube import YouTubeApi

log = logging.getLogger(__name__)


@dataclass
class CourseTagRemovalSummary:
    """What one removal run did"""

    youtube_updated: int = 0
    studio_only: int = 0
    errors: int = 0
    quota_used: int = 0
    remaining: int = 0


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
    # prefetch_related shares one parsed starter config across the sites using it
    sites = (
        Website.objects.filter(pk__in={row[0] for row in rows})
        .only("pk", "url_path", "starter")
        .prefetch_related("starter")
    )
    slugs = {site.pk: get_course_tag(site).lower() for site in sites}

    seen = set()
    for website_id, youtube_id, studio_tags in rows:
        slug = slugs.get(website_id)
        if slug and youtube_id not in seen and slug in parse_tags(studio_tags):
            seen.add(youtube_id)
            yield youtube_id


def _is_quota_error(exc: HttpError) -> bool:
    """Return True if YouTube refused the call because the daily quota is used up"""
    return API_QUOTA_ERROR_MSG in exc.content.decode("utf-8", errors="ignore").lower()


def _resources_by_youtube_id(youtube_ids: tuple[str, ...]) -> dict[str, list]:
    """Every video resource using each of these YouTube IDs"""
    id_field = get_dict_query_field("metadata", settings.YT_FIELD_ID)
    resources = defaultdict(list)
    for resource in (
        WebsiteContent.objects.filter(
            metadata__resourcetype=RESOURCE_TYPE_VIDEO,
            **{f"{id_field}__in": youtube_ids},
        )
        .select_related("website__starter")
        .order_by("id")
    ):
        resources[get_dict_field(resource.metadata, settings.YT_FIELD_ID)].append(
            resource
        )
    return resources


def _remove_from_video(  # noqa: PLR0913
    youtube: YouTubeApi,
    youtube_id: str,
    *,
    snippet: dict | None,
    resources: list,
    summary: CourseTagRemovalSummary,
    quota_limit: int,
) -> bool:
    """
    Remove the slugs from one YouTube video, then from its Studio resources.

    Returns False, changing nothing, when the YouTube update would pass the quota.
    """
    slugs = {slug for r in resources if (slug := get_course_tag(r.website).lower())}

    youtube_tags = (snippet or {}).get("tags", [])
    new_youtube_tags = strip_course_tags(youtube_tags, slugs)
    if snippet is not None and new_youtube_tags != strip_course_tags(
        youtube_tags, set()
    ):
        if summary.quota_used + QUOTA_COST_VIDEO_UPDATE > quota_limit:
            return False
        summary.quota_used += QUOTA_COST_VIDEO_UPDATE
        youtube.client.videos().update(
            part="snippet",
            body={"id": youtube_id, "snippet": {**snippet, "tags": new_youtube_tags}},
        ).execute()
        summary.youtube_updated += 1
    else:
        summary.studio_only += 1

    for resource in resources:
        # Re-read so edits and publish updates made during the YouTube calls survive
        fresh = WebsiteContent.objects.get(pk=resource.pk)
        studio_tags = get_dict_field(fresh.metadata, settings.YT_FIELD_TAGS) or ""
        new_studio_tags = strip_course_tags([studio_tags], slugs)
        if new_studio_tags != strip_course_tags([studio_tags], set()):
            set_dict_field(
                fresh.metadata, settings.YT_FIELD_TAGS, ", ".join(new_studio_tags)
            )
            # Only the tags change, so skip the caption and file size syncs
            fresh.skip_sync = True
            fresh.save(update_fields=["metadata", "updated_on"])
    return True


def _remove_from_batch(
    youtube: YouTubeApi,
    youtube_ids: tuple[str, ...],
    summary: CourseTagRemovalSummary,
    quota_limit: int,
) -> int:
    """Remove the slugs from a batch of videos, returning how many were handled"""
    if summary.quota_used + QUOTA_COST_VIDEO_LIST > quota_limit:
        return 0
    # Charged before the call, since YouTube charges failed calls too
    summary.quota_used += QUOTA_COST_VIDEO_LIST
    try:
        snippets = fetch_youtube_snippets(youtube, list(youtube_ids))
    except HttpError as exc:
        if _is_quota_error(exc):
            log.warning("YouTube quota used up while listing videos: %s", exc)
            return 0
        log.exception("Error listing YouTube videos %s", youtube_ids)
        summary.errors += len(youtube_ids)
        return len(youtube_ids)

    resources = _resources_by_youtube_id(youtube_ids)
    for handled, youtube_id in enumerate(youtube_ids):
        try:
            if not _remove_from_video(
                youtube,
                youtube_id,
                snippet=snippets.get(youtube_id),
                resources=resources[youtube_id],
                summary=summary,
                quota_limit=quota_limit,
            ):
                return handled
        except HttpError as exc:
            if _is_quota_error(exc):
                log.warning("YouTube quota used up at video %s: %s", youtube_id, exc)
                return handled
            log.exception("Error removing course tags from video %s", youtube_id)
            summary.errors += 1
        except Exception:
            log.exception("Error removing course tags from video %s", youtube_id)
            summary.errors += 1
    return len(youtube_ids)


def remove_course_tags(
    youtube: YouTubeApi, *, quota_limit: int
) -> CourseTagRemovalSummary:
    """
    Remove course slug tags from YouTube and Studio without passing quota_limit.

    YouTube is updated before Studio, so a video that fails keeps its Studio tags
    and is listed again on the next run.
    """
    summary = CourseTagRemovalSummary()
    batches = batched(iter_course_tag_candidates(), YT_LIST_BATCH_SIZE, strict=False)
    for batch in batches:
        handled = _remove_from_batch(youtube, batch, summary, quota_limit)
        if handled < len(batch):
            summary.remaining = (
                len(batch) - handled + sum(len(rest) for rest in batches)
            )
            break
    return summary
