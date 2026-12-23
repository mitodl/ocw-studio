"""Views for websites"""

import json
import logging
import os

from django.conf import settings
from django.contrib.auth.models import Group
from django.contrib.postgres.search import SearchQuery, SearchVector
from django.db import IntegrityError, transaction
from django.db.models import Case, CharField, F, OuterRef, Prefetch, Q, Value, When
from django.utils.functional import cached_property
from django.utils.text import slugify
from guardian.shortcuts import get_groups_with_perms, get_objects_for_user
from mitol.common.utils.datetime import now_in_utc
from rest_framework import mixins, status, viewsets
from rest_framework.decorators import action
from rest_framework.exceptions import ValidationError
from rest_framework.generics import get_object_or_404
from rest_framework.response import Response
from rest_framework_extensions.mixins import NestedViewSetMixin

from content_sync.api import (
    sync_github_website_starters,
    trigger_publish,
    trigger_unpublished_removal,
    update_website_backend,
)
from content_sync.constants import VERSION_DRAFT, VERSION_LIVE
from content_sync.tasks import (
    remove_website_in_root_website,
    rerun_unpublished_removal,
    update_mass_build_pipelines_on_publish,
)
from gdrive_sync.constants import WebsiteSyncStatus
from gdrive_sync.tasks import import_website_files
from main import features
from main.permissions import ReadonlyPermission
from main.utils import uuid_string, valid_key
from main.views import DefaultPagination
from users.models import User
from websites import constants
from websites.api import (
    get_valid_new_filename,
    sync_website_content_references,
    update_website_status,
)
from websites.constants import (
    CONTENT_TYPE_COURSE_LIST,
    CONTENT_TYPE_METADATA,
    CONTENT_TYPE_PAGE,
    CONTENT_TYPE_RESOURCE,
    CONTENT_TYPE_RESOURCE_COLLECTION,
    PUBLISH_STATUS_FAILED,
    PUBLISH_STATUS_NOT_STARTED,
    PUBLISH_STATUS_SUCCEEDED,
    PUBLISH_STATUSES_FINAL,
    RESOURCE_TYPE_DOCUMENT,
    RESOURCE_TYPE_IMAGE,
    RESOURCE_TYPE_OTHER,
    RESOURCE_TYPE_VIDEO,
    WebsiteStarterStatus,
)
from websites.content_order import (
    get_order_field,
    in_author_order,
    last_position,
    reorder_content,
)
from websites.deletion_utils import (
    delete_related_captions_and_transcript,
    delete_resource,
)
from websites.models import Website, WebsiteContent, WebsiteStarter
from websites.permissions import (
    BearerTokenPermission,
    HasWebsiteCollaborationPermission,
    HasWebsiteContentPermission,
    HasWebsitePermission,
    HasWebsitePreviewPermission,
    HasWebsitePublishPermission,
    is_global_admin,
)
from websites.serializers import (
    WebsiteBasicSerializer,
    WebsiteCollaboratorSerializer,
    WebsiteContentCreateSerializer,
    WebsiteContentDetailSerializer,
    WebsiteContentSerializer,
    WebsiteDetailSerializer,
    WebsiteMassBuildSerializer,
    WebsiteSerializer,
    WebsiteStarterDetailSerializer,
    WebsiteStarterSerializer,
    WebsiteStatusSerializer,
    WebsiteUnpublishSerializer,
    WebsiteUrlSerializer,
    WebsiteWriteSerializer,
)
from websites.shared_content import (
    apply_shared_values,
    find_shared_source,
    get_shared_config,
    lock_shared_text_id,
    search_shared_content,
    shared_values,
)
from websites.site_config_api import SiteConfig
from websites.utils import (
    get_valid_base_filename,
    permissions_group_name_for_role,
)

log = logging.getLogger(__name__)


class WebsiteViewSet(
    NestedViewSetMixin,
    mixins.ListModelMixin,
    mixins.RetrieveModelMixin,
    mixins.CreateModelMixin,
    mixins.UpdateModelMixin,
    viewsets.GenericViewSet,
):
    """
    Viewset for Websites
    """

    pagination_class = DefaultPagination
    permission_classes = (HasWebsitePermission,)
    lookup_field = "name"

    def get_queryset(self):
        """
        Generate a QuerySet for fetching websites.
        """
        ordering = self.request.query_params.get("sort", "-updated_on")
        website_type = self.request.query_params.get("type", None)
        search = self.request.query_params.get("search", None)
        resourcetype = self.request.query_params.get("resourcetype", None)
        published = self.request.query_params.get("published", None)

        user = self.request.user
        published_filter = Q(
            first_published_to_production__isnull=False,
            first_published_to_production__lte=now_in_utc(),
            publish_date__isnull=False,
            unpublish_status__isnull=True,
            websitecontent__type=CONTENT_TYPE_METADATA,
            websitecontent__metadata__isnull=False,
        )
        if self.request.user.is_anonymous:
            # Anonymous users should get a list of all published websites (used for ocw-www carousel)  # noqa: E501
            ordering = "-first_published_to_production"
            queryset = Website.objects.filter(published_filter).distinct()
        elif is_global_admin(user):
            # Global admins should get a list of all websites, published or not.
            queryset = Website.objects.all()
        else:
            # Other authenticated users should get a list of websites they are editors/admins/owners for.  # noqa: E501
            queryset = get_objects_for_user(user, constants.PERMISSION_VIEW)

        # Only superusers should be able to edit the test sites
        if not self.request.user.is_superuser:
            queryset = queryset.exclude(name__in=settings.OCW_TEST_SITE_SLUGS)

        if search is not None and search != "":
            # search query param is used in react-select typeahead, and should
            # match on the title, name, and short_id
            search_filter = Q(search=SearchQuery(search)) | Q(search__icontains=search)
            if "." in search:
                # postgres text search behaves oddly with periods but not dashes
                search_filter = search_filter | Q(
                    search=SearchQuery(search.replace(".", "-"))
                )
            queryset = queryset.annotate(
                search=SearchVector(
                    "name",
                    "title",
                    "short_id",
                )
            ).filter(search_filter)

        if resourcetype is not None:
            queryset = queryset.filter(metadata__resourcetype=resourcetype)

        if website_type is not None:
            queryset = queryset.filter(starter__slug=website_type)

        if published is not None:
            published = _parse_bool(published)
            if published:
                queryset = queryset.filter(published_filter)
            else:
                queryset = queryset.exclude(published_filter)

        return queryset.select_related("starter").order_by(ordering)

    def get_serializer_class(self):
        if self.action == "list":
            return WebsiteSerializer
        elif self.action == "create":
            return WebsiteWriteSerializer
        elif self.action == "retrieve" and _parse_bool(
            self.request.query_params.get("only_status")
        ):
            return WebsiteStatusSerializer
        elif self.action in ("preview", "publish"):
            return WebsiteUrlSerializer
        else:
            return WebsiteDetailSerializer

    def get_serializer(self, *args, **kwargs):
        serializer_class = self.get_serializer_class()
        kwargs["context"] = self.get_serializer_context()

        # If a new website is being created, and the request includes a title but not a name, auto-generate the  # noqa: E501
        # name by slugify-ing the title before passing the data off to the serializer.
        if (
            self.request.method == "POST"
            and "name" not in self.request.data
            and self.request.data.get("title")
        ):
            request_data = self.request.data.copy()
            request_data["name"] = slugify(request_data["title"])
            kwargs["data"] = request_data

        return serializer_class(*args, **kwargs)

    def publish_version(self, name, version, request):
        """Process a publish request for the specified version"""
        try:
            website = self.get_object()
            republished = version == VERSION_LIVE and website.unpublish_status
            if website.publish_date is None:
                if not request.data.get("url_path"):
                    request.data["url_path"] = None
                serializer = WebsiteUrlSerializer(data=request.data, instance=website)
                if serializer.is_valid(raise_exception=True):
                    serializer.update(website, serializer.validated_data)
            if version == VERSION_DRAFT:
                Website.objects.filter(pk=website.pk).update(
                    has_unpublished_draft=False,
                    draft_publish_status=constants.PUBLISH_STATUS_NOT_STARTED,
                    draft_publish_status_updated_on=now_in_utc(),
                    latest_build_id_draft=None,
                    draft_last_published_by=request.user,
                )
            else:
                Website.objects.filter(pk=website.pk).update(
                    has_unpublished_live=False,
                    live_publish_status=constants.PUBLISH_STATUS_NOT_STARTED,
                    live_publish_status_updated_on=now_in_utc(),
                    latest_build_id_live=None,
                    live_last_published_by=request.user,
                    unpublish_status=None,
                    last_unpublished_by=None,
                )
            trigger_publish(website.name, version)
            if republished:
                # Add the site back to the mass builds unpublishing removed it from,
                # which the build dates alone would skip
                update_mass_build_pipelines_on_publish.delay(
                    version=version, website_pk=website.pk, both_versions=True
                )
            return Response(status=200)
        except ValidationError as ve:
            return Response(data=ve.detail, status=status.HTTP_400_BAD_REQUEST)
        except Exception as exc:  # pylint: disable=broad-except
            log.exception("Error publishing %s version for %s", version, name)
            return Response(status=500, data={"details": str(exc)})

    @action(
        detail=True, methods=["post"], permission_classes=[HasWebsitePreviewPermission]
    )
    def preview(self, request, name=None):
        """Trigger a preview task for the website"""
        return self.publish_version(name, VERSION_DRAFT, request)

    @action(
        detail=True, methods=["post"], permission_classes=[HasWebsitePublishPermission]
    )
    def publish(self, request, name=None):
        """Trigger a publish task for the website"""
        return self.publish_version(name, VERSION_LIVE, request)

    @action(
        detail=True,
        methods=["post", "get"],
        permission_classes=[HasWebsitePublishPermission],
    )
    def unpublish(self, request, name=None):
        """Unpublish the site and trigger the remove-unpublished-sites pipeline"""
        try:
            website = self.get_object()
            if request.method == "GET":
                ocw_www_dependencies = WebsiteContent.objects.filter(
                    (
                        Q(type=CONTENT_TYPE_COURSE_LIST)
                        | Q(type=CONTENT_TYPE_RESOURCE_COLLECTION)
                    ),
                    (
                        Q(metadata__courses__icontains=website.name)
                        | Q(metadata__resources__content__icontains=website.name)
                    ),
                    website__name=settings.ROOT_WEBSITE_NAME,
                )
                course_content_dependencies = WebsiteContent.objects.filter(
                    ~Q(website__name=website.name),
                    type=CONTENT_TYPE_PAGE,
                    markdown__icontains=website.name,
                )
                course_dependencies = Website.objects.filter(
                    ~Q(name=website.name), metadata__icontains=website.name
                )
                return Response(
                    status=200,
                    data={
                        "site_dependencies": {
                            "ocw_www": WebsiteContentSerializer(
                                instance=ocw_www_dependencies, many=True
                            ).data,
                            "course": WebsiteBasicSerializer(
                                instance=course_dependencies, many=True
                            ).data,
                            "course_content": WebsiteContentSerializer(
                                instance=course_content_dependencies, many=True
                            ).data,
                        }
                    },
                )
            else:
                website.unpublish_status = PUBLISH_STATUS_NOT_STARTED
                website.unpublish_status_updated_on = now_in_utc()
                website.last_unpublished_by = request.user
                website.save()
                trigger_unpublished_removal(website)
                update_mass_build_pipelines_on_publish.delay(
                    version=VERSION_LIVE, website_pk=website.pk, both_versions=True
                )
                return Response(
                    status=200,
                    data="The site has been submitted for unpublishing.",
                )
        except Exception as exc:  # pylint: disable=broad-except
            log.exception("Error unpublishing %s", name)
            return Response(status=500, data={"details": str(exc)})

    @action(detail=True, methods=["post"], permission_classes=[BearerTokenPermission])
    def pipeline_status(self, request, name=None):
        """Process webhook requests from concourse pipeline runs"""
        website = get_object_or_404(Website, name=name)
        data = request.data
        version = data["version"]
        publish_status = data.get("status")
        unpublished = data.get("unpublished", False) and version == VERSION_LIVE
        build_id = data.get("build_id")
        build_type = data.get("build_type")
        is_cdn_cache_step = data.get("is_cdn_cache_step", False)
        theme_slug = data.get("theme_slug")
        is_extra_theme = theme_slug in settings.OCW_EXTRA_COURSE_THEMES

        if unpublished and website.unpublish_status is None:
            # The site was published again after the removal listed it
            return Response(status=200)
        if build_type != "offline" and not is_extra_theme:
            update_website_status(
                website,
                version,
                publish_status,
                now_in_utc(),
                unpublished=unpublished,
                build_id=build_id,
                is_cdn_cache_step=is_cdn_cache_step,
            )
        if (
            version == VERSION_LIVE
            and not unpublished
            and publish_status in [*PUBLISH_STATUSES_FINAL, PUBLISH_STATUS_FAILED]
            and website.unpublish_status is not None
        ):
            # A live build that was already running when the site was unpublished
            # may have uploaded it again after the removal
            rerun_unpublished_removal.delay(website.name)

        return Response(status=200)

    @action(detail=True, methods=["get"], permission_classes=[BearerTokenPermission])
    def hide_download(self, request, name=None):  # noqa: ARG002
        """Process webhook requests from concourse pipeline runs"""
        website = get_object_or_404(Website, name=name)
        hide_download = False
        if website.name != settings.ROOT_WEBSITE_NAME:
            content = WebsiteContent.objects.get(
                website=website, type=CONTENT_TYPE_METADATA
            )
            hide_download = content and content.metadata.get("hide_download")
        return Response(
            status=200,
            data={} if hide_download else {"version": str(now_in_utc().timestamp())},
        )

    @action(detail=True, methods=["post"], permission_classes=[BearerTokenPermission])
    def remove_from_root_website(self, request, name=None):
        """
        Remove the website listing from the root website and sync to backend.

        Args:
            request: The HTTP request object
            name (str): The name of the website to remove from the root website

        Query parameters:
            version (str): The pipeline version to rebuild (draft or live)

        Returns:
            200: Content was successfully removed and synced to backend
            404: Website not found or no content to remove
        """
        website = get_object_or_404(Website, name=name)
        version = request.query_params.get("version", "draft")

        if remove_website_in_root_website(website, version):
            return Response(
                {
                    "status": "success",
                    "message": "Content removed and synced to backend",
                },
                status=200,
            )
        return Response(
            {"status": "not_found", "message": "No content to remove"},
            status=404,
        )


class WebsiteMassBuildViewSet(viewsets.ViewSet):
    """Return a list of previously published sites, with the info required by the mass-build-sites pipeline"""  # noqa: E501

    serializer_class = WebsiteMassBuildSerializer
    permission_classes = (BearerTokenPermission,)

    def list(self, request):  # noqa: ARG002
        """Return a list of websites that have been previously published, per version"""
        version = self.request.query_params.get("version")
        starter = self.request.query_params.get("starter")
        if version not in (VERSION_LIVE, VERSION_DRAFT):
            msg = "Invalid version"
            raise ValidationError(msg)
        publish_date_field = (
            "publish_date" if version == VERSION_LIVE else "draft_publish_date"
        )

        # Get all sites, minus any sites that have never been successfully published
        sites = Website.objects.exclude(
            Q(**{f"{publish_date_field}__isnull": True}) | Q(url_path__isnull=True)
        )
        # For live builds, exclude previously published sites that have been unpublished
        if version == VERSION_LIVE:
            sites = sites.exclude(unpublish_status__isnull=False)
        # If a starter has been specified by the query, only return sites made with that starter  # noqa: E501
        if starter:
            sites = sites.filter(starter=WebsiteStarter.objects.get(slug=starter))
        # Exclude the test sites from the mass build
        sites = sites.exclude(name__in=settings.OCW_TEST_SITE_SLUGS)
        sites = sites.prefetch_related("starter").order_by("name")
        serializer = WebsiteMassBuildSerializer(instance=sites, many=True)
        return Response({"sites": serializer.data})


class WebsiteUnpublishViewSet(viewsets.ViewSet):
    """
    Return a list of sites that need to be unpublished, with the info required by the remove-unpublished-sites pipeline
    """  # noqa: E501

    permission_classes = (BearerTokenPermission,)

    def list(self, request):  # noqa: ARG002
        """Return a list of websites that need to be processed by the remove-unpublished-sites pipeline"""  # noqa: E501
        sites = (
            Website.objects.exclude(
                Q(unpublish_status=PUBLISH_STATUS_SUCCEEDED)
                | Q(unpublish_status__isnull=True)
            )
            .prefetch_related("starter")
            .order_by("name")
        )
        serializer = WebsiteUnpublishSerializer(instance=sites, many=True)
        return Response({"sites": serializer.data})

    @action(detail=False, methods=["post"])
    def rerun(self, request):
        """Remove again the listed sites that are unpublished, after a mass build batch built them"""  # noqa: E501
        for name in Website.objects.filter(
            name__in=request.data.get("sites", []), unpublish_status__isnull=False
        ).values_list("name", flat=True):
            rerun_unpublished_removal.delay(name)
        return Response(status=200)


class WebsiteStarterViewSet(
    mixins.ListModelMixin,
    mixins.RetrieveModelMixin,
    viewsets.GenericViewSet,
):
    """
    Viewset for WebsiteStarters
    """

    permission_classes = (ReadonlyPermission,)

    def get_queryset(self):
        queryset = WebsiteStarter.objects.filter(
            status__in=WebsiteStarterStatus.ALLOWED_STATUSES
        ).all()
        if features.is_enabled(features.USE_LOCAL_STARTERS):
            return queryset
        else:
            return queryset.filter(source=constants.STARTER_SOURCE_GITHUB)

    def get_serializer_class(self):
        if self.action == "list":
            return WebsiteStarterSerializer
        else:
            return WebsiteStarterDetailSerializer

    @action(detail=False, methods=["post"], permission_classes=[])
    def site_configs(self, request):
        """Process webhook requests for WebsiteStarter site configs"""
        data = json.loads(request.body)
        if data.get("repository"):
            try:
                if not valid_key(settings.GITHUB_WEBHOOK_KEY, request):
                    return Response(status=status.HTTP_403_FORBIDDEN)
                files = [
                    file
                    for sublist in [
                        commit["modified"] + commit["added"]
                        for commit in data.get("commits") or []
                    ]
                    for file in sublist
                    if os.path.basename(file)  # noqa: PTH119
                    == settings.OCW_STUDIO_SITE_CONFIG_FILE
                ]
                ref = data.get("ref") or ""
                if ref.startswith("refs/tags/") and data.get("deleted"):
                    # Nothing to sync from a tag that was just deleted.
                    return Response(status=status.HTTP_202_ACCEPTED)
                if ref.startswith("refs/tags/"):
                    # A tag push lists no files. The tagged commit is "head_commit";
                    # "after" is the tag object when the tag is annotated.
                    sync_github_website_starters(
                        data["repository"]["html_url"],
                        files,
                        commit=(data.get("head_commit") or {}).get("id")
                        or data.get("after"),
                        tag=ref.removeprefix("refs/tags/"),
                    )
                else:
                    sync_github_website_starters(
                        data["repository"]["html_url"], files, commit=data.get("after")
                    )
            except Exception as exc:  # pylint: disable=broad-except
                log.exception("Error syncing config files")
                return Response(status=500, data={"details": str(exc)})
            return Response(status=status.HTTP_202_ACCEPTED)
        else:
            # Only github webhooks are currently supported
            return Response(status=status.HTTP_400_BAD_REQUEST)


class WebsiteCollaboratorViewSet(
    NestedViewSetMixin,
    viewsets.ModelViewSet,
):
    """Viewset for Website collaborators along with their group/role"""

    serializer_class = WebsiteCollaboratorSerializer
    permission_classes = (HasWebsiteCollaborationPermission,)
    pagination_class = DefaultPagination
    lookup_url_kwarg = "user_id"

    @cached_property
    def website(self):
        """Fetches the Website for this request"""  # noqa: D401
        return get_object_or_404(Website, name=self.kwargs.get("parent_lookup_website"))

    def get_queryset(self):
        """
        Builds a queryset of relevant users with permissions for this website, and annotates them by group name/role
        (owner, administrator, editor, or global administrator)
        """  # noqa: D401, E501
        website = self.website
        website_group_names = [
            *list(get_groups_with_perms(website).values_list("name", flat=True)),
            constants.GLOBAL_ADMIN,
        ]
        owner_user_id = website.owner.id if website.owner else None

        return (
            User.objects.filter(
                Q(id=owner_user_id) | Q(groups__name__in=website_group_names)
            )
            .annotate(
                role=Case(
                    When(id=owner_user_id, then=Value(constants.ROLE_OWNER)),
                    default=Group.objects.filter(
                        user__id=OuterRef("id"), name__in=website_group_names
                    )
                    .annotate(
                        role_name=Case(
                            *(
                                [
                                    When(
                                        name=permissions_group_name_for_role(
                                            role, website
                                        ),
                                        then=Value(role),
                                    )
                                    for role in constants.ROLE_GROUP_MAPPING
                                ]
                            ),
                            output_field=CharField(),
                        )
                    )
                    .values("role_name")[:1],
                    output_field=CharField(),
                )
            )
            .order_by("name", "id")
            .distinct()
        )

    def get_serializer_context(self):
        """Get the serializer context"""
        return {
            "website": self.website,
        }

    def destroy(self, request, *args, **kwargs):  # noqa: ARG002
        """Remove the user from all groups for this website"""
        user = self.get_object()
        user.groups.remove(*get_groups_with_perms(self.website))
        return Response(status=status.HTTP_204_NO_CONTENT)


def _get_derived_website_content_data(
    request_data: dict, site_config: SiteConfig, website_pk: str
) -> dict:
    """Derives values that should be added to the request data if a WebsiteContent object is being created"""  # noqa: D401, E501
    added_data = {}
    if "text_id" not in request_data:
        added_data["text_id"] = uuid_string()
    content_type = request_data.get("type")
    config_item = (
        site_config.find_item_by_name(name=content_type)
        if content_type is not None
        else None
    )
    is_page_content = False
    if site_config and config_item is not None:
        is_page_content = site_config.is_page_content(config_item)
        added_data["is_page_content"] = is_page_content
    dirpath = request_data.get("dirpath")
    if dirpath is None and config_item is not None and is_page_content:
        dirpath = config_item.file_target
        added_data["dirpath"] = dirpath
    slug_key = config_item.item.get("slug") if config_item is not None else None
    if not slug_key:
        slug_key = "title"
    slug = (
        added_data.get(slug_key)
        or request_data.get(slug_key)
        or request_data.get("metadata", {}).get(slug_key)
    )
    if slug is not None:
        added_data["filename"] = get_valid_new_filename(
            website_pk=website_pk,
            dirpath=dirpath,
            filename_base=slugify(
                get_valid_base_filename(slug, content_type), allow_unicode=True
            ),
        )
    return added_data


def _get_value_list_from_query_params(query_params, key):
    """
    Get a list of values which have keys that start with key[ or key
    """
    filter_type_keys = [
        qs_key
        for qs_key in query_params
        # View should accept "type" as a single query param, or multiple types,
        # e.g.: "?type[0]=sometype&type[1]=othertype"
        if qs_key == key or qs_key.startswith(f"{key}[")
    ]
    return [query_params[_key] for _key in filter_type_keys]


def _parse_bool(value):
    """
    Parse a query string value into a bool
    """
    return value and value.lower() != "false"


class WebsiteContentViewSet(
    NestedViewSetMixin,
    viewsets.ModelViewSet,
):
    """Viewset for WebsiteContent"""

    permission_classes = (HasWebsiteContentPermission,)
    pagination_class = DefaultPagination
    lookup_field = "text_id"

    def get_queryset(self):
        parent_lookup_website = self.kwargs.get("parent_lookup_website")
        search = self.request.query_params.get("search")
        resourcetype = self.request.query_params.get("resourcetype")
        types = _get_value_list_from_query_params(self.request.query_params, "type")
        published = self.request.query_params.get("published", None)

        base = WebsiteContent.objects.filter(
            website__name=parent_lookup_website
        ).select_related("website", "website__starter")

        queryset = base.prefetch_related(
            Prefetch(
                "referencing_content",
                queryset=WebsiteContent.objects.only("pk"),
                to_attr="prefetched_referencing_content",
            )
        )
        if types:
            queryset = queryset.filter(type__in=types)
        if search:
            queryset = queryset.filter(
                Q(title__icontains=search) | Q(file__iregex=f"{search}([^/]+$|$)")
            )
        if resourcetype:
            if resourcetype == RESOURCE_TYPE_OTHER:
                queryset = queryset.exclude(
                    metadata__resourcetype__in=[
                        RESOURCE_TYPE_IMAGE,
                        RESOURCE_TYPE_DOCUMENT,
                        RESOURCE_TYPE_VIDEO,
                    ]
                )
            else:
                queryset = queryset.filter(metadata__resourcetype=resourcetype)
        if published:
            published = _parse_bool(published)
            if published is True:
                queryset = queryset.filter(
                    website__publish_date__isnull=False,
                    # if the associated website has been published after
                    # the content record was created, then it has been published
                    # at least once
                    website__publish_date__gt=F("created_on"),
                )
            else:
                # unpublished content is any content where the associated
                # website has never been published or where the website was
                # most recently published before it was created
                queryset = queryset.filter(
                    Q(website__publish_date__isnull=True)
                    | Q(website__publish_date__lt=F("created_on"))
                )
        if "page_content" in self.request.query_params:
            queryset = queryset.filter(
                is_page_content=(_parse_bool(self.request.query_params["page_content"]))
            )
        if self.action == "list" and len(types) == 1:
            website = (
                Website.objects.filter(name=parent_lookup_website)
                .select_related("starter")
                .first()
            )
            order_field = website and get_order_field(website, types[0])
            if order_field:
                return in_author_order(queryset, order_field)
        return queryset.order_by("-updated_on", "-id")

    def get_serializer_class(self):
        detailed_list = self.request.query_params.get("detailed_list", False)
        if self.action == "list" and detailed_list:
            return WebsiteContentDetailSerializer
        elif self.action == "list":
            return WebsiteContentSerializer
        elif self.action == "create":
            return WebsiteContentCreateSerializer
        else:
            return WebsiteContentDetailSerializer

    def get_serializer_context(self):
        if self.action != "create":
            return {
                **super().get_serializer_context(),
                "content_context": _parse_bool(
                    self.request.query_params.get("content_context")
                ),
            }

        parent_lookup_website = self.kwargs.get("parent_lookup_website")
        website_qset = Website.objects.values("pk", "starter__config").get(
            name=parent_lookup_website
        )
        website_pk = website_qset["pk"]
        added_context = {"website_id": website_pk}
        raw_site_config = website_qset["starter__config"] or {}
        site_config = SiteConfig(raw_site_config)
        added_context.update(
            _get_derived_website_content_data(
                request_data=self.request.data,
                site_config=site_config,
                website_pk=website_pk,
            )
        )
        return {**super().get_serializer_context(), **added_context}

    def destroy(self, request, *args, **kwargs):
        content: WebsiteContent = self.get_object()

        is_video = (
            content.type == CONTENT_TYPE_RESOURCE
            and (content.metadata or {}).get("resourcetype") == RESOURCE_TYPE_VIDEO
        )
        if is_video:
            delete_related_captions_and_transcript(content)
            delete_resource(content)
            self.perform_destroy(content)
            return Response(status=status.HTTP_204_NO_CONTENT)

        return super().destroy(request, *args, **kwargs)

    def perform_destroy(self, instance: WebsiteContent):
        """(soft) deletes a WebsiteContent record"""
        instance.updated_by = self.request.user
        super().perform_destroy(
            instance
        )  # this actually performs a save() because it's a soft delete
        update_website_backend(instance.website)
        return instance

    def create(self, request, *args, **kwargs):  # noqa: ARG002
        """
        Override the create method to implement 'create_or_get' functionality.
        """
        parent_lookup_website = self.kwargs.get("parent_lookup_website")

        # Extract the data from the request
        types = _get_value_list_from_query_params(request.data, "type")
        metadata = request.data.get("metadata")

        # Criteria for checking duplicates in external resources only
        if constants.CONTENT_TYPE_EXTERNAL_RESOURCE in types:
            queryset = WebsiteContent.objects.filter(
                website__name=parent_lookup_website
            )
            queryset = queryset.filter(metadata__external_url=metadata["external_url"])
            content = queryset.first()

            if content:
                # If the content already exists, return it instead of creating a new one
                serializer = self.get_serializer(content)
                sync_website_content_references(content)
                return Response(serializer.data, status=status.HTTP_200_OK)

        # Proceed with creation if no existing content is found
        serializer = self.get_serializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        instance = serializer.save(updated_by=self.request.user)
        sync_website_content_references(instance)
        return Response(serializer.data, status=status.HTTP_201_CREATED)

    @action(detail=False, methods=["get"], url_path="shared")
    def shared(self, request, **kwargs):  # noqa: ARG002
        """
        Search other sites for content of a shared type that could be copied
        into this one. Query params: type, q.
        """
        website = get_object_or_404(
            Website.objects.select_related("starter"),
            name=self.kwargs.get("parent_lookup_website"),
        )
        results = search_shared_content(
            website,
            request.query_params.get("type", ""),
            request.query_params.get("q", ""),
        )
        return Response({"results": results})

    @action(detail=False, methods=["post"], url_path="copy_shared")
    def copy_shared(self, request, **kwargs):  # noqa: ARG002
        """
        Copy a shared piece of content from another site into this one,
        keeping its text_id. Body: type, text_id.
        """
        website = get_object_or_404(
            Website.objects.select_related("starter"),
            name=self.kwargs.get("parent_lookup_website"),
        )
        content_type = request.data.get("type")
        text_id = request.data.get("text_id")
        shared = get_shared_config(website, content_type)
        if not shared or not text_id:
            raise ValidationError({"text_id": "No shared content with this id."})
        try:
            with transaction.atomic():
                # Lock the copies before reading one, so an edit made on
                # another site at the same moment is either read here or
                # waits and then reaches the new copy.
                lock_shared_text_id(shared, content_type, text_id)
                source = find_shared_source(website, content_type, text_id)
                if source is None:
                    raise ValidationError(
                        {"text_id": "No shared content with this id."}
                    )
                values = shared_values(source, shared)
                instance = self._copy_shared_into(
                    website, content_type, text_id, values
                )
        except IntegrityError as exc:
            # Copied in by another request at the same moment.
            raise ValidationError(
                {"text_id": "This site already has this content."}
            ) from exc
        update_website_backend(website)
        serializer = WebsiteContentDetailSerializer(
            instance, context=self.get_serializer_context()
        )
        return Response(serializer.data, status=status.HTTP_201_CREATED)

    @action(detail=False, methods=["post"], url_path="reorder")
    def reorder(self, request, **kwargs):  # noqa: ARG002
        """
        Put this site's content of one type in the order given: a list of
        every text_id of that type, first to last.
        """
        website = get_object_or_404(
            Website.objects.select_related("starter"),
            name=self.kwargs.get("parent_lookup_website"),
        )
        text_ids = request.data.get("text_ids")
        if not isinstance(text_ids, list) or not all(
            isinstance(text_id, str) for text_id in text_ids
        ):
            raise ValidationError({"text_ids": "A list of ids is required."})
        reorder_content(website, request.data.get("type"), text_ids)
        return Response(status=status.HTTP_204_NO_CONTENT)

    def _copy_shared_into(self, website, content_type, text_id, values):
        """Create this site's copy of shared content, or restore a removed one"""
        shared = get_shared_config(website, content_type)
        order_field = get_order_field(website, content_type)
        # A copy goes to the end of the site's list, when the list is ordered.
        position = (
            last_position(website, content_type, order_field) if order_field else {}
        )
        # Locked, so a sync that is finishing the removal of this copy either
        # completes first (and a new copy is made) or waits and keeps it.
        existing = (
            WebsiteContent.all_objects.select_for_update()
            .filter(website=website, text_id=text_id)
            .first()
        )
        if existing is not None and (
            existing.deleted is None or existing.type != content_type
        ):
            raise ValidationError({"text_id": "This site already has this content."})
        if existing is not None:
            # Removed from this site earlier (a soft delete): bring it back,
            # keeping the values that belong to this site.
            existing.undelete()
            apply_shared_values(existing, values, shared)
            existing.metadata = {**existing.metadata, **position}
            existing.updated_by = self.request.user
            existing.save()
            return existing
        values = {**values, "metadata": {**values["metadata"], **position}}
        derived = _get_derived_website_content_data(
            request_data={"type": content_type, "text_id": text_id, **values},
            site_config=SiteConfig(website.starter.config),
            website_pk=website.pk,
        )
        return WebsiteContent.objects.create(
            website=website,
            type=content_type,
            text_id=text_id,
            owner=self.request.user,
            updated_by=self.request.user,
            **values,
            **derived,
        )

    def perform_update(self, serializer):
        """
        Override the update request for content
        """
        instance = serializer.save(updated_by=self.request.user)
        sync_website_content_references(instance)

    @action(
        detail=False,
        methods=["post"],
        permission_classes=(HasWebsiteContentPermission,),
    )
    def gdrive_sync(
        self,
        request,
        **kwargs,  # noqa: ARG002
    ):  # pylint:disable=unused-argument
        """Trigger a task to sync all non-video Google Drive files"""
        website = Website.objects.get(name=self.kwargs.get("parent_lookup_website"))
        website.sync_status = WebsiteSyncStatus.PENDING
        website.save()
        import_website_files.delay(website.name, user_pk=request.user.pk)
        return Response(status=200)
