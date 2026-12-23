"""Serializers for websites"""

import base64
import binascii
import html
import logging
import re
from collections import defaultdict
from contextlib import nullcontext
from pathlib import Path
from urllib.parse import urljoin, urlparse

from django.conf import settings
from django.contrib.auth.models import Group
from django.core.validators import URLValidator
from django.db import transaction
from django.db.models import Q
from django.utils.text import slugify
from guardian.shortcuts import get_groups_with_perms, get_users_with_perms
from rest_framework import serializers
from rest_framework.exceptions import ValidationError

from content_sync.api import create_website_backend, update_website_backend
from content_sync.constants import VERSION_DRAFT, VERSION_LIVE
from content_sync.models import ContentSyncState
from gdrive_sync.api import gdrive_root_url, is_gdrive_enabled
from gdrive_sync.constants import DRIVE_FILE_VIEW_URL
from gdrive_sync.tasks import create_gdrive_folders
from main.posthog import is_feature_enabled
from main.serializers import RequestUserSerializerMixin
from users.models import User
from videos.utils import resolve_language_locale
from websites import constants
from websites.api import (
    detect_mime_type,
    get_content_warnings,
    sync_website_title,
    update_youtube_thumbnail,
)
from websites.constants import (
    CONTENT_TYPE_EXTERNAL_RESOURCE,
    CONTENT_TYPE_METADATA,
    CONTENT_TYPE_PAGE,
    CONTENT_TYPE_RESOURCE,
    PUBLISH_STATUS_NOT_STARTED,
    RESOURCE_TYPE_VIDEO,
)
from websites.content_order import get_order_field, last_position, strip_position
from websites.models import Website, WebsiteContent, WebsiteStarter
from websites.permissions import is_global_admin, is_site_admin
from websites.shared_content import (
    get_shared_config,
    lock_shared_copies,
    propagate_shared_content,
    queue_backend_sync,
    shared_text_id_in_use,
)
from websites.site_config_api import SiteConfig
from websites.utils import permissions_group_name_for_role

log = logging.getLogger(__name__)


ROLE_ERROR_MESSAGES = {"invalid_choice": "Invalid role", "required": "Role is required"}

_URL_CONTROL_CHAR_RE = re.compile(r"[\x00-\x1f\x7f]")
_INVALID_PERCENT_ENCODING_RE = re.compile(r"%(?![0-9A-Fa-f]{2})")
_validate_url_format = URLValidator()


def validate_external_resource_metadata(metadata):
    """
    Validate and normalize an external-resource's `external_url`, raising a
    ValidationError for characters known to make Hugo's Go url.Parse reject
    the URL at build time (see link_parser.py's _DESTINATION_FORBIDDEN_CHARS
    for the same underlying set of characters).
    """
    if not isinstance(metadata, dict) or "external_url" not in metadata:
        return metadata
    value = metadata["external_url"]
    if not isinstance(value, str):
        msg = "External URL must be a string."
        raise serializers.ValidationError(msg)
    url = value.strip()
    if not url:
        msg = "External URL is required."
        raise serializers.ValidationError(msg)
    if _URL_CONTROL_CHAR_RE.search(url):
        msg = (
            "External URL contains an invalid control character "
            "(e.g. a stray newline or tab)."
        )
        raise serializers.ValidationError(msg)
    if "\\" in url:
        msg = "External URL contains a backslash, which is not a valid URL character."
        raise serializers.ValidationError(msg)
    if _INVALID_PERCENT_ENCODING_RE.search(url):
        msg = "External URL contains a malformed percent-encoded character."
        raise serializers.ValidationError(msg)
    _validate_url_format(url)
    metadata["external_url"] = url
    return metadata


class WebsiteStarterSerializer(serializers.ModelSerializer):
    """Serializer for website starters"""

    class Meta:
        model = WebsiteStarter
        fields = ["id", "name", "path", "source", "commit", "slug", "status"]


class WebsiteStarterDetailSerializer(serializers.ModelSerializer):
    """Serializer for website starters with serialized config"""

    class Meta:
        model = WebsiteStarter
        fields = [*WebsiteStarterSerializer.Meta.fields, "config"]


class WebsiteGoogleDriveMixin(serializers.Serializer):
    """Serializer for website google drive details"""

    gdrive_url = serializers.SerializerMethodField()

    def get_gdrive_url(self, instance):
        """Get the Google Drive folder URL for the site"""
        if is_gdrive_enabled() and instance.gdrive_folder:
            return urljoin(gdrive_root_url(), instance.gdrive_folder)
        return None


class WebsiteValidationMixin(serializers.Serializer):
    """Serializer for website publishing content validation"""

    content_warnings = serializers.SerializerMethodField(read_only=True)

    def get_content_warnings(self, instance):
        """Return any missing content data warnings"""
        return get_content_warnings(instance)


class WebsiteSerializer(serializers.ModelSerializer):
    """Serializer for websites"""

    starter = WebsiteStarterSerializer(read_only=True)
    unpublished = serializers.ReadOnlyField()

    class Meta:
        model = Website
        fields = [
            "uuid",
            "created_on",
            "updated_on",
            "name",
            "short_id",
            "title",
            "source",
            "site_type",
            "draft_publish_date",
            "publish_date",
            "first_published_to_production",
            "metadata",
            "starter",
            "owner",
            "url_path",
            "unpublished",
            "unpublish_status",
            "unpublish_status_updated_on",
            "live_publish_status",
            "live_publish_status_updated_on",
            "draft_publish_status",
            "draft_publish_status_updated_on",
        ]
        extra_kwargs = {"owner": {"write_only": True}}


class WebsiteBasicSerializer(serializers.ModelSerializer):
    """Serializer for websites with only basic fields"""

    class Meta:
        model = Website
        fields = ["uuid", "name", "title"]


class WebsiteUrlSerializer(serializers.ModelSerializer):
    """Serializer for assigning website urls"""

    def validate_url_path(self, value):
        """
        Check that the website url will be unique and template sections have been replaced.
        """  # noqa: E501
        if not value and self.instance.url_path is None:
            msg = "The URL path cannot be blank"
            raise serializers.ValidationError(msg)
        url = self.instance.assemble_full_url_path(value)
        if self.instance.publish_date and url != self.instance.url_path:
            msg = "The URL cannot be changed after publishing."
            raise serializers.ValidationError(msg)
        if re.findall(r"[\[\]]+", url):
            msg = "You must replace the url sections in brackets"
            raise serializers.ValidationError(msg)
        if (
            url
            and Website.objects.filter(url_path=url)
            .exclude(pk=self.instance.pk)
            .exists()
        ):
            msg = "The given website URL is already in use."
            raise serializers.ValidationError(msg)
        return value

    def update(self, instance, validated_data):
        """Update the website url_path"""
        url_path = validated_data.get("url_path")
        with transaction.atomic():
            url_path = instance.assemble_full_url_path(url_path)
            if url_path != instance.url_path and self.instance.publish_date is None:
                instance.url_path = url_path
                # Force a backend resync of all associated content with file paths
                ContentSyncState.objects.filter(
                    content__in=instance.websitecontent_set.filter(file__isnull=False)
                ).update(synced_checksum=None)
            instance.save()

    class Meta:
        model = Website
        fields = [
            "url_path",
        ]


class WebsiteMassBuildSerializer(serializers.ModelSerializer):
    """Serializer for mass building websites"""

    starter_slug = serializers.SerializerMethodField(read_only=True)
    base_url = serializers.SerializerMethodField(read_only=True)
    site_url = serializers.SerializerMethodField(read_only=True)
    s3_path = serializers.SerializerMethodField(read_only=True)

    def get_starter_slug(self, instance):
        """Get the website starter slug"""
        return instance.starter.slug

    def get_site_url(self, instance):
        """Get the website relative url"""
        return instance.url_path

    def get_s3_path(self, instance):
        """Get the website s3 path"""
        return instance.s3_path

    def get_base_url(self, instance):
        """Get the base url (should be same as site_url except for the root site)"""
        if instance.name == settings.ROOT_WEBSITE_NAME:
            return ""
        return self.get_site_url(instance)

    class Meta:
        model = Website
        fields = ["name", "short_id", "starter_slug", "site_url", "base_url", "s3_path"]
        read_only_fields = fields


class WebsiteUnpublishSerializer(serializers.ModelSerializer):
    """Serializer for removing unpublished websites"""

    site_url = serializers.SerializerMethodField(read_only=True)
    site_uid = serializers.SerializerMethodField(read_only=True)

    def get_site_url(self, instance):
        """Get the website relative url"""
        return instance.url_path

    def get_site_uid(self, instance):
        """Get the website uid"""
        meta_content = WebsiteContent.objects.filter(  # noqa: ORM001
            type=CONTENT_TYPE_METADATA, website=instance
        ).first()
        legacy_uid = (
            meta_content.metadata.get("legacy_uid", "")
            if meta_content is not None
            else ""
        ).replace("-", "")
        return legacy_uid or instance.uuid.hex

    class Meta:
        model = Website
        fields = [
            "name",
            "site_url",
            "site_uid",
        ]
        read_only_fields = fields


class WebsiteUrlSuggestionMixin(serializers.Serializer):
    """Add the url_suggestion custom field"""

    url_suggestion = serializers.SerializerMethodField(read_only=True)

    def get_url_suggestion(self, instance):
        """Get the current or potential url path for the site"""
        return instance.get_url_path(with_prefix=False)


class WebsiteDetailSerializer(
    serializers.ModelSerializer,
    WebsiteGoogleDriveMixin,
    WebsiteValidationMixin,
    RequestUserSerializerMixin,
    WebsiteUrlSuggestionMixin,
):
    """Serializer for websites with serialized config"""

    starter = WebsiteStarterDetailSerializer(read_only=True)
    is_admin = serializers.SerializerMethodField(read_only=True)
    live_url = serializers.SerializerMethodField(read_only=True)
    draft_url = serializers.SerializerMethodField(read_only=True)
    unpublished = serializers.ReadOnlyField()

    def get_is_admin(self, obj):
        """Determine if the request user is an admin"""
        user = self.user_from_request()
        if user:
            return is_site_admin(user, obj)
        return False

    def get_live_url(self, instance):
        """Get the live url for the site"""
        return instance.get_full_url(version=VERSION_LIVE)

    def get_draft_url(self, instance):
        """Get the draft url for the site"""
        return instance.get_full_url(version=VERSION_DRAFT)

    def update(self, instance, validated_data):
        """Remove owner attribute if present, it should not be changed"""
        validated_data.pop("owner", None)
        with transaction.atomic():
            website = super().update(instance, validated_data)
        update_website_backend(website)
        return website

    class Meta:
        model = Website
        fields = [
            *WebsiteSerializer.Meta.fields,
            "is_admin",
            "draft_url",
            "live_url",
            "url_path",
            "url_suggestion",
            "has_unpublished_live",
            "has_unpublished_draft",
            "live_publish_status",
            "live_publish_status_updated_on",
            "draft_publish_status",
            "draft_publish_status_updated_on",
            "gdrive_url",
            "sync_status",
            "sync_errors",
            "synced_on",
            "content_warnings",
        ]
        read_only_fields = [
            "uuid",
            "created_on",
            "updated_on",
            "starter",
            "owner",
            "has_unpublished_live",
            "has_unpublished_draft",
            "publish_date",
            "draft_publish_date",
            "live_publish_status",
            "live_publish_status_updated_on",
            "draft_publish_status",
            "draft_publish_status_updated_on",
            "gdrive_url",
            "sync_status",
            "sync_errors",
            "synced_on",
            "content_warnings",
            "url_path",
        ]


class WebsiteStatusSerializer(
    serializers.ModelSerializer,
    WebsiteGoogleDriveMixin,
    WebsiteValidationMixin,
    WebsiteUrlSuggestionMixin,
):
    """Serializer for website status fields"""

    class Meta:
        model = Website
        fields = [
            "uuid",
            "name",
            "title",
            "publish_date",
            "draft_publish_date",
            "has_unpublished_live",
            "has_unpublished_draft",
            "live_publish_status",
            "live_publish_status_updated_on",
            "draft_publish_status",
            "draft_publish_status_updated_on",
            "gdrive_url",
            "sync_status",
            "sync_errors",
            "synced_on",
            "content_warnings",
            "url_suggestion",
        ]
        read_only_fields = fields


class WebsiteWriteSerializer(serializers.ModelSerializer, RequestUserSerializerMixin):
    """
    Deserializer for websites
    NOTE: This is needed because DRF does not directly support saving a related field using just an id. We want to
    deserialize and save Website objects and save the related WebsiteStarter as an id, but there is no clean way to
    do that with DRF, hence this added serializer class.
    """  # noqa: E501

    starter = serializers.PrimaryKeyRelatedField(
        queryset=WebsiteStarter.objects.all(), write_only=True
    )
    unpublished = serializers.ReadOnlyField()

    def create(self, validated_data):
        """Ensure that the website is created by the requesting user"""
        validated_data["owner"] = self.user_from_request()
        with transaction.atomic():
            website = super().create(validated_data)
        create_website_backend(website)
        create_gdrive_folders.delay(website.short_id)
        return website

    class Meta:
        model = Website
        fields = WebsiteSerializer.Meta.fields
        read_only_fields = [
            "has_unpublished_live",
            "has_unpublished_draft",
            "publish_date",
            "draft_publish_date",
            "live_publish_status",
            "live_publish_status_updated_on",
            "draft_publish_status",
            "draft_publish_status_updated_on",
        ]


class WebsiteCollaboratorSerializer(serializers.Serializer):
    """A non-model serializer for updating the permissions (by group) that a user has for a Website."""  # noqa: E501

    role = serializers.ChoiceField(
        choices=constants.GROUP_ROLES, error_messages=ROLE_ERROR_MESSAGES
    )
    email = serializers.EmailField(allow_null=True, required=False)
    group = serializers.CharField(read_only=True)
    name = serializers.CharField(read_only=True)
    user_id = serializers.IntegerField(read_only=True, source="id")

    @property
    def website(self):
        """Get the website"""
        return self.context["website"]

    def validate_email(self, email):
        """The user should exist and not be a global admin"""  # noqa: D401
        user = User.objects.filter(email=email).first()
        if not user:
            msg = "User does not exist"
            raise ValidationError(msg)
        if is_global_admin(user):
            msg = "User is a global admin"
            raise ValidationError(msg)
        return email

    def validate(self, attrs):
        """Make sure all required attributes are present for post/patch"""
        if not attrs.get("role"):
            raise ValidationError({"role": "Role is required"})
        if not self.instance and not attrs.get("email"):
            raise ValidationError({"email": "Email is required"})
        return attrs

    def create(self, validated_data):
        """Creating a contributor adds the user to the group corresponding to the specified role"""  # noqa: D401, E501
        website = self.website
        role = validated_data.get("role")
        user = User.objects.get(email=validated_data.get("email"))
        group_name = permissions_group_name_for_role(role, website)
        if user in get_users_with_perms(website) or user == website.owner:
            raise ValidationError(
                {"email": ["User is already a collaborator for this site"]}
            )

        user.groups.add(Group.objects.get(name=group_name))

        # user.role normally gets set by the query in the view, but we need to manually set/update it here  # noqa: E501
        user.role = role
        return user

    def update(self, instance, validated_data):
        """Change a collaborator's permission group for the website"""
        website = self.website
        user = instance
        role = validated_data.get("role")
        group_name = permissions_group_name_for_role(role, website)

        # User should only belong to one group per website
        for group in get_groups_with_perms(website):
            if group_name and group.name == group_name:
                user.groups.add(group)
            else:
                user.groups.remove(group)

        # user.role normally gets set by the query in the view, but we need to manually set/update it here  # noqa: E501
        user.role = role
        return user

    class Meta:
        fields = ["user_id", "email", "name", "group", "role"]


class WebsiteContentDeletableMixin(serializers.Serializer):
    """Mixin for checking if content is deletable by resource type"""

    is_deletable_by_resourcetype = serializers.SerializerMethodField()

    def get_is_deletable_by_resourcetype(self, obj):
        """
        Still uses config var OCW_STUDIO_DELETABLE_CONTENT_TYPES
        to check for deletable content types
        """
        return (obj.type != CONTENT_TYPE_RESOURCE) or (
            (obj.metadata or {}).get("resourcetype") == RESOURCE_TYPE_VIDEO
        )


class WebsiteContentSerializer(
    serializers.ModelSerializer, WebsiteContentDeletableMixin
):
    """Serializes WebsiteContent for the list view"""

    website_name = serializers.CharField(source="website.name")
    is_deletable = serializers.SerializerMethodField()

    def get_is_deletable(self, obj):
        request = self.context.get("request", None)
        user_email = getattr(request.user, "email", None) if request else None
        check_references = is_feature_enabled(
            "OCW_STUDIO_CONTENT_DELETABLE_REFERENCES", user_email
        )
        refs = getattr(obj, "prefetched_referencing_content", None)
        if check_references and refs is not None:
            return len(refs) == 0
        return True

    class Meta:
        model = WebsiteContent
        read_only_fields = [
            "text_id",
            "website_name",
            "title",
            "type",
            "updated_on",
            "is_deletable",
            "is_deletable_by_resourcetype",
        ]
        # See WebsiteContentCreateSerializer below for creating new WebsiteContent objects  # noqa: E501
        fields = read_only_fields


def _declared_field_names(instance) -> set:
    """Return the top-level field names the starter declares for this content type.

    Used to gate derived-value injection so it only happens where the form
    actually has a matching widget.
    """
    starter = instance.website.starter
    if starter is None:
        return set()
    item = SiteConfig(starter.config).find_item_by_name(instance.type)
    if item is None:
        return set()
    return {field.get("name") for field in item.fields}


_FENCE_START_RE = re.compile(r"^( {0,3})(`{3,}|~{3,})")
_INLINE_CODE_SPAN_RE = re.compile(r"(?<!\\)`+[^`\n]*?`+")
_DATA_URI_BASE64_RE = re.compile(
    r"data:[^,\s\"'>]*;base64,([A-Za-z0-9+/=]+)", re.IGNORECASE
)
_URL_CONTROL_CHARS_RE = re.compile(r"[\t\r\n]")
_DANGEROUS_MARKDOWN_PATTERNS = [
    re.compile(r"<\s*script\b", re.IGNORECASE),
    re.compile(r"<[^>]+\bon\w+\s*=", re.IGNORECASE),
    re.compile(r"javascript\s*:", re.IGNORECASE),
]


def _strip_code_regions(markdown: str) -> str:
    """Return markdown with fenced code blocks and inline code spans removed.

    Uses a line-by-line state machine so that consecutive fences (e.g. two
    adjacent ``` lines) close at the first matching line, matching CommonMark
    semantics rather than allowing a regex to extend past the closer.
    """
    lines = markdown.split("\n")
    result = []
    fence_char = None
    fence_min_len = 0
    for line in lines:
        m = _FENCE_START_RE.match(line)
        if fence_char is None:
            if m:
                fence_char = m.group(2)[0]
                fence_min_len = len(m.group(2))
            else:
                result.append(line)
        elif (
            m
            and m.group(2)[0] == fence_char
            and len(m.group(2)) >= fence_min_len
            and not line[m.end() :].strip()
        ):
            fence_char = None
            fence_min_len = 0
    return _INLINE_CODE_SPAN_RE.sub("", "\n".join(result))


def _normalize_for_scan(text: str) -> str:
    """Undo HTML-entity encoding and browser-stripped URL control characters.

    Mirrors two things a browser does before treating text as markup or
    navigating a URL: decoding entity references, and dropping tabs,
    newlines, and carriage returns from a URL scheme/target. Without this, an
    entity-encoded `&lt;script&gt;` or a `java\\tscript:` scheme reads as
    harmless text to a literal pattern match but is live once rendered.
    """
    decoded = html.unescape(text)
    return _URL_CONTROL_CHARS_RE.sub("", decoded)


def _extract_data_uri_payloads(text: str) -> list[str]:
    """Best-effort base64-decode of any data URIs found in text.

    A `data:...;base64,...` URI hides its content from a literal pattern
    match until decoded. Malformed base64 is skipped rather than treated as
    suspicious, since the goal is to inspect real payloads, not to flag
    truncated or unrelated base64-looking text.
    """
    payloads = []
    for match in _DATA_URI_BASE64_RE.finditer(text):
        try:
            decoded_bytes = base64.b64decode(match.group(1))
        except binascii.Error, ValueError:
            continue
        payloads.append(decoded_bytes.decode("utf-8", errors="replace"))
    return payloads


class RejectDangerousMarkdownMixin(serializers.Serializer):
    """Reject markdown containing dangerous HTML patterns on write."""

    def validate_markdown(self, value):
        """Raise ValidationError if markdown contains dangerous HTML."""
        if value is None:
            return value
        checked = _strip_code_regions(value)
        normalized = _normalize_for_scan(checked)
        candidates = [
            normalized,
            *[
                _normalize_for_scan(payload)
                for payload in _extract_data_uri_payloads(normalized)
            ],
        ]
        for candidate in candidates:
            self._raise_if_dangerous(candidate)
        return value

    @staticmethod
    def _raise_if_dangerous(text: str) -> None:
        for pattern in _DANGEROUS_MARKDOWN_PATTERNS:
            if pattern.search(text):
                msg = "Markdown contains disallowed HTML."
                raise serializers.ValidationError(msg)


class WebsiteContentDetailSerializer(
    serializers.ModelSerializer,
    RequestUserSerializerMixin,
    WebsiteContentDeletableMixin,
    RejectDangerousMarkdownMixin,
):
    """Serializes more parts of WebsiteContent, including content or other things which are too big for the list view"""  # noqa: E501

    content_context = serializers.SerializerMethodField()
    url_path = serializers.SerializerMethodField()

    def validate_metadata(self, value):
        """Validate metadata contents that need cross-field/content-type context"""
        content_type = (
            self.instance.type if self.instance else self.initial_data.get("type")
        )
        if content_type == CONTENT_TYPE_EXTERNAL_RESOURCE:
            value = validate_external_resource_metadata(value)
        return value

    def update(self, instance, validated_data):
        """Update WebsiteContent, handling filename and metadata."""
        title = validated_data.get("title", instance.title)
        if (
            instance.type == CONTENT_TYPE_PAGE
            and title
            and instance.filename not in constants.CONTENT_FILENAMES_FORBIDDEN
        ):
            new_filename = slugify(title)
            if instance.filename != new_filename:
                cur_filename = WebsiteContent.objects.filter(
                    website=instance.website,
                    dirpath=instance.dirpath,
                    filename=new_filename,
                    type=instance.type,
                ).exclude(pk=instance.pk)
                if cur_filename.exists():
                    raise ValidationError(
                        {
                            "title": (
                                "A page with this URL already exists. "
                                "Please choose a different title."
                            )
                        }
                    )
                else:
                    instance.filename = new_filename
        if instance.type == CONTENT_TYPE_RESOURCE:
            update_youtube_thumbnail(
                instance.website.uuid, validated_data.get("metadata"), overwrite=True
            )
        if "file" in validated_data:
            if "metadata" not in validated_data:
                validated_data["metadata"] = {}
            validated_data["metadata"]["file_type"] = detect_mime_type(
                validated_data["file"]
            )
        user = self.user_from_request()
        # A shared content type keeps one copy per site. Every copy is locked
        # before any is written, and the edit and its copies on other sites
        # are written in one transaction, so two concurrent edits of the same
        # thing run one after the other and the copies cannot end up
        # disagreeing. Other content is saved without a transaction, so what
        # its save sets off (tasks, calls to other services) sees the edit
        # and cannot undo it.
        is_shared = bool(get_shared_config(instance.website, instance.type))
        with transaction.atomic() if is_shared else nullcontext():
            if is_shared:
                lock_shared_copies(instance)
                # Pick up an edit made on another site while this one waited.
                instance.refresh_from_db(
                    fields=["title", "markdown", "metadata", "updated_on"]
                )
                self._refuse_stale_edit(instance)
            if "metadata" in validated_data:
                # A position in an ordered list is set by reordering the
                # list, so one that an edit form sends is not used.
                validated_data["metadata"] = {
                    **(instance.metadata or {}),
                    **strip_position(
                        validated_data["metadata"],
                        get_order_field(instance.website, instance.type),
                    ),
                }
            instance = super().update(instance, {"updated_by": user, **validated_data})
            queue_backend_sync(propagate_shared_content(instance, user))
        update_website_backend(instance.website)
        # Sync the metadata title and website title if appropriate
        if instance.type == CONTENT_TYPE_METADATA:
            sync_website_title(instance)
        return instance

    def _refuse_stale_edit(self, instance):
        """
        Refuse an edit made from a form that was opened before the last change.

        The form sends every field, so saving an old one would put old values
        back on every site. A request that does not say when it was loaded is
        not checked.
        """
        loaded = (getattr(self, "initial_data", None) or {}).get("updated_on")
        if not loaded:
            return
        loaded_on = serializers.DateTimeField().to_internal_value(loaded)
        if loaded_on != instance.updated_on:
            message = (
                "This was changed after you opened it, here or on another site. "
                "Reload the page and make your change again."
            )
            raise serializers.ValidationError([message])

    def get_url_path(self, instance):
        """Get the parent website url path"""
        return instance.website.url_path

    def get_content_context(  # noqa: C901, PLR0912
        self, instance
    ):  # pylint:disable=too-many-branches
        """
        Create mapping of uuid to a display name for any values in the metadata
        """
        if not self.context or not self.context.get("content_context"):
            return None

        lookup = defaultdict(list)  # website name -> list of text_id
        metadata = instance.metadata or {}
        site_config = SiteConfig(instance.website.starter.config)
        for field in site_config.iter_fields():  # pylint:disable=too-many-nested-blocks
            widget = field.field.get("widget")
            if widget in ("relation", "menu"):
                try:
                    if field.parent_field is None:
                        value = metadata.get(field.field["name"])
                    else:
                        value = metadata.get(field.parent_field["name"], {}).get(
                            field.field["name"]
                        )

                    if widget == "relation":
                        content = value["content"]
                        website_name = value["website"]
                        if isinstance(content, str):
                            content = [content]

                        if (
                            isinstance(content, list)
                            and len(content) > 0
                            and isinstance(content[0], list)
                        ):
                            # this is the data from a 'global' relation widget,
                            # which is a list of [content_uuid, website_name]
                            # tuples
                            for [content_uuid, website_name] in content:
                                lookup[website_name].extend([content_uuid])
                        else:
                            lookup[website_name].extend(content)

                    elif widget == "menu":
                        website_name = instance.website.name
                        lookup[website_name].extend(
                            [
                                item["identifier"]
                                for item in value
                                if not item["identifier"].startswith(
                                    constants.EXTERNAL_IDENTIFIER_PREFIX
                                )
                            ]
                        )

                except AttributeError, KeyError, TypeError:
                    # Either missing or malformed relation field value
                    continue

        contents = []
        for website_id, text_ids in lookup.items():
            contents.extend(
                WebsiteContent.objects.filter(  # noqa: ORM001
                    (Q(website__url_path=website_id) | Q(website__name=website_id)),
                    text_id__in=text_ids,
                )
            )
        return WebsiteContentDetailSerializer(
            contents, many=True, context={"content_context": False}
        ).data

    def to_representation(self, instance):
        """Add the file field name and url to the serializer if a file exists"""
        result = super().to_representation(instance)
        if instance.file:
            file_field = instance.get_config_file_field()
            if file_field:
                result[file_field["name"]] = instance.file.url

        drivefile = instance.drivefile_set.first()  # noqa: ORM002
        if drivefile:
            result["gdrive_url"] = DRIVE_FILE_VIEW_URL.format(file_id=drivefile.file_id)

        declared = _declared_field_names(instance)
        if declared & {"language", "locale"}:
            # Copied, never mutated in place: result["metadata"] can be the
            # same dict as instance.metadata, and writing a derived value onto
            # the instance would let a later save persist it.
            metadata = dict(result.get("metadata") or {})
            # Assigned unconditionally rather than only when absent.
            # resolve_language_locale already gives a stored value precedence,
            # so re-checking here would only serve to echo a stored value back
            # *unnormalized* -- showing "ES" in the form while "es" publishes.
            # Writing what the resolver returns keeps the form and the publish
            # path identical for every input, which is the whole point of both
            # routing through it.
            language, locale = resolve_language_locale(instance)
            if "language" in declared:
                metadata["language"] = language
            if "locale" in declared and locale:
                metadata["locale"] = locale
            result["metadata"] = metadata

        return result

    class Meta:
        model = WebsiteContent
        read_only_fields = [
            "text_id",
            "type",
            "content_context",
            "url_path",
            "filename",
            "is_deletable_by_resourcetype",
        ]
        fields = [
            *read_only_fields,
            "title",
            "markdown",
            "metadata",
            "file",
            "updated_on",
        ]


class WebsiteContentCreateSerializer(
    serializers.ModelSerializer,
    RequestUserSerializerMixin,
    RejectDangerousMarkdownMixin,
):
    """Serializer which creates a new WebsiteContent"""

    def validate_metadata(self, value):
        """Validate metadata contents that need cross-field/content-type context"""
        if self.initial_data.get("type") == CONTENT_TYPE_EXTERNAL_RESOURCE:
            value = validate_external_resource_metadata(value)
        return value

    def create(self, validated_data):
        user = self.user_from_request()
        added_context_data = {
            field: self.context[field]
            for field in ["is_page_content", "filename", "dirpath", "text_id"]
            if field in self.context
        }
        if validated_data.get("type") == CONTENT_TYPE_RESOURCE:
            update_youtube_thumbnail(
                self.context["website_id"], validated_data.get("metadata")
            )

        if "file" in validated_data:
            if "metadata" not in validated_data:
                validated_data["metadata"] = {}
            validated_data["metadata"]["file_type"] = detect_mime_type(
                validated_data["file"]
            )

        text_id = added_context_data.get("text_id") or validated_data.get("text_id")
        website = Website.objects.select_related("starter").get(
            pk=self.context["website_id"]
        )
        content_type = validated_data.get("type")
        order_field = get_order_field(website, content_type)
        if order_field:
            # New content goes to the end of an ordered list.
            validated_data["metadata"] = {
                **(validated_data.get("metadata") or {}),
                **last_position(website, content_type, order_field),
            }
        # Only shared content needs a transaction, for the lock that the
        # check below takes. See the note in the detail serializer's update.
        is_shared = bool(get_shared_config(website, content_type))
        with transaction.atomic() if is_shared else nullcontext():
            if text_id and shared_text_id_in_use(website, content_type, text_id):
                # The same text_id on two sites means the same thing, so a
                # copy has to be made from the existing one, not typed in.
                raise serializers.ValidationError(
                    {"text_id": "Another site already has content with this id."}
                )
            instance = super().create(
                {
                    "website_id": self.context["website_id"],
                    "owner": user,
                    "updated_by": user,
                    **validated_data,
                    **added_context_data,
                }
            )
        update_website_backend(instance.website)
        if instance.type == CONTENT_TYPE_METADATA:
            sync_website_title(instance)
        return instance

    class Meta:
        model = WebsiteContent
        fields = [
            "text_id",
            "type",
            "title",
            "markdown",
            "metadata",
            "filename",
            "dirpath",
            "file",
            "is_page_content",
        ]


class ExportWebsiteSerializer(serializers.ModelSerializer):
    """Serializes Website objects for export"""

    class Meta:
        model = Website
        fields = "__all__"

    def to_representation(self, instance):
        fields = super().to_representation(instance)
        fields["owner"] = None
        fields["gdrive_folder"] = ""
        fields["has_unpublished_draft"] = True
        fields["draft_publish_date"] = None
        fields["latest_build_id_draft"] = None
        fields["draft_publish_status"] = PUBLISH_STATUS_NOT_STARTED
        fields["draft_publish_status_updated_on"] = None
        fields["draft_last_published_by"] = None
        fields["has_unpublished_live"] = True
        fields["publish_date"] = None
        fields["latest_build_id_live"] = None
        fields["live_publish_status"] = PUBLISH_STATUS_NOT_STARTED
        fields["live_publish_status_updated_on"] = None
        fields["live_last_published_by"] = None
        fields["unpublish_status"] = None
        fields["unpublish_status_updated_on"] = None
        fields["last_unpublished_by"] = None
        return {"model": "websites.website", "pk": instance.pk, "fields": fields}


class ExportWebsiteContentSerializer(serializers.ModelSerializer):
    """Serializes Website objects for export"""

    class Meta:
        model = WebsiteContent
        fields = "__all__"

    def to_representation(self, instance):
        fields = super().to_representation(instance)
        fields["owner"] = None
        fields["updated_by"] = None
        if fields["file"]:
            filename = Path(urlparse(fields["file"]).path).name
            fields["file"] = str(Path(instance.website.url_path) / filename)
        return {"model": "websites.websitecontent", "pk": instance.pk, "fields": fields}
