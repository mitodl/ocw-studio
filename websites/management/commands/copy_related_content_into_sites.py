"""
Copy content that sites reference on another site into the sites themselves.

For each selected site, read a relation field in its site metadata (a list of
text_ids pointing at content on a source site) and create a copy of each
referenced item inside the site, keeping the text_id. Optionally record each
item's position in the list in a field on the copy, so the order survives
once the list itself is gone.

Safe to re-run: an item the site already has is left alone, apart from
filling in a missing order value and restoring a copy that was removed. A new
copy is owned by the site's owner. The site metadata is not changed.
"""  # noqa: INP001

from django.db import transaction

from main.management.commands.filter import WebsiteFilterCommand
from websites.constants import CONTENT_TYPE_METADATA
from websites.models import Website, WebsiteContent
from websites.site_config_api import SiteConfig
from websites.views import _get_derived_website_content_data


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

    def handle(self, *args, **options):  # noqa: C901, PLR0912, PLR0915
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
        created = updated = missing = conflicts = skipped_sites = 0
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
            value = ((sitemetadata.metadata if sitemetadata else None) or {}).get(field)
            text_ids = value.get("content") if isinstance(value, dict) else None
            if isinstance(text_ids, str):
                text_ids = [text_ids]
            if not text_ids:
                continue
            text_ids = list(dict.fromkeys(text_ids))  # a repeated reference
            # One transaction per site, with its rows locked, so a sync that
            # is finishing the removal of a copy cannot delete it while it is
            # being restored here.
            with transaction.atomic():
                site_rows = WebsiteContent.all_objects.select_for_update().filter(
                    website=website, text_id__in=text_ids
                )
                existing = {content.text_id: content for content in site_rows}
                site_changed = False
                for position, text_id in enumerate(text_ids, start=1):
                    source = sources.get(text_id)
                    if source is None:
                        missing += 1
                        continue
                    order = {order_field: str(position)} if order_field else {}
                    current = existing.get(text_id)
                    if current is not None and current.type != content_type:
                        # The id is taken by something else on this site.
                        conflicts += 1
                        continue
                    if current is not None:
                        metadata = current.metadata or {}
                        fill_order = bool(order_field and not metadata.get(order_field))
                        # Still referenced, so a copy removed earlier comes back.
                        restore = current.deleted is not None
                        if fill_order or restore:
                            updated += 1
                            site_changed = True
                            if not dry_run:
                                if restore:
                                    current.undelete()
                                if fill_order:
                                    current.metadata = {**metadata, **order}
                                current.save()
                        continue
                    created += 1
                    site_changed = True
                    if dry_run:
                        continue
                    metadata = {**(source.metadata or {}), **order}
                    derived = _get_derived_website_content_data(
                        request_data={
                            "type": content_type,
                            "text_id": text_id,
                            "title": source.title,
                            "metadata": metadata,
                        },
                        site_config=site_config,
                        website_pk=website.pk,
                    )
                    WebsiteContent.objects.create(
                        website=website,
                        type=content_type,
                        text_id=text_id,
                        title=source.title,
                        markdown=source.markdown,
                        metadata=metadata,
                        owner=website.owner,
                        updated_by=source.updated_by,
                        **derived,
                    )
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
            f"{missing} references not found on the source, "
            f"{conflicts} skipped because the site uses that id for other content, "
            f"{len(changed_sites)} sites changed, "
            f"{skipped_sites} sites skipped (no '{content_type}' collection)."
        )
