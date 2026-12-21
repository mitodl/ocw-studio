"""
Content that authors put in an order of their own.

A collection in a site config can name an ``order_field``. Each item of that
type then keeps its position in the list in that metadata field, as a string
("1", "2", ...), and the listing comes back in that order. The position is
set by reordering the list, never by editing an item.

Nothing here is specific to any one content type; the config decides.
"""

from django.db import transaction
from django.db.models import Case, IntegerField, Value, When
from django.db.models.fields.json import KeyTextTransform
from django.db.models.functions import Cast, Lower
from rest_framework.exceptions import ValidationError

from content_sync.api import update_website_backend, upsert_content_sync_state
from websites.models import Website, WebsiteContent
from websites.site_config_api import SiteConfig

# Anything that is not a position (a few digits) sorts after everything
# that is, as it does when the site is built.
UNORDERED = 1000000
POSITION_REGEX = r"^[0-9]{1,6}$"


def get_order_field(website: Website, content_type: str) -> str | None:
    """Return the metadata field that holds positions for a content type"""
    if not website.starter or not content_type:
        return None
    config_item = SiteConfig(website.starter.config).find_item_by_name(content_type)
    if config_item is None:
        return None
    return config_item.item.get("order_field") or None


def in_author_order(queryset, order_field: str):
    """Sort content by its position, then by title"""
    text = KeyTextTransform(order_field, "metadata")
    return queryset.annotate(
        _position=Case(
            When(
                **{f"metadata__{order_field}__regex": POSITION_REGEX},
                then=Cast(text, IntegerField()),
            ),
            default=Value(UNORDERED),
            output_field=IntegerField(),
        )
    ).order_by("_position", Lower("title"), "id")


def last_position(website: Website, content_type: str, order_field: str) -> dict:
    """Return the metadata that puts new content at the end of the list"""
    count = WebsiteContent.objects.filter(website=website, type=content_type).count()
    return {order_field: str(count + 1)}


def strip_position(metadata: dict | None, order_field: str | None) -> dict | None:
    """Drop a position from metadata that came from an edit form"""
    if not order_field or not metadata or order_field not in metadata:
        return metadata
    return {key: value for key, value in metadata.items() if key != order_field}


def reorder_content(website: Website, content_type: str, text_ids: list[str]):
    """
    Put a site's content of one type in the given order.

    ``text_ids`` has to name every item of that type on the site exactly
    once, so that a list which changed since it was loaded is refused and
    not half reordered. Only this site is written: a position belongs to the
    site, and is never sent to copies of the content on other sites.
    """
    order_field = get_order_field(website, content_type)
    if not order_field:
        raise ValidationError({"type": "This content cannot be reordered."})
    with transaction.atomic():
        rows = {
            content.text_id: content
            for content in WebsiteContent.objects.select_for_update()
            .filter(website=website, type=content_type)
            .order_by("pk")
        }
        if len(text_ids) != len(rows) or set(text_ids) != set(rows):
            raise ValidationError(
                {"text_ids": "The list has changed. Reload the page and try again."}
            )
        changed = []
        for position, text_id in enumerate(text_ids, start=1):
            content = rows[text_id]
            metadata = content.metadata or {}
            if metadata.get(order_field) != str(position):
                content.metadata = {**metadata, order_field: str(position)}
                changed.append(content)
        if not changed:
            return
        # Not counted as an edit: who last changed the content, and when,
        # stay as they were. (Naming updated_on writes back the value each
        # row already has; left out, it would be set to now.)
        WebsiteContent.objects.bulk_update(changed, ["metadata", "updated_on"])
        for content in changed:
            upsert_content_sync_state(content)
        Website.objects.filter(pk=website.pk).update(
            has_unpublished_live=True, has_unpublished_draft=True
        )
        transaction.on_commit(lambda: update_website_backend(website))
