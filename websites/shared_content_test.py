"""Tests for content shared between sites by text_id"""

import pytest
from django.core.management import call_command
from django.db import connection
from django.db.models.signals import post_save
from django.test.utils import CaptureQueriesContext
from django.urls import reverse

from users.factories import UserFactory
from websites.factories import (
    WebsiteContentFactory,
    WebsiteFactory,
    WebsiteStarterFactory,
)
from websites.models import Website, WebsiteContent
from websites.shared_content import (
    lock_shared_copies,
    lock_shared_key,
    propagate_shared_content,
    queue_backend_sync,
    search_shared_content,
    tokenize,
)
from websites.views import _get_derived_website_content_data

pytestmark = pytest.mark.django_db

PERSON_TYPE = "person"
PERSON_ID = "11111111-1111-1111-1111-111111111111"


def _config(starters):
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
                "shared": {
                    "starters": starters,
                    "published_only": True,
                    "match_fields": ["first_name", "last_name"],
                    "ignore_words": ["Dr.", "prof"],
                },
                "fields": [
                    {"label": "Title", "name": "title", "widget": "string"},
                    {"label": "First", "name": "first_name", "widget": "string"},
                    {"label": "Last", "name": "last_name", "widget": "string"},
                    {"label": "Order", "name": "order", "widget": "string"},
                ],
            }
        ],
    }


@pytest.fixture
def starter():
    """Return a starter whose `person` collection is shared between its sites"""
    return WebsiteStarterFactory.create(
        slug="shared-starter", config=_config(["shared-starter"])
    )


@pytest.fixture
def sites(starter):
    """Three published sites on the shared starter"""
    return WebsiteFactory.create_batch(3, starter=starter, published=True)


def _person(website, *, text_id=PERSON_ID, title="Prof. Ada B. Lovelace", **metadata):
    return WebsiteContentFactory.create(
        website=website,
        type=PERSON_TYPE,
        text_id=text_id,
        title=title,
        metadata={
            "salutation": "Prof.",
            "first_name": "Ada",
            "middle_initial": "B.",
            "last_name": "Lovelace",
            **metadata,
        },
    )


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("Dr. Ada B. Lovelace", ["dr", "ada", "lovelace"]),
        ("Lovelace, Ada", ["lovelace", "ada"]),
        ("  ADA   lovelace ", ["ada", "lovelace"]),
        ("", []),
    ],
)
def test_tokenize(text, expected):
    """Tokens ignore case, punctuation and one-letter words"""
    assert tokenize(text) == expected


@pytest.mark.parametrize(
    "query",
    [
        "Ada Lovelace",
        "Dr. Ada Lovelace",
        "Prof Ada B Lovelace",
        "Lovelace, Ada",
        "ada lovelace",
        "Lovel",
    ],
)
def test_search_ignores_name_variations(sites, query):
    """Salutation, middle initial, case, punctuation and order don't matter"""
    _person(sites[1])
    _person(sites[2])
    _person(
        sites[2],
        text_id="22222222-2222-2222-2222-222222222222",
        title="Grace Hopper",
        first_name="Grace",
        last_name="Hopper",
    )
    results = search_shared_content(sites[0], PERSON_TYPE, query)
    assert [result["text_id"] for result in results] == [PERSON_ID]
    assert results[0]["site_count"] == 2


def test_search_ignores_configured_words(sites):
    """A salutation on its own finds nothing, and doesn't match a name"""
    _person(
        sites[1],
        text_id="44444444-4444-4444-4444-444444444444",
        title="Nat Drake",
        first_name="Nat",
        last_name="Drake",
    )
    _person(sites[1])
    assert search_shared_content(sites[0], PERSON_TYPE, "Dr.") == []
    results = search_shared_content(sites[0], PERSON_TYPE, "Dr. Lovelace")
    assert [result["text_id"] for result in results] == [PERSON_ID]


def test_search_excludes_what_the_site_has_and_unpublished_sites(sites, starter):
    """Content already in the site, or only on unpublished sites, isn't offered"""
    _person(sites[0])
    _person(sites[1])
    assert search_shared_content(sites[0], PERSON_TYPE, "lovelace") == []

    draft_site = WebsiteFactory.create(starter=starter, not_published=True)
    _person(
        draft_site, text_id="33333333-3333-3333-3333-333333333333", last_name="Byron"
    )
    assert search_shared_content(sites[0], PERSON_TYPE, "byron") == []


def test_search_ignores_other_starters_and_unshared_types(sites):
    """Only sites on the listed starters are searched"""
    other = WebsiteFactory.create(published=True)
    _person(other)
    assert search_shared_content(sites[0], PERSON_TYPE, "lovelace") == []
    assert search_shared_content(other, PERSON_TYPE, "lovelace") == []


def test_propagate_updates_copies_and_keeps_local_fields(sites):
    """An edit reaches the other copies, apart from the local fields"""
    edited = _person(sites[0], order="1")
    sibling = _person(sites[1], order="3")
    unrelated = _person(sites[2], text_id="22222222-2222-2222-2222-222222222222")
    Website.objects.update(has_unpublished_live=False, has_unpublished_draft=False)

    edited.title = "Dr. Ada Lovelace"
    edited.metadata = {**edited.metadata, "salutation": "Dr.", "order": "1"}
    edited.save()
    changed = propagate_shared_content(edited, UserFactory.create())

    sibling.refresh_from_db()
    unrelated.refresh_from_db()
    assert [site.pk for site in changed] == [sites[1].pk]
    assert sibling.title == "Dr. Ada Lovelace"
    assert sibling.metadata["salutation"] == "Dr."
    assert sibling.metadata["order"] == "3"
    assert unrelated.title == "Prof. Ada B. Lovelace"
    sites[1].refresh_from_db()
    sites[2].refresh_from_db()
    assert sites[1].has_unpublished_live
    assert sites[1].has_unpublished_draft
    assert not sites[2].has_unpublished_live
    assert sibling.content_sync_state.current_checksum == sibling.calculate_checksum()

    # A second run finds nothing to change.
    assert propagate_shared_content(edited) == []


def test_edit_through_the_api_syncs_other_sites(
    sites, drf_client, global_admin_user, mocker, django_capture_on_commit_callbacks
):
    """Saving a copy in the CMS updates the others and queues a sync for each"""
    mock_sync = mocker.patch("websites.shared_content.update_website_backend")
    mocker.patch("websites.serializers.update_website_backend")
    edited = _person(sites[0])
    _person(sites[1])
    drf_client.force_login(global_admin_user)
    with django_capture_on_commit_callbacks(execute=True):
        resp = drf_client.patch(
            reverse(
                "websites_content_api-detail",
                kwargs={"parent_lookup_website": sites[0].name, "text_id": PERSON_ID},
            ),
            data={"title": "Ada Lovelace", "metadata": {"salutation": ""}},
            format="json",
        )
    assert resp.status_code == 200
    assert WebsiteContent.objects.get(website=sites[1], text_id=PERSON_ID).title == (
        "Ada Lovelace"
    )
    assert [call.args[0].pk for call in mock_sync.call_args_list] == [sites[1].pk]
    assert edited.website_id == sites[0].pk


def test_shared_search_and_copy_endpoints(sites, drf_client, global_admin_user, mocker):
    """The CMS can search other sites and copy a match into this one"""
    mocker.patch("websites.views.update_website_backend")
    _person(sites[1], order="2")
    drf_client.force_login(global_admin_user)
    base = reverse(
        "websites_content_api-list", kwargs={"parent_lookup_website": sites[0].name}
    )
    resp = drf_client.get(f"{base}shared/", {"type": PERSON_TYPE, "q": "dr lovelace"})
    assert resp.status_code == 200
    assert [result["text_id"] for result in resp.data["results"]] == [PERSON_ID]

    resp = drf_client.post(
        f"{base}copy_shared/",
        {"type": PERSON_TYPE, "text_id": PERSON_ID},
        format="json",
    )
    assert resp.status_code == 201
    copy = WebsiteContent.objects.get(website=sites[0], text_id=PERSON_ID)
    assert copy.title == "Prof. Ada B. Lovelace"
    assert copy.metadata["last_name"] == "Lovelace"
    # Placed last in this site's list, not where the other site has it.
    assert copy.metadata["order"] == "1"
    assert copy.dirpath == "content/people"
    assert copy.filename == PERSON_ID

    resp = drf_client.post(
        f"{base}copy_shared/",
        {"type": PERSON_TYPE, "text_id": PERSON_ID},
        format="json",
    )
    assert resp.status_code == 400


def test_copy_restores_a_copy_removed_earlier(
    sites, drf_client, global_admin_user, mocker
):
    """Copying something the site once had brings it back, at the end of the list"""
    mocker.patch("websites.views.update_website_backend")
    _person(sites[1], title="Dr. Ada Lovelace", order="5")
    removed = _person(sites[0], order="2")
    removed.delete()
    drf_client.force_login(global_admin_user)
    base = reverse(
        "websites_content_api-list", kwargs={"parent_lookup_website": sites[0].name}
    )
    resp = drf_client.post(
        f"{base}copy_shared/",
        {"type": PERSON_TYPE, "text_id": PERSON_ID},
        format="json",
    )
    assert resp.status_code == 201
    restored = WebsiteContent.objects.get(website=sites[0], text_id=PERSON_ID)
    assert restored.pk == removed.pk
    assert restored.title == "Dr. Ada Lovelace"
    assert restored.metadata["order"] == "1"


def test_copy_unknown_content_is_rejected(sites, drf_client, global_admin_user):
    """Only content that exists on another site of a listed starter can be copied"""
    drf_client.force_login(global_admin_user)
    base = reverse(
        "websites_content_api-list", kwargs={"parent_lookup_website": sites[0].name}
    )
    for body in (
        {"type": PERSON_TYPE, "text_id": "nope"},
        {"type": "page", "text_id": PERSON_ID},
    ):
        resp = drf_client.post(f"{base}copy_shared/", body, format="json")
        assert resp.status_code == 400


def test_shared_endpoints_permissions(sites, drf_client):
    """
    Search follows the content listing (any logged-in user, as relation fields
    across sites need), and copying needs edit access to the site.
    """
    _person(sites[1])
    base = reverse(
        "websites_content_api-list", kwargs={"parent_lookup_website": sites[0].name}
    )
    query = {"type": PERSON_TYPE, "q": "lovelace"}
    body = {"type": PERSON_TYPE, "text_id": PERSON_ID}

    assert drf_client.get(f"{base}shared/", query).status_code == 403
    assert (
        drf_client.post(f"{base}copy_shared/", body, format="json").status_code == 403
    )

    drf_client.force_login(UserFactory.create())
    assert drf_client.get(f"{base}shared/", query).status_code == 200
    assert (
        drf_client.post(f"{base}copy_shared/", body, format="json").status_code == 403
    )
    assert not WebsiteContent.objects.filter(website=sites[0]).exists()


def test_copy_ignores_content_only_on_unpublished_sites(
    sites, starter, drf_client, global_admin_user
):
    """With published_only set, content on unpublished sites cannot be copied"""
    draft_site = WebsiteFactory.create(starter=starter, not_published=True)
    _person(draft_site)
    drf_client.force_login(global_admin_user)
    base = reverse(
        "websites_content_api-list", kwargs={"parent_lookup_website": sites[0].name}
    )
    resp = drf_client.post(
        f"{base}copy_shared/",
        {"type": PERSON_TYPE, "text_id": PERSON_ID},
        format="json",
    )
    assert resp.status_code == 400
    assert not WebsiteContent.objects.filter(website=sites[0]).exists()


def test_search_caps_the_typed_words(sites):
    """A very long query is cut down instead of building a huge filter"""
    _person(sites[1])
    query = " ".join(f"word{number}" for number in range(200)) + " lovelace"
    assert search_shared_content(sites[0], PERSON_TYPE, query) == []
    results = search_shared_content(sites[0], PERSON_TYPE, "lovelace " + query)
    assert [result["text_id"] for result in results] == [PERSON_ID]


def test_edit_merges_into_a_change_made_while_waiting(
    sites, drf_client, global_admin_user, mocker
):
    """An edit starts from the copy as it is once the copies are locked"""
    mocker.patch("websites.shared_content.update_website_backend")
    mocker.patch("websites.serializers.update_website_backend")
    edited = _person(sites[0], order="1")
    _person(sites[1])

    def change_made_elsewhere(instance):
        WebsiteContent.objects.filter(pk=edited.pk).update(
            metadata={**edited.metadata, "salutation": "Dr."}
        )
        return lock_shared_copies(instance)

    mocker.patch(
        "websites.serializers.lock_shared_copies", side_effect=change_made_elsewhere
    )
    drf_client.force_login(global_admin_user)
    resp = drf_client.patch(
        reverse(
            "websites_content_api-detail",
            kwargs={"parent_lookup_website": sites[0].name, "text_id": PERSON_ID},
        ),
        data={"metadata": {"middle_initial": "C."}},
        format="json",
    )
    assert resp.status_code == 200
    for site in sites[:2]:
        copy = WebsiteContent.objects.get(website=site, text_id=PERSON_ID)
        assert copy.metadata["salutation"] == "Dr."
        assert copy.metadata["middle_initial"] == "C."


def test_delete_does_not_reach_other_sites(
    sites, drf_client, global_admin_user, mocker
):
    """Removing a copy from one site leaves the copies on other sites alone"""
    mocker.patch("websites.views.update_website_backend")
    _person(sites[0])
    sibling = _person(sites[1])
    Website.objects.update(has_unpublished_live=False, has_unpublished_draft=False)
    drf_client.force_login(global_admin_user)
    resp = drf_client.delete(
        reverse(
            "websites_content_api-detail",
            kwargs={"parent_lookup_website": sites[0].name, "text_id": PERSON_ID},
        )
    )
    assert resp.status_code == 204
    assert not WebsiteContent.objects.filter(
        website=sites[0], text_id=PERSON_ID
    ).exists()
    sibling.refresh_from_db()
    assert sibling.deleted is None
    sites[1].refresh_from_db()
    assert not sites[1].has_unpublished_live


def test_edit_of_an_unshared_type_reaches_no_other_site(
    drf_client, global_admin_user, mocker, django_capture_on_commit_callbacks
):
    """Content of a type with no shared block is never copied across sites"""
    mock_sync = mocker.patch("websites.shared_content.update_website_backend")
    mocker.patch("websites.serializers.update_website_backend")
    first, second = WebsiteFactory.create_batch(2, published=True)
    WebsiteContentFactory.create(
        website=first, type="page", text_id=PERSON_ID, title="Old"
    )
    other = WebsiteContentFactory.create(
        website=second, type="page", text_id=PERSON_ID, title="Old"
    )
    drf_client.force_login(global_admin_user)
    with django_capture_on_commit_callbacks(execute=True):
        resp = drf_client.patch(
            reverse(
                "websites_content_api-detail",
                kwargs={"parent_lookup_website": first.name, "text_id": PERSON_ID},
            ),
            data={"title": "New"},
            format="json",
        )
    assert resp.status_code == 200
    other.refresh_from_db()
    assert other.title == "Old"
    mock_sync.assert_not_called()


def test_copy_related_content_into_sites(sites, starter):
    """The backfill copies referenced content into each site, in list order"""
    source = WebsiteFactory.create(name="people-source", published=True)
    second_id = "22222222-2222-2222-2222-222222222222"
    _person(source)
    _person(
        source,
        text_id=second_id,
        title="Grace Hopper",
        first_name="Grace",
        last_name="Hopper",
    )
    WebsiteContentFactory.create(
        website=sites[0],
        type="sitemetadata",
        metadata={
            "people": {
                "content": [second_id, PERSON_ID, "missing"],
                "website": source.name,
            }
        },
    )
    args = [
        "copy_related_content_into_sites",
        "--field",
        "people",
        "--type",
        PERSON_TYPE,
        "--source",
        source.name,
        "--order-field",
        "order",
        "--filter",
        sites[0].name,
    ]
    call_command(*args)
    copies = {
        content.text_id: content
        for content in WebsiteContent.objects.filter(website=sites[0], type=PERSON_TYPE)
    }
    assert copies[second_id].metadata["order"] == "1"
    assert copies[PERSON_ID].metadata["order"] == "2"
    assert copies[PERSON_ID].title == "Prof. Ada B. Lovelace"
    assert not WebsiteContent.objects.filter(
        website=sites[1], type=PERSON_TYPE
    ).exists()

    call_command(*args)
    assert (
        WebsiteContent.objects.filter(website=sites[0], type=PERSON_TYPE).count() == 2
    )
    assert copies[PERSON_ID].owner == sites[0].owner


def test_copy_related_content_handles_repeats_and_removed_copies(sites):
    """A repeated reference is copied once, and a removed copy comes back"""
    source = WebsiteFactory.create(name="people-source", published=True)
    second_id = "22222222-2222-2222-2222-222222222222"
    _person(source)
    _person(source, text_id=second_id, title="Grace Hopper")
    removed = _person(sites[0], text_id=second_id, title="Grace Hopper", order="7")
    removed.delete()
    WebsiteContentFactory.create(
        website=sites[0],
        type="sitemetadata",
        metadata={
            "people": {
                "content": [PERSON_ID, PERSON_ID, second_id],
                "website": source.name,
            }
        },
    )
    call_command(
        "copy_related_content_into_sites",
        "--field",
        "people",
        "--type",
        PERSON_TYPE,
        "--source",
        source.name,
        "--order-field",
        "order",
        "--filter",
        sites[0].name,
    )
    copies = {
        content.text_id: content
        for content in WebsiteContent.objects.filter(website=sites[0], type=PERSON_TYPE)
    }
    assert sorted(copies) == sorted([PERSON_ID, second_id])
    assert copies[PERSON_ID].metadata["order"] == "1"
    assert copies[second_id].pk == removed.pk
    assert copies[second_id].metadata["order"] == "7"


@pytest.mark.parametrize(
    ("stored_first", "stored_last", "query"),
    [
        ("Flann", "O'Brien", "OBrien"),
        ("Flann", "O'Brien", "o'brien flann"),
        ("Flann", "OBrien", "O'Brien"),
        ("Jean-Luc", "Picard", "jeanluc"),
        ("Jean-Luc", "Picard", "jean luc picard"),
        ("Jean Luc", "Picard", "Jean-Luc"),
    ],
)
def test_search_ignores_punctuation_inside_names(
    sites, stored_first, stored_last, query
):
    """A name is found whether or not it was stored or typed with punctuation"""
    _person(
        sites[1],
        title=f"{stored_first} {stored_last}",
        first_name=stored_first,
        last_name=stored_last,
    )
    _person(
        sites[1],
        text_id="22222222-2222-2222-2222-222222222222",
        title="Grace Hopper",
        first_name="Grace",
        last_name="Hopper",
    )
    results = search_shared_content(sites[0], PERSON_TYPE, query)
    assert [result["text_id"] for result in results] == [PERSON_ID]


def test_published_only_leaves_out_sites_that_were_unpublished(
    sites, starter, drf_client, global_admin_user
):
    """A site that was published and then unpublished is not searched or copied"""
    unpublished = WebsiteFactory.create(starter=starter, unpublished=True)
    assert unpublished.publish_date is not None
    _person(unpublished)
    assert search_shared_content(sites[0], PERSON_TYPE, "lovelace") == []
    drf_client.force_login(global_admin_user)
    base = reverse(
        "websites_content_api-list", kwargs={"parent_lookup_website": sites[0].name}
    )
    resp = drf_client.post(
        f"{base}copy_shared/",
        {"type": PERSON_TYPE, "text_id": PERSON_ID},
        format="json",
    )
    assert resp.status_code == 400


def test_create_cannot_reuse_a_text_id_from_another_site(
    sites, drf_client, global_admin_user, mocker
):
    """Typing in new content under an id another site holds is refused"""
    mocker.patch("websites.serializers.update_website_backend")
    _person(sites[1])
    drf_client.force_login(global_admin_user)
    base = reverse(
        "websites_content_api-list", kwargs={"parent_lookup_website": sites[0].name}
    )
    payload = {
        "type": PERSON_TYPE,
        "title": "Someone Else",
        "metadata": {"first_name": "Someone", "last_name": "Else"},
    }
    resp = drf_client.post(base, {**payload, "text_id": PERSON_ID}, format="json")
    assert resp.status_code == 400
    assert "text_id" in resp.data
    assert not WebsiteContent.objects.filter(website=sites[0]).exists()

    resp = drf_client.post(base, payload, format="json")
    assert resp.status_code == 201
    assert resp.data["text_id"] != PERSON_ID


def test_lock_takes_copies_then_sites(sites):
    """An edit locks every copy and then every site that holds one"""
    first = _person(sites[0])
    _person(sites[1])
    with CaptureQueriesContext(connection) as queries:
        assert lock_shared_copies(first) is True
    locking = [
        query["sql"] for query in queries.captured_queries if " FOR " in query["sql"]
    ]
    assert len(locking) == 2
    assert 'FROM "websites_websitecontent"' in locking[0]
    assert 'FROM "websites_website"' in locking[1]
    assert "FOR NO KEY UPDATE" in locking[1]
    assert "ORDER BY" in locking[0]
    assert "ORDER BY" in locking[1]
    # The lock on the thing itself comes before any row is read, so a copy
    # being added at the same moment is finished and seen.
    assert "pg_advisory_xact_lock" in queries.captured_queries[0]["sql"]


def test_lock_key_is_stable_and_fits_a_postgres_integer(mocker):
    """The same thing always gives the same key, and different things differ"""
    cursor = mocker.patch(
        "websites.shared_content.connection"
    ).cursor.return_value.__enter__.return_value
    lock_shared_key(PERSON_TYPE, PERSON_ID)
    lock_shared_key(PERSON_TYPE, PERSON_ID)
    lock_shared_key(PERSON_TYPE, "22222222-2222-2222-2222-222222222222")
    keys = [call.args[1][1] for call in cursor.execute.call_args_list]
    assert keys[0] == keys[1]
    assert keys[0] != keys[2]
    assert all(-(2**31) <= key < 2**31 for key in keys)


def test_create_takes_the_lock_before_checking_the_text_id(
    sites, drf_client, global_admin_user, mocker
):
    """Two sites cannot both pass the check for the same id at once"""
    mocker.patch("websites.serializers.update_website_backend")
    drf_client.force_login(global_admin_user)
    with CaptureQueriesContext(connection) as queries:
        resp = drf_client.post(
            reverse(
                "websites_content_api-list",
                kwargs={"parent_lookup_website": sites[0].name},
            ),
            {"type": PERSON_TYPE, "title": "Someone", "text_id": PERSON_ID},
            format="json",
        )
    assert resp.status_code == 201
    statements = [query["sql"] for query in queries.captured_queries]
    lock = next(i for i, sql in enumerate(statements) if "pg_advisory_xact_lock" in sql)
    insert = next(
        i
        for i, sql in enumerate(statements)
        if sql.startswith('INSERT INTO "websites_websitecontent"')
    )
    assert lock < insert


def _edit(drf_client, website, data):
    return drf_client.patch(
        reverse(
            "websites_content_api-detail",
            kwargs={"parent_lookup_website": website.name, "text_id": PERSON_ID},
        ),
        data=data,
        format="json",
    )


def test_edit_from_a_stale_form_is_refused(
    sites, drf_client, global_admin_user, mocker
):
    """A form opened before another site's edit cannot put old values back"""
    mocker.patch("websites.shared_content.update_website_backend")
    mocker.patch("websites.serializers.update_website_backend")
    _person(sites[0])
    _person(sites[1])
    drf_client.force_login(global_admin_user)
    loaded = drf_client.get(
        reverse(
            "websites_content_api-detail",
            kwargs={"parent_lookup_website": sites[0].name, "text_id": PERSON_ID},
        )
    ).data["updated_on"]

    # Someone corrects the name from the other site.
    assert _edit(drf_client, sites[1], {"title": "Ada Lovelace"}).status_code == 200

    resp = _edit(
        drf_client, sites[0], {"title": "Prof. Ada B. Lovelace", "updated_on": loaded}
    )
    assert resp.status_code == 400
    assert "Reload" in str(resp.data)
    for site in sites[:2]:
        assert (
            WebsiteContent.objects.get(website=site, text_id=PERSON_ID).title
            == "Ada Lovelace"
        )


def test_edit_from_a_current_form_is_saved(
    sites, drf_client, global_admin_user, mocker
):
    """Saving twice in a row works, using the version each save returns"""
    mocker.patch("websites.shared_content.update_website_backend")
    mocker.patch("websites.serializers.update_website_backend")
    _person(sites[0])
    drf_client.force_login(global_admin_user)
    first = _edit(drf_client, sites[0], {"title": "One"})
    second = _edit(
        drf_client, sites[0], {"title": "Two", "updated_on": first.data["updated_on"]}
    )
    assert second.status_code == 200
    third = _edit(
        drf_client,
        sites[0],
        {"title": "Three", "updated_on": second.data["updated_on"]},
    )
    assert third.status_code == 200
    assert WebsiteContent.objects.get(website=sites[0]).title == "Three"


def test_copy_related_content_leaves_an_id_used_by_other_content(sites):
    """An id the site already uses for another type is reported, not reused"""
    source = WebsiteFactory.create(name="people-source", published=True)
    _person(source)
    other = WebsiteContentFactory.create(
        website=sites[0], type="page", text_id=PERSON_ID, title="A page"
    )
    WebsiteContentFactory.create(
        website=sites[0],
        type="sitemetadata",
        metadata={"people": {"content": [PERSON_ID], "website": source.name}},
    )
    call_command(
        "copy_related_content_into_sites",
        "--field",
        "people",
        "--type",
        PERSON_TYPE,
        "--source",
        source.name,
        "--filter",
        sites[0].name,
    )
    other.refresh_from_db()
    assert (other.type, other.title) == ("page", "A page")
    assert not WebsiteContent.objects.filter(
        website=sites[0], type=PERSON_TYPE
    ).exists()


def test_queueing_a_sync_carries_on_after_a_failure(
    sites, mocker, django_capture_on_commit_callbacks
):
    """One site that cannot be queued does not stop the others"""
    mock_sync = mocker.patch(
        "websites.shared_content.update_website_backend",
        side_effect=[RuntimeError("broker down"), None],
    )
    with django_capture_on_commit_callbacks(execute=True):
        queue_backend_sync(sites[:2])
    assert mock_sync.call_count == 2


def test_copy_related_content_uses_current_values_and_no_local_fields(sites):
    """A new copy takes what other sites have now, minus their own fields"""
    source = WebsiteFactory.create(name="people-source", published=True)
    _person(source, order="9", first_name="Ada")
    _person(sites[1], title="Ada Lovelace", order="4", first_name="Augusta")
    for site in (sites[0], sites[2]):
        WebsiteContentFactory.create(
            website=site,
            type="sitemetadata",
            metadata={"people": {"content": [PERSON_ID], "website": source.name}},
        )
    args = ["--field", "people", "--type", PERSON_TYPE, "--source", source.name]
    with CaptureQueriesContext(connection) as queries:
        call_command(
            "copy_related_content_into_sites",
            *args,
            "--order-field",
            "order",
            "--filter",
            sites[0].name,
        )
    call_command("copy_related_content_into_sites", *args, "--filter", sites[2].name)

    copy = WebsiteContent.objects.get(website=sites[0], text_id=PERSON_ID)
    # Edited on another site since the source was written, so that wins.
    assert copy.title == "Ada Lovelace"
    assert copy.metadata["first_name"] == "Augusta"
    assert copy.metadata["order"] == "1"
    # With no order asked for, no other site's order is taken either.
    unordered = WebsiteContent.objects.get(website=sites[2], text_id=PERSON_ID)
    assert "order" not in unordered.metadata

    statements = [query["sql"] for query in queries.captured_queries]
    lock = next(i for i, sql in enumerate(statements) if "pg_advisory_xact_lock" in sql)
    insert = next(
        i
        for i, sql in enumerate(statements)
        if sql.startswith('INSERT INTO "websites_websitecontent"')
    )
    assert lock < insert


def test_copy_related_content_refreshes_a_restored_copy(sites):
    """A copy removed here and edited elsewhere comes back with the edit"""
    source = WebsiteFactory.create(name="people-source", published=True)
    editor = UserFactory.create()
    _person(source)
    removed = _person(sites[0], order="7")
    removed.delete()
    edited = _person(sites[1], title="Ada Lovelace", order="2")
    edited.updated_by = editor
    edited.save()
    WebsiteContentFactory.create(
        website=sites[0],
        type="sitemetadata",
        metadata={"people": {"content": [PERSON_ID], "website": source.name}},
    )
    call_command(
        "copy_related_content_into_sites",
        "--field",
        "people",
        "--type",
        PERSON_TYPE,
        "--source",
        source.name,
        "--order-field",
        "order",
        "--filter",
        sites[0].name,
    )
    restored = WebsiteContent.objects.get(website=sites[0], text_id=PERSON_ID)
    assert restored.pk == removed.pk
    assert restored.title == "Ada Lovelace"
    assert restored.metadata["order"] == "7"
    assert restored.updated_by == editor


@pytest.mark.parametrize(
    ("content_type", "in_transaction"), [(PERSON_TYPE, True), ("page", False)]
)
def test_only_shared_content_is_saved_in_a_transaction(  # noqa: PLR0913, PLR0917
    sites, drf_client, global_admin_user, mocker, content_type, in_transaction
):
    """
    Content that is not shared is saved outside a transaction, on create and edit

    What a save sets off (a task, a call to another service) then sees the
    saved row, and its failure does not undo the edit.
    """
    mocker.patch("websites.shared_content.update_website_backend")
    mocker.patch("websites.serializers.update_website_backend")
    # The test itself runs in a transaction, so one opened by the save shows
    # up as a savepoint inside it.
    outside = len(connection.savepoint_ids)
    seen = []

    def record(**kwargs):
        seen.append(len(connection.savepoint_ids) > outside)

    post_save.connect(record, sender=WebsiteContent)
    drf_client.force_login(global_admin_user)
    try:
        resp = drf_client.post(
            reverse(
                "websites_content_api-list",
                kwargs={"parent_lookup_website": sites[0].name},
            ),
            data={"type": content_type, "title": "New", "metadata": {}},
            format="json",
        )
        assert resp.status_code == 201
        resp = drf_client.patch(
            reverse(
                "websites_content_api-detail",
                kwargs={
                    "parent_lookup_website": sites[0].name,
                    "text_id": resp.data["text_id"],
                },
            ),
            data={"metadata": {"first_name": "Ada"}},
            format="json",
        )
        assert resp.status_code == 200
    finally:
        post_save.disconnect(record, sender=WebsiteContent)
    assert seen == [in_transaction, in_transaction]


def _people_backfill(source, website):
    call_command(
        "copy_related_content_into_sites",
        "--field",
        "people",
        "--type",
        PERSON_TYPE,
        "--source",
        source.name,
        "--order-field",
        "order",
        "--filter",
        website.name,
    )


def test_copy_related_content_keeps_a_site_change_made_during_the_run(sites, mocker):
    """A site that changes after the run began is not written back as it was"""
    source = WebsiteFactory.create(name="people-source", published=True)
    _person(source)
    WebsiteContentFactory.create(
        website=sites[0],
        type="sitemetadata",
        metadata={"people": {"content": [PERSON_ID], "website": source.name}},
    )

    def rename(**kwargs):
        Website.objects.filter(pk=sites[0].pk).update(title="Renamed")
        return _get_derived_website_content_data(**kwargs)

    mocker.patch(
        "websites.management.commands.copy_related_content_into_sites"
        "._get_derived_website_content_data",
        side_effect=rename,
    )
    _people_backfill(source, sites[0])
    assert WebsiteContent.objects.filter(website=sites[0], type=PERSON_TYPE).exists()
    sites[0].refresh_from_db()
    assert sites[0].title == "Renamed"
    assert sites[0].has_unpublished_live


def test_copy_related_content_takes_what_it_copied_out_of_the_list(sites):
    """
    The list keeps only what could not be copied, and stops counting as a
    reference to the copies on other sites
    """
    source = WebsiteFactory.create(name="people-source", published=True)
    _person(source)
    elsewhere = _person(sites[1])
    sitemetadata = WebsiteContentFactory.create(
        website=sites[0],
        type="sitemetadata",
        metadata={
            "people": {"content": [PERSON_ID, "missing"], "website": source.name}
        },
    )
    sitemetadata.referenced_by.set([elsewhere])

    _people_backfill(source, sites[0])
    sitemetadata.refresh_from_db()
    assert sitemetadata.metadata["people"] == {
        "content": ["missing"],
        "website": source.name,
    }
    assert not elsewhere.referencing_content.exists()

    # A copy removed afterwards is no longer referenced, so it stays removed.
    WebsiteContent.objects.get(website=sites[0], text_id=PERSON_ID).delete()
    _people_backfill(source, sites[0])
    assert not WebsiteContent.objects.filter(
        website=sites[0], type=PERSON_TYPE
    ).exists()
