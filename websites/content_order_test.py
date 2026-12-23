"""Tests for content that authors put in an order of their own"""

import pytest
from django.urls import reverse

from websites.content_order import get_order_field, reorder_content
from websites.factories import (
    WebsiteContentFactory,
    WebsiteFactory,
    WebsiteStarterFactory,
)
from websites.models import Website, WebsiteContent
from websites.shared_content import get_shared_config, propagate_shared_content

pytestmark = pytest.mark.django_db

PERSON_TYPE = "person"
OTHER_TYPE = "note"


def _config(slug):
    fields = [{"label": "Title", "name": "title", "widget": "string"}]
    return {
        "root-url-path": "courses",
        "collections": [
            {
                "category": "Content",
                "folder": "content/people",
                "label": "People",
                "name": PERSON_TYPE,
                "slug": "text_id",
                "order_field": "order",
                "shared": {"starters": [slug]},
                "fields": fields,
            },
            {
                "category": "Content",
                "folder": "content/notes",
                "label": "Notes",
                "name": OTHER_TYPE,
                "fields": fields,
            },
        ],
    }


@pytest.fixture
def website():
    """Return a published site whose `person` collection is ordered by authors"""
    starter = WebsiteStarterFactory.create(
        slug="ordered-starter", config=_config("ordered-starter")
    )
    return WebsiteFactory.create(starter=starter, published=True)


def _person(website, title, order=None, **kwargs):
    return WebsiteContentFactory.create(
        website=website,
        type=PERSON_TYPE,
        title=title,
        metadata={} if order is None else {"order": order},
        **kwargs,
    )


def _url(website, suffix=""):
    base = reverse(
        "websites_content_api-list", kwargs={"parent_lookup_website": website.name}
    )
    return f"{base}{suffix}"


def test_get_order_field(website):
    """Only a collection that names an order field is ordered"""
    assert get_order_field(website, PERSON_TYPE) == "order"
    assert get_order_field(website, OTHER_TYPE) is None
    assert get_order_field(website, "nothing") is None
    assert get_order_field(WebsiteFactory.create(starter=None), PERSON_TYPE) is None


def test_listing_is_in_author_order(website, drf_client, global_admin_user):
    """The listing sorts by position as a number, then by title"""
    _person(website, "Tenth", "10")
    _person(website, "Second", 2)
    _person(website, "First", "1")
    _person(website, "b no position")
    _person(website, "A not a number", "soon")
    drf_client.force_login(global_admin_user)
    resp = drf_client.get(_url(website), {"type": PERSON_TYPE})
    assert [item["title"] for item in resp.data["results"]] == [
        "First",
        "Second",
        "Tenth",
        "A not a number",
        "b no position",
    ]


def test_listing_of_an_unordered_type_is_newest_first(
    website, drf_client, global_admin_user
):
    """Other collections keep the usual order"""
    first = WebsiteContentFactory.create(website=website, type=OTHER_TYPE)
    second = WebsiteContentFactory.create(website=website, type=OTHER_TYPE)
    drf_client.force_login(global_admin_user)
    resp = drf_client.get(_url(website), {"type": OTHER_TYPE})
    assert [item["text_id"] for item in resp.data["results"]] == [
        second.text_id,
        first.text_id,
    ]


def test_reorder_writes_positions_to_this_site_only(
    website, drf_client, global_admin_user, mocker, django_capture_on_commit_callbacks
):
    """Reordering sets each position, syncs the site, and is not an edit"""
    sync = mocker.patch("websites.content_order.update_website_backend")
    other_site = WebsiteFactory.create(starter=website.starter, published=True)
    people = [
        _person(website, "A", "1", text_id="a"),
        _person(website, "B", "2", text_id="b"),
        _person(website, "C", text_id="c"),
    ]
    elsewhere = _person(other_site, "A", "7", text_id="a")
    before = {person.pk: (person.updated_on, person.updated_by_id) for person in people}
    Website.objects.filter(pk=website.pk).update(
        has_unpublished_live=False, has_unpublished_draft=False
    )
    drf_client.force_login(global_admin_user)
    with django_capture_on_commit_callbacks(execute=True):
        resp = drf_client.post(
            _url(website, "reorder/"),
            {"type": PERSON_TYPE, "text_ids": ["c", "a", "b"]},
            format="json",
        )
    assert resp.status_code == 204
    positions = {
        person.text_id: person.metadata["order"]
        for person in WebsiteContent.objects.filter(website=website)
    }
    assert positions == {"c": "1", "a": "2", "b": "3"}
    for person in WebsiteContent.objects.filter(website=website):
        assert (person.updated_on, person.updated_by_id) == before[person.pk]
        assert person.content_sync_state.is_synced is False
    elsewhere.refresh_from_db()
    assert elsewhere.metadata["order"] == "7"
    website.refresh_from_db()
    assert website.has_unpublished_live is True
    assert website.has_unpublished_draft is True
    sync.assert_called_once_with(website)

    resp = drf_client.get(_url(website), {"type": PERSON_TYPE})
    assert [item["text_id"] for item in resp.data["results"]] == ["c", "a", "b"]


def test_reorder_to_the_same_order_changes_nothing(website, mocker):
    """Nothing is written or synced when the order is already as given"""
    sync = mocker.patch("websites.content_order.update_website_backend")
    upsert = mocker.patch("websites.content_order.upsert_content_sync_state")
    _person(website, "A", "1", text_id="a")
    _person(website, "B", "2", text_id="b")
    reorder_content(website, PERSON_TYPE, ["a", "b"])
    upsert.assert_not_called()
    sync.assert_not_called()


@pytest.mark.parametrize(
    "payload",
    [
        {"type": PERSON_TYPE, "text_ids": ["a"]},
        {"type": PERSON_TYPE, "text_ids": ["a", "b", "x"]},
        {"type": PERSON_TYPE, "text_ids": ["a", "a"]},
        {"type": PERSON_TYPE, "text_ids": "a"},
        {"type": PERSON_TYPE},
        {"type": OTHER_TYPE, "text_ids": []},
        {"text_ids": ["a", "b"]},
    ],
)
def test_reorder_refuses_a_list_that_does_not_match(
    website, drf_client, global_admin_user, payload
):
    """A list that is not exactly the site's content is refused whole"""
    _person(website, "A", "1", text_id="a")
    _person(website, "B", "2", text_id="b")
    drf_client.force_login(global_admin_user)
    resp = drf_client.post(_url(website, "reorder/"), payload, format="json")
    assert resp.status_code == 400
    positions = {
        person.text_id: person.metadata["order"]
        for person in WebsiteContent.objects.filter(website=website)
    }
    assert positions == {"a": "1", "b": "2"}


def test_reorder_permissions(website, drf_client):
    """Someone who cannot edit the site cannot reorder its content"""
    resp = drf_client.post(
        _url(website, "reorder/"),
        {"type": PERSON_TYPE, "text_ids": []},
        format="json",
    )
    assert resp.status_code in (401, 403)


def test_new_content_goes_to_the_end(website, drf_client, global_admin_user, mocker):
    """Content created in the CMS is placed last, whatever the form sends"""
    mocker.patch("websites.serializers.update_website_backend")
    _person(website, "A", "1")
    _person(website, "B", "2")
    drf_client.force_login(global_admin_user)
    resp = drf_client.post(
        _url(website),
        {"type": PERSON_TYPE, "title": "New", "metadata": {"order": "1"}},
        format="json",
    )
    assert resp.status_code == 201
    created = WebsiteContent.objects.get(website=website, title="New")
    assert created.metadata["order"] == "3"


def test_copied_content_goes_to_the_end(website, drf_client, global_admin_user, mocker):
    """A copy from another site is placed last, not where the other site has it"""
    mocker.patch("websites.views.update_website_backend")
    other_site = WebsiteFactory.create(starter=website.starter, published=True)
    _person(other_site, "Shared", "1", text_id="shared")
    _person(website, "A", "1")
    drf_client.force_login(global_admin_user)
    resp = drf_client.post(
        _url(website, "copy_shared/"),
        {"type": PERSON_TYPE, "text_id": "shared"},
        format="json",
    )
    assert resp.status_code == 201
    copy = WebsiteContent.objects.get(website=website, text_id="shared")
    assert copy.metadata["order"] == "2"


def test_edit_does_not_change_a_position(
    website, drf_client, global_admin_user, mocker
):
    """A position sent by an edit form is ignored"""
    mocker.patch("websites.serializers.update_website_backend")
    person = _person(website, "A", "2", text_id="a")
    drf_client.force_login(global_admin_user)
    resp = drf_client.patch(
        _url(website, "a/"),
        {"title": "Renamed", "metadata": {"order": "9", "note": "kept"}},
        format="json",
    )
    assert resp.status_code == 200
    person.refresh_from_db()
    assert person.title == "Renamed"
    assert person.metadata == {"order": "2", "note": "kept"}


def test_a_position_is_never_shared_between_sites(website):
    """The order field is local without being listed, so an edit leaves it alone"""
    assert get_shared_config(website, PERSON_TYPE)["local_fields"] == ["order"]
    other_site = WebsiteFactory.create(starter=website.starter, published=True)
    edited = WebsiteContentFactory.create(
        website=website,
        type=PERSON_TYPE,
        text_id="a",
        title="New name",
        metadata={"order": "1", "note": "new"},
    )
    elsewhere = _person(other_site, "Old name", "7", text_id="a")
    propagate_shared_content(edited)
    elsewhere.refresh_from_db()
    assert elsewhere.title == "New name"
    assert elsewhere.metadata == {"order": "7", "note": "new"}
