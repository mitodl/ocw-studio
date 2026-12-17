"""
Content that is shared between sites.

A collection in a site config can carry a ``shared`` block. Content of that
type then exists as one copy per site, and copies of the same thing have the
same ``text_id`` (which is only unique within a website). This module finds
copies on other sites, and keeps them in step when one is edited.

Nothing here is specific to any one content type; the config decides.
"""

import re
from collections import defaultdict

from django.db import transaction
from django.db.models import Q
from mitol.common.utils.datetime import now_in_utc

from content_sync.api import update_website_backend, upsert_content_sync_state
from websites.models import Website, WebsiteContent
from websites.site_config_api import SiteConfig

SEARCH_LIMIT = 20
MAX_SITES_LISTED = 5
MIN_TOKEN_LENGTH = 2


def get_shared_config(website: Website, content_type: str) -> dict | None:
    """Return the ``shared`` block of a content type's collection, if it has one"""
    if website.starter is None:
        return None
    config_item = SiteConfig(website.starter.config).find_item_by_name(content_type)
    if config_item is None:
        return None
    return config_item.item.get("shared")


def tokenize(text: str) -> list[str]:
    """
    Split text into lowercase words, dropping punctuation and one-letter words.

    Dropping one-letter words is what makes a middle initial irrelevant, and
    ignoring punctuation and order means "Y, X" and "X Y" give the same tokens.
    """
    return [
        token
        for token in re.findall(r"[^\W_]+", (text or "").lower())
        if len(token) >= MIN_TOKEN_LENGTH
    ]


def _match_values(content: WebsiteContent, match_fields: list[str]) -> list[str]:
    """Words of the fields a search runs against"""
    metadata = content.metadata or {}
    if not match_fields:
        return tokenize(content.title)
    words = []
    for field in match_fields:
        words.extend(tokenize(str(metadata.get(field) or "")))
    return words


def _score(tokens: list[str], words: list[str]) -> int:
    """How many typed tokens start one of the content's words"""
    return sum(1 for token in tokens if any(word.startswith(token) for word in words))


def _token_filter(tokens: list[str], match_fields: list[str]) -> Q:
    """Build a filter for content that contains any typed token"""
    token_filter = Q()
    for token in tokens:
        if match_fields:
            for field in match_fields:
                token_filter |= Q(**{f"metadata__{field}__icontains": token})
        else:
            token_filter |= Q(title__icontains=token)
    return token_filter


def _copies_queryset(shared: dict, content_type: str):
    """All copies of a shared type, on any site that uses a listed starter"""
    return WebsiteContent.objects.filter(
        type=content_type,
        website__starter__slug__in=shared.get("starters") or [],
    )


def search_shared_content(website: Website, content_type: str, query: str) -> list:
    """
    Find content of this type on other sites that matches the typed text.

    Words listed under ``ignore_words`` in the config (salutations, say) are
    dropped from the typed text. A remaining word that matches nothing does
    not rule a result out: results are ranked by how many typed words they
    match and only the best-matching group is returned. Copies of one thing
    (same text_id) are returned once, with the sites that hold it.
    """
    shared = get_shared_config(website, content_type)
    if not shared:
        return []
    ignored = {word.lower() for word in shared.get("ignore_words") or []}
    tokens = [token for token in tokenize(query) if token not in ignored]
    if not tokens:
        return []
    match_fields = shared.get("match_fields") or []

    queryset = (
        _copies_queryset(shared, content_type)
        .exclude(website=website)
        .filter(_token_filter(tokens, match_fields))
        .select_related("website")
        .order_by("-updated_on")
    )
    if shared.get("published_only"):
        queryset = queryset.filter(website__publish_date__isnull=False)

    already_here = set(
        WebsiteContent.objects.filter(website=website, type=content_type).values_list(
            "text_id", flat=True
        )
    )

    groups = {}
    sites = defaultdict(list)
    for content in queryset.iterator():
        if content.text_id in already_here:
            continue
        sites[content.text_id].append(content.website)
        if content.text_id in groups:
            continue  # the first seen is the most recently updated copy
        score = _score(tokens, _match_values(content, match_fields))
        if score:
            groups[content.text_id] = (score, content)

    if not groups:
        return []
    best = max(score for score, _ in groups.values())
    results = [
        {
            "text_id": content.text_id,
            "title": content.title,
            "metadata": content.metadata or {},
            "site_count": len(sites[content.text_id]),
            "sites": [
                {"name": site.name, "title": site.title, "short_id": site.short_id}
                for site in sites[content.text_id][:MAX_SITES_LISTED]
            ],
        }
        for score, content in groups.values()
        if score == best
    ]
    results.sort(key=lambda result: (-result["site_count"], result["title"] or ""))
    return results[:SEARCH_LIMIT]


def find_shared_source(
    website: Website, content_type: str, text_id: str
) -> WebsiteContent | None:
    """Return the most recently updated copy of a shared thing on another site"""
    shared = get_shared_config(website, content_type)
    if not shared:
        return None
    return (
        _copies_queryset(shared, content_type)
        .filter(text_id=text_id)
        .exclude(website=website)
        .order_by("-updated_on")
        .first()
    )


def shared_values(source: WebsiteContent, shared: dict) -> dict:
    """Return the values of a copy that travel between sites (not local fields)"""
    local_fields = set(shared.get("local_fields") or [])
    return {
        "title": source.title,
        "markdown": source.markdown,
        "metadata": {
            key: value
            for key, value in (source.metadata or {}).items()
            if key not in local_fields
        },
    }


def propagate_shared_content(instance: WebsiteContent, user=None) -> list[Website]:
    """
    Write an edited copy's shared values to every other copy.

    Call inside the transaction that saved ``instance``. The other copies are
    written with a bulk update, so their save path (and this function) is not
    re-entered; their sync state and their sites' unpublished flags are
    brought up to date by hand. Returns the sites whose content changed, so
    the caller can queue a backend sync for each once the transaction commits.
    """
    shared = get_shared_config(instance.website, instance.type)
    if not shared:
        return []
    values = shared_values(instance, shared)
    local_fields = set(shared.get("local_fields") or [])

    siblings = list(
        _copies_queryset(shared, instance.type)
        .filter(text_id=instance.text_id)
        .exclude(pk=instance.pk)
        .select_related("website")
        .select_for_update(of=("self",))
    )
    changed = []
    now = now_in_utc()
    for sibling in siblings:
        local = {
            key: value
            for key, value in (sibling.metadata or {}).items()
            if key in local_fields
        }
        new_metadata = {**values["metadata"], **local}
        if (
            sibling.title == values["title"]
            and sibling.markdown == values["markdown"]
            and (sibling.metadata or {}) == new_metadata
        ):
            continue
        sibling.title = values["title"]
        sibling.markdown = values["markdown"]
        sibling.metadata = new_metadata
        sibling.updated_on = now
        if user is not None:
            sibling.updated_by = user
        changed.append(sibling)

    if not changed:
        return []
    WebsiteContent.objects.bulk_update(
        changed, ["title", "markdown", "metadata", "updated_on", "updated_by"]
    )
    for sibling in changed:
        upsert_content_sync_state(sibling)
    websites = list(
        {sibling.website_id: sibling.website for sibling in changed}.values()
    )
    Website.objects.filter(pk__in=[site.pk for site in websites]).update(
        has_unpublished_live=True, has_unpublished_draft=True
    )
    return websites


def queue_backend_sync(websites: list[Website]):
    """Queue a content sync for each site once the current transaction commits"""
    for website in websites:
        transaction.on_commit(lambda site=website: update_website_backend(site))
