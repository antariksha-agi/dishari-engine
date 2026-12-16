"""Shared test setup: officer and compile routes need DISHARI_ADMIN_KEY and the X-Admin-Key header."""

import pytest

TEST_ADMIN_KEY = "test-admin-key-not-a-secret"
ADMIN_HEADERS = {"X-Admin-Key": TEST_ADMIN_KEY}


@pytest.fixture(autouse=True)
def admin_key(monkeypatch):
    """Every test runs with a configured key; tests of the unset case delete it themselves."""
    monkeypatch.setenv("DISHARI_ADMIN_KEY", TEST_ADMIN_KEY)
    return TEST_ADMIN_KEY
