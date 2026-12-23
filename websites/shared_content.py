"""
Content that is shared between sites.

A collection in a site config can carry a ``shared`` block. Content of that
type then exists as one copy per site, and copies of the same thing have the
same ``text_id`` (which is only unique within a website). This module finds
copies on other sites, and keeps them in step when one is edited.

Nothing here is specific to any one content type; the config decides.
"""

import logging
import re
import zlib
from collections import defaultdict

from django.db import connection, transaction
from django.db.models import Func, Q, TextField, Value
from django.db.models.fields.json import KeyTextTransform
from django.db.models.functions import Lower
from mitol.common.utils.datetime import now_in_utc

from content_sync.api import update_website_backend, upsert_content_sync_state
from websites.models import Website, WebsiteContent
from websites.site_config_api import SiteConfig

log = logging.getLogger(__name__)

SEARCH_LIMIT = 20
MAX_QUERY_TOKENS = 6
MAX_ROWS_SCANNED = 5000
MAX_SITES_LISTED = 5
MIN_TOKEN_LENGTH = 2
# First key of the advisory locks taken here; the second is a hash of what is
# being locked.
SHARED_LOCK_NAMESPACE = 14049


def get_shared_config(website: Website, content_type: str) -> dict | None:
    """
    Return the ``shared`` block of a content type's collection, if it has one.

    ``local_fields`` is added to it: the metadata fields that belong to each
    site and are never copied or synced. That is the collection's
    ``order_field``, if it has one, since a position in a site's list belongs
    to that site.
    """
    if website.starter is None:
        return None
    config_item = SiteConfig(website.starter.config).find_item_by_name(content_type)
    if config_item is None:
        return None
    shared = config_item.item.get("shared")
    if not shared:
        return shared
    order_field = config_item.item.get("order_field")
    return {**shared, "local_fields": [order_field] if order_field else []}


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


def squash(text: str) -> str:
    """Lowercase text with everything but letters and digits removed"""
    return re.sub(r"[\W_]+", "", (text or "").lower())


def typed_terms(query: str, ignore_words: list[str]) -> list[tuple[str, list[str]]]:
    """
    Split typed text into terms, each as (squashed form, its words).

    A term is a run of text between spaces or commas. "O'Brien" gives
    ("obrien", ["brien"]) and "Jean-Luc" gives ("jeanluc", ["jean", "luc"]),
    so a name matches whether or not it was stored with its punctuation.
    Terms listed in ``ignore_words``, one-letter terms and repeats are dropped.
    """
    ignored = {squash(word) for word in ignore_words}
    terms = {}
    for chunk in re.split(r"[\s,;]+", query or ""):
        squashed = squash(chunk)
        if len(squashed) < MIN_TOKEN_LENGTH or squashed in ignored:
            continue
        terms.setdefault(squashed, tokenize(chunk))
    return list(terms.items())[:MAX_QUERY_TOKENS]


def _match_words(row: dict, match_fields: list[str]) -> set[str]:
    """
    Words of the fields a search runs against.

    Each run of text is included both split at its punctuation and squashed,
    so "O'Brien" gives "brien" and "obrien".
    """
    metadata = row["metadata"] or {}
    values = (
        [str(metadata.get(field) or "") for field in match_fields]
        if match_fields
        else [row["title"] or ""]
    )
    words = set()
    for value in values:
        words.update(tokenize(value))
        words.update(squash(chunk) for chunk in value.split())
    words.discard("")
    return words


def _term_matches(term: tuple[str, list[str]], words: set[str]) -> bool:
    """Whether a typed term starts a word, squashed or as all of its parts"""
    squashed, parts = term
    if any(word.startswith(squashed) for word in words):
        return True
    return bool(parts) and all(
        any(word.startswith(part) for word in words) for part in parts
    )


def _score(terms: list[tuple[str, list[str]]], words: set[str]) -> int:
    """How many typed terms the content matches"""
    return sum(1 for term in terms if _term_matches(term, words))


def _squashed_column(field: str | None):
    """Return a database expression for a match field without its punctuation"""
    column = KeyTextTransform(field, "metadata") if field else "title"
    return Func(
        Lower(column),
        Value(r"[^[:alnum:][:space:]]"),
        Value(""),
        Value("g"),
        function="regexp_replace",
        output_field=TextField(),
    )


def _term_filter(queryset, terms: list[tuple[str, list[str]]], match_fields):
    """
    Narrow a queryset to content that could match any typed term.

    This is looser than ``_term_matches``; it only keeps the rows read small.
    """
    fields = match_fields or [None]
    annotations = {
        f"squashed_{index}": _squashed_column(field)
        for index, field in enumerate(fields)
    }
    term_filter = Q()
    for squashed, parts in terms:
        for index, field in enumerate(fields):
            term_filter |= Q(**{f"squashed_{index}__contains": squashed})
            raw = f"metadata__{field}__icontains" if field else "title__icontains"
            for part in parts:
                term_filter |= Q(**{raw: part})
    return queryset.annotate(**annotations).filter(term_filter)


def _published(queryset):
    """Narrow content to sites that are published now"""
    return queryset.filter(
        website__publish_date__isnull=False, website__unpublish_status__isnull=True
    )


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
    terms = typed_terms(query, shared.get("ignore_words") or [])
    if not terms:
        return []
    match_fields = shared.get("match_fields") or []

    queryset = _term_filter(
        _copies_queryset(shared, content_type).exclude(website=website),
        terms,
        match_fields,
    ).order_by("-updated_on")
    if shared.get("published_only"):
        queryset = _published(queryset)

    already_here = set(
        WebsiteContent.objects.filter(website=website, type=content_type).values_list(
            "text_id", flat=True
        )
    )

    groups = {}
    sites = defaultdict(list)
    rows = queryset.values(
        "text_id",
        "title",
        "metadata",
        "website__name",
        "website__title",
        "website__short_id",
    )[:MAX_ROWS_SCANNED]
    for row in rows.iterator():
        text_id = row["text_id"]
        if text_id in already_here:
            continue
        sites[text_id].append(
            {
                "name": row["website__name"],
                "title": row["website__title"],
                "short_id": row["website__short_id"],
            }
        )
        if text_id in groups:
            continue  # the first seen is the most recently updated copy
        score = _score(terms, _match_words(row, match_fields))
        if score:
            groups[text_id] = (score, row)

    if not groups:
        return []
    best = max(score for score, _ in groups.values())
    results = [
        {
            "text_id": row["text_id"],
            "title": row["title"],
            "metadata": row["metadata"] or {},
            "site_count": len(sites[row["text_id"]]),
            "sites": sites[row["text_id"]][:MAX_SITES_LISTED],
        }
        for score, row in groups.values()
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
    queryset = (
        _copies_queryset(shared, content_type)
        .filter(text_id=text_id)
        .exclude(website=website)
    )
    if shared.get("published_only"):
        queryset = _published(queryset)
    return queryset.order_by("-updated_on").first()


def lock_shared_key(content_type: str, text_id: str):
    """
    Make this transaction the only one working on a shared thing.

    Row locks only cover the copies that exist when they are taken, so a copy
    added at the same moment would be missed. Everything that adds, copies or
    edits shared content takes this first, and so sees every copy that there
    is. Released when the transaction ends.
    """
    key = zlib.crc32(f"{content_type}:{text_id}".encode()) - 2**31
    with connection.cursor() as cursor:
        cursor.execute(
            "SELECT pg_advisory_xact_lock(%s, %s)", [SHARED_LOCK_NAMESPACE, key]
        )


def shared_text_id_in_use(website: Website, content_type: str, text_id: str) -> bool:
    """
    Whether another site already holds shared content with this text_id.

    Call inside the transaction that creates the content, so that two sites
    cannot both pass this at the same moment.
    """
    shared = get_shared_config(website, content_type)
    if not shared or not text_id:
        return False
    lock_shared_key(content_type, text_id)
    return (
        _copies_queryset(shared, content_type)
        .filter(text_id=text_id)
        .exclude(website=website)
        .exists()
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


def merged_metadata(copy: WebsiteContent, values: dict, shared: dict) -> dict:
    """
    Return shared metadata joined with the fields that belong to a copy's site.

    ``values`` is what ``shared_values`` returned for another copy.
    """
    local_fields = set(shared.get("local_fields") or [])
    return {
        **values["metadata"],
        **{
            key: value
            for key, value in (copy.metadata or {}).items()
            if key in local_fields
        },
    }


def apply_shared_values(copy: WebsiteContent, values: dict, shared: dict):
    """
    Set a copy's shared values, keeping the fields that belong to its site.

    ``values`` is what ``shared_values`` returned for another copy. The copy
    is not saved.
    """
    copy.title = values["title"]
    copy.markdown = values["markdown"]
    copy.metadata = merged_metadata(copy, values, shared)


def lock_shared_text_id(shared: dict, content_type: str, text_id: str, *, also=None):
    """
    Lock every copy of a shared thing, in primary key order.

    ``also`` is a copy to lock with them whatever its site's starter. Returns
    the ids of the sites that hold a locked copy.
    """
    lock_shared_key(content_type, text_id)
    copies = Q(
        type=content_type,
        text_id=text_id,
        website__starter__slug__in=shared.get("starters") or [],
    )
    if also is not None:
        copies |= Q(pk=also.pk)
    rows = list(
        WebsiteContent.objects.filter(copies)
        .order_by("pk")
        .select_for_update(of=("self",))
        .values_list("pk", "website_id")
    )
    return {website_id for _, website_id in rows}


def lock_shared_copies(instance: WebsiteContent) -> bool:
    """
    Lock what an edit of shared content writes, in a fixed order.

    Call first thing inside the transaction that edits ``instance``. An edit
    writes every copy, and the row of every site that holds one (to flag it
    as changed). Taking all of those locks up front, copies first and then
    sites, each in primary key order, means two edits that overlap wait for
    each other here and cannot deadlock. Returns False for content that is
    not shared.
    """
    shared = get_shared_config(instance.website, instance.type)
    if not shared:
        return False
    website_ids = lock_shared_text_id(
        shared, instance.type, instance.text_id, also=instance
    )
    list(
        Website.objects.filter(pk__in=website_ids)
        .order_by("pk")
        .select_for_update(no_key=True)
        .values_list("pk", flat=True)
    )
    return True


def propagate_shared_content(instance: WebsiteContent, user=None) -> list[Website]:
    """
    Write an edited copy's shared values to every other copy.

    Call inside the transaction that saved ``instance``, after
    ``lock_shared_copies``. The other copies are
    written with a bulk update, so their save path (and this function) is not
    re-entered; their sync state and their sites' unpublished flags are
    brought up to date by hand. Returns the sites whose content changed, so
    the caller can queue a backend sync for each once the transaction commits.
    """
    shared = get_shared_config(instance.website, instance.type)
    if not shared:
        return []
    values = shared_values(instance, shared)

    siblings = list(
        _copies_queryset(shared, instance.type)
        .filter(text_id=instance.text_id)
        .exclude(pk=instance.pk)
        .select_related("website")
        .order_by("pk")
        .select_for_update(of=("self",))
    )
    changed = []
    now = now_in_utc()
    for sibling in siblings:
        new_metadata = merged_metadata(sibling, values, shared)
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
    """
    Queue a content sync for each site once the current transaction commits.

    A site whose sync cannot be queued is logged and does not stop the rest.
    Its content is already marked as changed, so its next sync picks it up.
    """

    def _queue(website):
        try:
            update_website_backend(website)
        except Exception:  # pylint: disable=broad-except
            log.exception("Could not queue a content sync for %s", website.name)

    for website in websites:
        transaction.on_commit(lambda site=website: _queue(site))
