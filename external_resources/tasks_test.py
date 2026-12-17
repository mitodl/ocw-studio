"""Tests for External Resources Tasks"""

from datetime import timedelta
from typing import TYPE_CHECKING, Literal
from unittest.mock import Mock

import pytest
from celery.exceptions import Retry
from django.db.models.signals import post_save
from django.utils import timezone
from factory.django import mute_signals
from requests.exceptions import ConnectTimeout, HTTPError, ReadTimeout
from rest_framework.status import (
    HTTP_200_OK,
    HTTP_204_NO_CONTENT,
    HTTP_400_BAD_REQUEST,
    HTTP_401_UNAUTHORIZED,
    HTTP_403_FORBIDDEN,
    HTTP_404_NOT_FOUND,
)

from external_resources.constants import (
    HTTP_TOO_MANY_REQUESTS,
    METADATA_URL_STATUS_CODE,
    WAYBACK_ERROR_STATUS,
    WAYBACK_PENDING_STATUS,
    WAYBACK_SUCCESS_STATUS,
)
from external_resources.exceptions import CheckFailedError
from external_resources.factories import ExternalResourceStateFactory
from external_resources.models import ExternalResourceState
from external_resources.tasks import (
    check_external_resources,
    check_external_resources_for_breakages,
    submit_url_to_wayback_task,
    submit_website_resources_to_wayback_task,
    update_wayback_jobs_status_batch,
)
from websites.constants import (
    BATCH_SIZE_EXTERNAL_RESOURCE_STATUS_CHECK,
    CONTENT_TYPE_EXTERNAL_RESOURCE,
    CONTENT_TYPE_PAGE,
)
from websites.factories import WebsiteContentFactory, WebsiteFactory
from websites.models import Website

if TYPE_CHECKING:
    from types import SimpleNamespace


@pytest.mark.parametrize("website_content_subset", [10, 110])
def test_check_external_resources_for_breakages_valid(
    mocker,
    mocked_celery: SimpleNamespace,
    website_content_subset: Literal[10, 110],
):
    """Test for external Resource Task"""
    mock_filter = mocker.patch("websites.models.WebsiteContent.objects.filter")
    mock_filter.return_value.values_list.return_value = list(
        range(website_content_subset)
    )

    mock_batch = mocker.patch("external_resources.tasks.check_external_resources.s")

    with pytest.raises(TabError):
        check_external_resources_for_breakages.delay()
    mock_filter.assert_called_once_with(type=CONTENT_TYPE_EXTERNAL_RESOURCE)
    assert (
        mock_batch.call_count
        == website_content_subset // BATCH_SIZE_EXTERNAL_RESOURCE_STATUS_CHECK
        + (
            1
            if website_content_subset % BATCH_SIZE_EXTERNAL_RESOURCE_STATUS_CHECK
            else 0
        )
    )
    assert mocked_celery.group.call_count == 1
    assert mocked_celery.replace.call_count == 1


def test_check_external_resources_for_breakages_zero_websites(
    mocker, mocked_celery: SimpleNamespace
):
    """Test for external Resource Task"""
    mock_filter = mocker.patch("websites.models.WebsiteContent.objects.filter")
    mock_filter.return_value.values_list.return_value = []

    mock_batch = mocker.patch("external_resources.tasks.check_external_resources.s")

    check_external_resources_for_breakages.delay()
    assert mock_batch.call_count == 0
    assert mocked_celery.group.call_count == 0
    assert mocked_celery.replace.call_count == 0


@pytest.mark.django_db
@pytest.mark.parametrize(
    (
        "url_status",
        "url_status_code",
        "expected_status",
    ),
    [
        (False, HTTP_200_OK, ExternalResourceState.Status.VALID),
        (True, HTTP_400_BAD_REQUEST, ExternalResourceState.Status.BROKEN),
        (True, HTTP_401_UNAUTHORIZED, ExternalResourceState.Status.UNCHECKED),
        (True, HTTP_403_FORBIDDEN, ExternalResourceState.Status.UNCHECKED),
        (True, HTTP_404_NOT_FOUND, ExternalResourceState.Status.BROKEN),
    ],
)
def test_check_external_resources(
    mocker,
    url_status,
    url_status_code,
    expected_status,
):
    """Create test data"""
    external_resource_state = ExternalResourceStateFactory()

    mocker.patch(
        "external_resources.tasks.api.is_external_url_broken",
        return_value=(url_status, url_status_code),
    )
    mock_submit = mocker.patch(
        "external_resources.tasks.submit_url_to_wayback_task.delay"
    )

    # Run the task
    check_external_resources.delay((external_resource_state.content.id,))

    updated_state = ExternalResourceState.objects.get(id=external_resource_state.id)

    assert updated_state.last_checked is not None
    assert updated_state.status == expected_status
    assert updated_state.external_url_response_code == url_status_code
    assert updated_state.content.metadata["status"] == expected_status
    assert updated_state.content.metadata[METADATA_URL_STATUS_CODE] == url_status_code
    # Only valid urls are archived
    if expected_status == ExternalResourceState.Status.VALID:
        mock_submit.assert_called_once_with(updated_state.content.id)
    else:
        mock_submit.assert_not_called()


def _published_resource_state(metadata):
    with mute_signals(post_save):
        state = ExternalResourceStateFactory(
            content__type=CONTENT_TYPE_EXTERNAL_RESOURCE,
            content__metadata=metadata,
            status=ExternalResourceState.Status.UNCHECKED,
            external_url_response_code=None,
            last_checked=None,
        )
    Website.objects.filter(pk=state.content.website_id).update(
        has_unpublished_live=False, has_unpublished_draft=False
    )
    return state


@pytest.mark.django_db
@pytest.mark.parametrize(
    ("previous_status", "previous_code", "changed"),
    [
        (ExternalResourceState.Status.VALID, HTTP_200_OK, False),
        (ExternalResourceState.Status.UNCHECKED, HTTP_200_OK, True),
        (ExternalResourceState.Status.VALID, HTTP_204_NO_CONTENT, True),
        (ExternalResourceState.Status.BROKEN, HTTP_404_NOT_FOUND, True),
    ],
)
def test_check_external_resources_metadata(
    mocker, previous_status, previous_code, changed
):
    """Only changed link metadata should mark the site as unpublished."""
    state = _published_resource_state(
        {
            "external_url": "https://example.com",
            "status": previous_status,
            METADATA_URL_STATUS_CODE: previous_code,
        }
    )
    website = state.content.website
    mocker.patch(
        "external_resources.tasks.api.is_external_url_broken",
        return_value=(False, HTTP_200_OK),
    )
    mock_submit = mocker.patch(
        "external_resources.tasks.submit_url_to_wayback_task.delay"
    )

    check_external_resources.delay((state.content_id,))

    state.refresh_from_db()
    website.refresh_from_db()
    assert state.last_checked is not None
    assert state.status == ExternalResourceState.Status.VALID
    assert state.external_url_response_code == HTTP_200_OK
    assert state.content.metadata["status"] == ExternalResourceState.Status.VALID
    assert state.content.metadata[METADATA_URL_STATUS_CODE] == HTTP_200_OK
    mock_submit.assert_called_once_with(state.content_id)
    assert website.has_unpublished_live is changed
    assert website.has_unpublished_draft is changed


@pytest.mark.django_db
@pytest.mark.parametrize("metadata", [{"external_url": "https://example.com"}, None])
def test_check_external_resources_failed(mocker, metadata):
    """A failed check should update the state without marking the site as unpublished."""
    state = _published_resource_state(metadata)
    website = state.content.website

    mocker.patch(
        "external_resources.tasks.api.is_external_url_broken",
        side_effect=CheckFailedError,
    )
    mock_submit = mocker.patch(
        "external_resources.tasks.submit_url_to_wayback_task.delay"
    )

    check_external_resources.delay((state.content_id,))

    state.refresh_from_db()
    website.refresh_from_db()
    assert state.status == ExternalResourceState.Status.CHECK_FAILED
    assert state.last_checked is not None
    mock_submit.assert_not_called()
    assert not website.has_unpublished_live
    assert not website.has_unpublished_draft


@pytest.mark.django_db
def test_check_external_resources_without_state(mocker):
    """Test that a resource without a state gets one when it is checked"""
    with mute_signals(post_save):
        resource = WebsiteContentFactory.create(
            type=CONTENT_TYPE_EXTERNAL_RESOURCE,
            metadata={"external_url": "http://example.com"},
        )
    mocker.patch(
        "external_resources.tasks.api.is_external_url_broken",
        return_value=(True, HTTP_404_NOT_FOUND),
    )

    check_external_resources.delay((resource.id,))

    state = ExternalResourceState.objects.get(content=resource)
    assert state.status == ExternalResourceState.Status.BROKEN
    assert state.external_url_response_code == HTTP_404_NOT_FOUND
    assert state.last_checked is not None


@pytest.mark.django_db
def test_submit_url_to_wayback_task_success(mocker):
    """
    Test that submit_url_to_wayback_task successfully submits a URL to the Wayback Machine
    and updates the ExternalResourceState accordingly.
    """
    mocker.patch("external_resources.tasks.settings.ENABLE_WAYBACK_TASKS", new=True)

    external_resource_state = ExternalResourceStateFactory()
    resource = external_resource_state.content

    external_url = "http://example.com"
    resource.metadata["external_url"] = external_url
    resource.save()

    fake_job_id = "job_12345"
    mock_submit = mocker.patch(
        "external_resources.tasks.api.submit_url_to_wayback",
        return_value={"job_id": fake_job_id},
    )

    # Run the task synchronously
    submit_url_to_wayback_task.run(resource.id)

    mock_submit.assert_called_once_with(external_url)

    updated_state = ExternalResourceState.objects.get(id=external_resource_state.id)
    # Check that the state was updated correctly
    assert updated_state.wayback_status == WAYBACK_PENDING_STATUS
    assert updated_state.wayback_job_id == fake_job_id
    assert updated_state.wayback_http_status is None


@pytest.mark.django_db
def test_submit_url_to_wayback_task_skipped_due_to_recent_submission(mocker, settings):
    """
    Test that submit_url_to_wayback_task skips submission when the URL was recently submitted.
    """
    mocker.patch("external_resources.tasks.settings.ENABLE_WAYBACK_TASKS", new=True)

    settings.WAYBACK_SUBMISSION_INTERVAL_DAYS = 7

    # Create an ExternalResourceState with a recent wayback_last_successful_submission
    recent_submission_time = timezone.now() - timedelta(days=1)  # 1 day ago
    external_resource_state = ExternalResourceStateFactory(
        wayback_last_successful_submission=recent_submission_time,
    )
    resource = external_resource_state.content
    external_url = "http://example.com"
    resource.metadata["external_url"] = external_url
    resource.save()

    mock_submit = mocker.patch("external_resources.tasks.api.submit_url_to_wayback")

    # Mock the logger to capture log messages
    mock_log = mocker.patch("external_resources.tasks.log")

    # Run the task synchronously
    submit_url_to_wayback_task.run(resource.id)

    mock_submit.assert_not_called()

    # Check that a log message was made about skipping submission
    mock_log.info.assert_called_once()
    log_call_args = mock_log.info.call_args[0]
    assert "Skipping submission for resource" in log_call_args[0]

    updated_state = ExternalResourceState.objects.get(id=external_resource_state.id)
    # wayback_status and wayback_job_id should remain unchanged
    assert updated_state.wayback_status == external_resource_state.wayback_status
    assert updated_state.wayback_job_id == external_resource_state.wayback_job_id


@pytest.mark.django_db
def test_submit_url_to_wayback_task_http_error_429(mocker):
    """
    Test that submit_url_to_wayback_task retries on HTTPError 429 (Too Many Requests).
    """
    mocker.patch("external_resources.tasks.settings.ENABLE_WAYBACK_TASKS", new=True)

    external_resource_state = ExternalResourceStateFactory()
    resource = external_resource_state.content
    external_url = "http://example.com"
    resource.metadata["external_url"] = external_url
    resource.save()

    mock_response = Mock()
    mock_response.status_code = HTTP_TOO_MANY_REQUESTS
    http_error_429 = HTTPError(response=mock_response)

    mock_submit = mocker.patch(
        "external_resources.tasks.api.submit_url_to_wayback",
        side_effect=http_error_429,
    )

    mock_retry = mocker.patch.object(
        submit_url_to_wayback_task, "retry", side_effect=Retry()
    )

    # Run the task synchronously and expect a Retry exception
    with pytest.raises(Retry):
        submit_url_to_wayback_task.run(resource.id)

    # Check that api.submit_url_to_wayback was called
    mock_submit.assert_called_once_with(external_url)

    # Check that self.retry was called with countdown=30
    mock_retry.assert_called_once_with(exc=http_error_429, countdown=30)


@pytest.mark.django_db
@pytest.mark.parametrize(
    ("wayback_enabled", "external_url"),
    [(False, "http://example.com"), (True, "")],
)
def test_submit_url_to_wayback_task_not_submitted(
    mocker, wayback_enabled, external_url
):
    """
    Test that nothing is submitted when Wayback Machine tasks are disabled
    or the resource has no external url.
    """
    mocker.patch(
        "external_resources.tasks.settings.ENABLE_WAYBACK_TASKS", new=wayback_enabled
    )
    external_resource_state = ExternalResourceStateFactory()
    resource = external_resource_state.content
    resource.metadata["external_url"] = external_url
    resource.save()
    mock_submit = mocker.patch("external_resources.tasks.api.submit_url_to_wayback")

    submit_url_to_wayback_task.run(resource.id)

    mock_submit.assert_not_called()


@pytest.mark.django_db
@pytest.mark.parametrize(
    ("days_since_submission", "ignore_last_submission"),
    [(8, None), (1, True)],
)
def test_submit_url_to_wayback_task_resubmitted(
    mocker, settings, days_since_submission, ignore_last_submission
):
    """
    Test that a url is submitted again once the submission interval has passed,
    or before that when the last submission is ignored.
    """
    mocker.patch("external_resources.tasks.settings.ENABLE_WAYBACK_TASKS", new=True)
    settings.WAYBACK_SUBMISSION_INTERVAL_DAYS = 7
    external_resource_state = ExternalResourceStateFactory(
        wayback_last_successful_submission=timezone.now()
        - timedelta(days=days_since_submission),
    )
    resource = external_resource_state.content
    resource.metadata["external_url"] = "http://example.com"
    resource.save()
    mock_submit = mocker.patch(
        "external_resources.tasks.api.submit_url_to_wayback",
        return_value={"job_id": "job_12345"},
    )

    submit_url_to_wayback_task.run(resource.id, ignore_last_submission)

    mock_submit.assert_called_once_with("http://example.com")
    external_resource_state.refresh_from_db()
    assert external_resource_state.wayback_status == WAYBACK_PENDING_STATUS
    assert external_resource_state.wayback_job_id == "job_12345"


@pytest.mark.django_db
def test_submit_url_to_wayback_task_no_job_id(mocker):
    """
    Test that a Wayback Machine response without a job id marks the submission
    as failed and keeps the extended status.
    """
    mocker.patch("external_resources.tasks.settings.ENABLE_WAYBACK_TASKS", new=True)
    external_resource_state = ExternalResourceStateFactory()
    resource = external_resource_state.content
    resource.metadata["external_url"] = "http://example.com"
    resource.save()
    mocker.patch(
        "external_resources.tasks.api.submit_url_to_wayback",
        return_value={
            "status": "error",
            "status_ext": "error:too-many-daily-captures",
        },
    )

    submit_url_to_wayback_task.run(resource.id)

    external_resource_state.refresh_from_db()
    assert external_resource_state.wayback_status == WAYBACK_ERROR_STATUS
    assert external_resource_state.wayback_status_ext == "error:too-many-daily-captures"
    assert external_resource_state.wayback_http_status is None


@pytest.mark.django_db
def test_submit_url_to_wayback_task_connect_timeout(mocker):
    """
    Test that a connection timeout marks the submission as failed without a retry.
    """
    mocker.patch("external_resources.tasks.settings.ENABLE_WAYBACK_TASKS", new=True)
    external_resource_state = ExternalResourceStateFactory()
    resource = external_resource_state.content
    resource.metadata["external_url"] = "http://example.com"
    resource.save()
    mocker.patch(
        "external_resources.tasks.api.submit_url_to_wayback",
        side_effect=ConnectTimeout,
    )
    mock_retry = mocker.patch.object(submit_url_to_wayback_task, "retry")

    submit_url_to_wayback_task.run(resource.id)

    mock_retry.assert_not_called()
    external_resource_state.refresh_from_db()
    assert external_resource_state.wayback_status == WAYBACK_ERROR_STATUS
    assert external_resource_state.wayback_status_ext == "error:connect-timeout"


@pytest.mark.django_db
def test_submit_url_to_wayback_task_error_retry(mocker):
    """
    Test that other errors mark the submission as failed and retry the task.
    """
    mocker.patch("external_resources.tasks.settings.ENABLE_WAYBACK_TASKS", new=True)
    external_resource_state = ExternalResourceStateFactory()
    resource = external_resource_state.content
    resource.metadata["external_url"] = "http://example.com"
    resource.save()
    error = ReadTimeout()
    mocker.patch(
        "external_resources.tasks.api.submit_url_to_wayback",
        side_effect=error,
    )
    mock_retry = mocker.patch.object(
        submit_url_to_wayback_task, "retry", side_effect=Retry()
    )

    with pytest.raises(Retry):
        submit_url_to_wayback_task.run(resource.id)

    mock_retry.assert_called_once_with(exc=error)
    external_resource_state.refresh_from_db()
    assert external_resource_state.wayback_status == WAYBACK_ERROR_STATUS


@pytest.mark.django_db
def test_submit_website_resources_to_wayback_task(mocker, mocked_celery):
    """
    Test that every external resource of a website is submitted
    to the Wayback Machine.
    """
    website = WebsiteFactory.create()
    resources = WebsiteContentFactory.create_batch(
        2, website=website, type=CONTENT_TYPE_EXTERNAL_RESOURCE
    )
    WebsiteContentFactory.create(website=website, type=CONTENT_TYPE_PAGE)
    WebsiteContentFactory.create(type=CONTENT_TYPE_EXTERNAL_RESOURCE)
    mocker.patch("external_resources.tasks.settings.ENABLE_WAYBACK_TASKS", new=True)
    mock_submit = mocker.patch("external_resources.tasks.submit_url_to_wayback_task.s")

    with pytest.raises(mocked_celery.replace_exception_class):
        submit_website_resources_to_wayback_task.delay(
            website.name, ignore_last_submission=True
        )

    assert sorted(call.args for call in mock_submit.call_args_list) == sorted(
        (resource.id, True) for resource in resources
    )
    mocked_celery.group.assert_called_once_with([mock_submit.return_value] * 2)


@pytest.mark.django_db
def test_update_wayback_jobs_status_batch_success(mocker):
    """
    Test that update_wayback_jobs_status_batch updates statuses of pending jobs successfully.
    """
    mocker.patch("external_resources.tasks.settings.ENABLE_WAYBACK_TASKS", new=True)

    # Create ExternalResourceState objects with pending Wayback Machine jobs
    state1 = ExternalResourceStateFactory(
        wayback_job_id="job_1",
        wayback_status=WAYBACK_PENDING_STATUS,
    )
    state2 = ExternalResourceStateFactory(
        wayback_job_id="job_2",
        wayback_status=WAYBACK_PENDING_STATUS,
    )
    state3 = ExternalResourceStateFactory(
        wayback_job_id="job_3",
        wayback_status=WAYBACK_PENDING_STATUS,
    )

    # Mock api.check_wayback_jobs_status_batch to return fake results
    fake_results = [
        {
            "job_id": "job_1",
            "status": WAYBACK_SUCCESS_STATUS,
            "timestamp": "20230101000000",
            "original_url": "http://example.com/page1",
            "http_status": 200,
        },
        {
            "job_id": "job_2",
            "status": WAYBACK_ERROR_STATUS,
            "status_ext": "error:404",
            "http_status": 404,
        },
        {
            "job_id": "job_3",
            "status": WAYBACK_PENDING_STATUS,
        },
    ]
    mock_check = mocker.patch(
        "external_resources.tasks.api.check_wayback_jobs_status_batch",
        return_value=fake_results,
    )

    update_wayback_jobs_status_batch.run()

    # Check that api.check_wayback_jobs_status_batch was called with correct job_ids
    expected_job_ids = ["job_1", "job_2", "job_3"]
    mock_check.assert_called()
    call_args = mock_check.call_args[0][0]
    assert set(call_args) == set(expected_job_ids)

    # Fetch updated states
    updated_state1 = ExternalResourceState.objects.get(id=state1.id)
    updated_state2 = ExternalResourceState.objects.get(id=state2.id)
    updated_state3 = ExternalResourceState.objects.get(id=state3.id)

    # Verify that state1 was updated to success
    assert updated_state1.wayback_status == WAYBACK_SUCCESS_STATUS
    assert (
        updated_state1.wayback_url
        == "https://web.archive.org/web/20230101000000/http://example.com/page1"
    )
    assert updated_state1.wayback_last_successful_submission is not None
    assert updated_state1.content.metadata["wayback_url"] == updated_state1.wayback_url

    # Verify that state2 was updated to error
    assert updated_state2.wayback_status == WAYBACK_ERROR_STATUS
    assert updated_state2.wayback_status_ext == "error:404"
    assert updated_state2.wayback_http_status == 404
    assert "wayback_url" not in updated_state2.content.metadata

    # Verify that state3 is still pending
    assert updated_state3.wayback_status == WAYBACK_PENDING_STATUS


@pytest.mark.django_db
def test_update_wayback_jobs_status_batch_no_pending_jobs(mocker):
    """
    Test that update_wayback_jobs_status_batch handles no pending jobs gracefully.
    """
    mocker.patch("external_resources.tasks.settings.ENABLE_WAYBACK_TASKS", new=True)

    # Ensure there are no ExternalResourceState instances with wayback_status "pending"
    ExternalResourceState.objects.filter(wayback_status=WAYBACK_PENDING_STATUS).delete()

    mock_check = mocker.patch(
        "external_resources.tasks.api.check_wayback_jobs_status_batch"
    )
    mock_log = mocker.patch("external_resources.tasks.log")

    update_wayback_jobs_status_batch.run()
    mock_check.assert_not_called()
    mock_log.info.assert_called_once_with("No pending Wayback Machine jobs to update.")


@pytest.mark.django_db
def test_update_wayback_jobs_status_batch_unmatched_jobs(mocker):
    """
    Test that a job missing from the results stays pending and an unknown job id
    in the results is skipped.
    """
    mocker.patch("external_resources.tasks.settings.ENABLE_WAYBACK_TASKS", new=True)
    state = ExternalResourceStateFactory(
        wayback_job_id="job_1",
        wayback_status=WAYBACK_PENDING_STATUS,
    )
    mocker.patch(
        "external_resources.tasks.api.check_wayback_jobs_status_batch",
        return_value=[{"job_id": "job_unknown", "status": WAYBACK_SUCCESS_STATUS}],
    )

    update_wayback_jobs_status_batch.run()

    state.refresh_from_db()
    assert state.wayback_status == WAYBACK_PENDING_STATUS


@pytest.mark.django_db
def test_update_wayback_jobs_status_batch_job_ids(mocker):
    """
    Test that only the given job ids are checked.
    """
    mocker.patch("external_resources.tasks.settings.ENABLE_WAYBACK_TASKS", new=True)
    for job_id in ["job_1", "job_2"]:
        ExternalResourceStateFactory(
            wayback_job_id=job_id,
            wayback_status=WAYBACK_PENDING_STATUS,
        )
    mock_check = mocker.patch(
        "external_resources.tasks.api.check_wayback_jobs_status_batch",
        return_value=[],
    )

    update_wayback_jobs_status_batch.run(job_ids=["job_2"])

    mock_check.assert_called_once_with(["job_2"])


@pytest.mark.django_db
def test_update_wayback_jobs_status_batch_disabled(mocker):
    """
    Test that no jobs are checked when Wayback Machine tasks are disabled.
    """
    mocker.patch("external_resources.tasks.settings.ENABLE_WAYBACK_TASKS", new=False)
    ExternalResourceStateFactory(
        wayback_job_id="job_1",
        wayback_status=WAYBACK_PENDING_STATUS,
    )
    mock_check = mocker.patch(
        "external_resources.tasks.api.check_wayback_jobs_status_batch"
    )

    update_wayback_jobs_status_batch.run()

    mock_check.assert_not_called()


@pytest.mark.django_db
def test_update_wayback_jobs_status_batch_http_error_429(mocker):
    """
    Test that update_wayback_jobs_status_batch retries on HTTPError 429
    (Too Many Requests).
    """
    mocker.patch("external_resources.tasks.settings.ENABLE_WAYBACK_TASKS", new=True)
    ExternalResourceStateFactory(
        wayback_job_id="job_1",
        wayback_status=WAYBACK_PENDING_STATUS,
    )
    http_error_429 = HTTPError(response=Mock(status_code=HTTP_TOO_MANY_REQUESTS))
    mocker.patch(
        "external_resources.tasks.api.check_wayback_jobs_status_batch",
        side_effect=http_error_429,
    )
    mock_retry = mocker.patch.object(
        update_wayback_jobs_status_batch, "retry", side_effect=Retry()
    )

    with pytest.raises(Retry):
        update_wayback_jobs_status_batch.run()

    mock_retry.assert_called_once_with(exc=http_error_429, countdown=30)
