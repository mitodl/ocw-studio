"""
Copy content that sites reference on another site into the sites themselves.

For each selected site, read a relation field in its site metadata (a list of
text_ids pointing at content on a source site) and create a copy of each
referenced item inside the site, keeping the text_id. Optionally record each
item's position in the list in a field on the copy, so the order survives
once the list itself is gone.

Each item the site now has its own copy of is then taken out of the list. The
list would otherwise still count as a reference to that item, and to its
copies on every other site. An item that could not be copied stays in it.

Safe to re-run: an item the site already has is left alone, apart from
filling in a missing order value and restoring a copy that was removed. A new
copy is owned by the site's owner.
"""  # noqa: INP001

from django.db import transaction

from main.management.commands.filter import WebsiteFilterCommand
from websites.api import sync_website_content_references
from websites.constants import CONTENT_TYPE_METADATA
from websites.models import Website, WebsiteContent
from websites.shared_content import (
    apply_shared_values,
    get_shared_config,
    lock_shared_key,
    shared_values,
)
from websites.site_config_api import SiteConfig
from websites.views import _get_derived_website_content_data


def _newest_copy(website, shared, content_type, text_id):
    """
    Return the most recently updated copy on another site, if any.

    Unpublished sites are included on purpose, unlike the search in the CMS:
    an edit is written to every copy whatever its site's state, so the newest
    copy anywhere has the current values.
    """
    if not shared:
        return None
    return (
        WebsiteContent.objects.filter(
            type=content_type,
            text_id=text_id,
            website__starter__slug__in=shared.get("starters") or [],
        )
        .exclude(website=website)
        .order_by("-updated_on")
        .first()
    )


def _lock_site(website_id):
    """
    Read a site again, locked.

    Saving content writes its site's whole row. The sites are loaded when the
    run begins, so one of those would put back a title or a publish status
    that has changed since.
    """
    return Website.objects.select_for_update(no_key=True).get(pk=website_id)


def _listed_ids(sitemetadata, field) -> list[str]:
    """Return the text_ids in a relation field of a site's metadata"""
    value = ((sitemetadata.metadata if sitemetadata else None) or {}).get(field)
    text_ids = value.get("content") if isinstance(value, dict) else None
    if isinstance(text_ids, str):
        text_ids = [text_ids]
    return list(text_ids or [])


def _clear_copied(website, field, copied) -> int:
    """
    Take the items a site has its own copy of out of its list.

    Returns how many were taken out.
    """
    with transaction.atomic():
        sitemetadata = (
            WebsiteContent.objects.select_for_update()
            .filter(website=website, type=CONTENT_TYPE_METADATA)
            .first()
        )
        listed = _listed_ids(sitemetadata, field)
        remaining = [text_id for text_id in listed if text_id not in copied]
        if len(remaining) == len(listed):
            return 0
        sitemetadata.website = _lock_site(website.pk)
        sitemetadata.metadata = {
            **sitemetadata.metadata,
            field: {**sitemetadata.metadata[field], "content": remaining},
        }
        sitemetadata.save()
        sync_website_content_references(sitemetadata)
    return len(listed) - len(remaining)


def _update_existing(current, newest, shared, order, dry_run) -> str:
    """Fill in a missing order on a site's own copy, and restore a removed one"""
    metadata = current.metadata or {}
    fill_order = any(not metadata.get(field) for field in order)
    # Still referenced, so a copy removed earlier comes back.
    restore = current.deleted is not None
    if not (fill_order or restore):
        return "unchanged"
    if dry_run:
        return "updated"
    current.website = _lock_site(current.website_id)
    if restore:
        current.undelete()
    if restore and newest is not None:
        # Other sites may have edited it while it was removed here.
        apply_shared_values(current, shared_values(newest, shared), shared)
        current.updated_by = newest.updated_by
    if fill_order:
        current.metadata = {**(current.metadata or {}), **order}
    current.save()
    return "updated"


class Command(WebsiteFilterCommand):
    """Copy content that sites reference on another site into the sites"""

    help = __doc__

    def add_arguments(self, parser):
        super().add_arguments(parser, is_filter_required=False)
        parser.add_argument("--field", required=True, help="Relation field name")
        parser.add_argument("--type", required=True, help="Content type to copy")
        parser.add_argument("--source", required=True, help="Source website name")
        parser.add_argument(
            "--order-field",
            default=None,
            help="Metadata field on each copy that receives its list position",
        )
        parser.add_argument(
            "--all",
            action="store_true",
            help="Run on every site. Required when no --filter is given.",
        )
        parser.add_argument("--dry-run", action="store_true")
        parser.add_argument(
            "--sync",
            action="store_true",
            help="Queue a backend content sync for each changed site",
        )

    def copy_one(  # noqa: PLR0913
        self, website, site_config, shared, source, *, order, dry_run
    ):
        """
        Copy one item into a site, or bring the site's own copy up to date.

        Returns "created", "updated", "conflict" or "unchanged". Runs in its
        own transaction and, for a shared type, under the same lock as an edit
        or a copy made in the CMS, so it cannot collide with one and reads
        values that are current. The site's copy is read with a row lock, the
        one a sync takes before it removes a copy for good, so a copy cannot
        be deleted while it is being restored here.
        """
        content_type, text_id = source.type, source.text_id
        with transaction.atomic():
            if shared:
                lock_shared_key(content_type, text_id)
            current = (
                WebsiteContent.all_objects.select_for_update()
                .filter(website=website, text_id=text_id)
                .first()
            )
            if current is not None and current.type != content_type:
                # The id is taken by something else on this site.
                return "conflict"
            # A copy another site has is newer than the source once it has
            # been edited there, so it is what a new or restored copy takes
            # its values from.
            newest = _newest_copy(website, shared, content_type, text_id)
            if current is not None:
                return _update_existing(current, newest, shared, order, dry_run)
            if dry_run:
                return "created"
            values = {
                "title": source.title,
                "markdown": source.markdown,
                "metadata": source.metadata or {},
            }
            if shared:
                # The values that belong to one site are not carried into
                # another.
                values = shared_values(newest or source, shared)
            values["metadata"] = {**values["metadata"], **order}
            derived = _get_derived_website_content_data(
                request_data={"type": content_type, "text_id": text_id, **values},
                site_config=site_config,
                website_pk=website.pk,
            )
            WebsiteContent.objects.create(
                website=_lock_site(website.pk),
                type=content_type,
                text_id=text_id,
                owner=website.owner,
                updated_by=(newest or source).updated_by,
                **values,
                **derived,
            )
            return "created"

    def handle(self, *args, **options):  # noqa: C901
        super().handle(*args, **options)
        if not self.filter_list and not options["all"]:
            self.stderr.write("Give --filter <site names>, or --all for every site.")
            return
        field, content_type = options["field"], options["type"]
        order_field, dry_run = options["order_field"], options["dry_run"]

        if not Website.objects.filter(name=options["source"]).exists():
            self.stderr.write(f"No site named {options['source']}.")
            return
        sources = {
            content.text_id: content
            for content in WebsiteContent.objects.filter(
                website__name=options["source"], type=content_type
            )
        }
        websites = self.filter_websites(
            websites=Website.objects.exclude(name=options["source"]).select_related(
                "starter"
            )
        )
        created = updated = missing = conflicts = skipped_sites = cleared = 0
        changed_sites = []
        for website in websites.iterator():
            site_config = (
                SiteConfig(website.starter.config) if website.starter else None
            )
            if (
                site_config is None
                or site_config.find_item_by_name(content_type) is None
            ):
                skipped_sites += 1
                continue
            sitemetadata = WebsiteContent.objects.filter(
                website=website, type=CONTENT_TYPE_METADATA
            ).first()
            # A repeated reference is copied once.
            text_ids = list(dict.fromkeys(_listed_ids(sitemetadata, field)))
            if not text_ids:
                continue
            shared = get_shared_config(website, content_type)
            site_changed = False
            copied = set()
            for position, text_id in enumerate(text_ids, start=1):
                source = sources.get(text_id)
                if source is None:
                    missing += 1
                    continue
                outcome = self.copy_one(
                    website,
                    site_config,
                    shared,
                    source,
                    order={order_field: str(position)} if order_field else {},
                    dry_run=dry_run,
                )
                created += outcome == "created"
                updated += outcome == "updated"
                conflicts += outcome == "conflict"
                site_changed = site_changed or outcome in ("created", "updated")
                if outcome != "conflict":
                    copied.add(text_id)
            if copied and not dry_run:
                removed = _clear_copied(website, field, copied)
                cleared += removed
                site_changed = site_changed or removed > 0
            if site_changed:
                changed_sites.append(website)

        if options["sync"] and not dry_run:
            from content_sync.api import update_website_backend  # noqa: PLC0415

            for website in changed_sites:
                update_website_backend(website)
        self.stdout.write(
            f"{'Would create' if dry_run else 'Created'} {created}, "
            f"{'would update' if dry_run else 'updated'} {updated} "
            f"(order filled in, or a removed copy restored), "
            f"{cleared} references taken out of the '{field}' lists, "
            f"{missing} references not found on the source, "
            f"{conflicts} skipped because the site uses that id for other content, "
            f"{len(changed_sites)} sites changed, "
            f"{skipped_sites} sites skipped (no '{content_type}' collection)."
        )
