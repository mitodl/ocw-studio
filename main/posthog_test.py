"""Tests for the PostHog client setup"""

import importlib

import pytest

from main import posthog as posthog_module


@pytest.fixture(autouse=True)
def _reload_posthog_module():
    """Rebuild the module after each test so it matches the real settings"""
    yield
    importlib.reload(posthog_module)


def test_client_skips_local_flag_evaluation(mocker):
    """The client must not start the local evaluation poller, there is no personal key"""
    mocker.patch("main.settings.POSTHOG_ENABLED", True)  # noqa: FBT003
    mocker.patch("main.settings.POSTHOG_PROJECT_API_KEY", "phc_test")
    mocker.patch("main.settings.POSTHOG_API_HOST", "https://posthog.example.com")
    client_cls = mocker.patch("posthog.Posthog")

    importlib.reload(posthog_module)

    client_cls.assert_called_once_with(
        "phc_test",
        host="https://posthog.example.com",
        enable_local_evaluation=False,
    )


def test_no_client_when_posthog_disabled(mocker):
    """No client is created when PostHog is turned off"""
    mocker.patch("main.settings.POSTHOG_ENABLED", False)  # noqa: FBT003
    client_cls = mocker.patch("posthog.Posthog")

    importlib.reload(posthog_module)

    client_cls.assert_not_called()
    assert posthog_module.posthog is None
    assert posthog_module.is_feature_enabled("any_flag") is False
