"""Shared test setup.

Compile and other admin routes need DISHARI_ADMIN_KEY (or an officer key) in the X-Admin-Key header.
Authoring, approving and rejecting scheme revisions need an officer's own key from
DISHARI_OFFICER_KEYS: the officer's name comes from the key. Use officer_headers(name).
"""

import json

import pytest

TEST_ADMIN_KEY = "test-admin-key-not-a-secret"
ADMIN_HEADERS = {"X-Admin-Key": TEST_ADMIN_KEY}
OFFICER_KEYS = {
    "Officer A. Sen": "test-officer-key-sen-not-a-secret",
    "Officer R. Das": "test-officer-key-das-not-a-secret",
    "Synthetic Officer": "test-officer-key-synthetic-not-a-secret",
    "Another Officer": "test-officer-key-another-not-a-secret",
}


def officer_headers(name):
    """The X-Admin-Key header carrying this officer's own key."""
    return {"X-Admin-Key": OFFICER_KEYS[name]}


@pytest.fixture(autouse=True)
def admin_key(monkeypatch):
    """Every test runs with configured admin and officer keys; tests of the unset case delete them."""
    monkeypatch.setenv("DISHARI_ADMIN_KEY", TEST_ADMIN_KEY)
    monkeypatch.setenv("DISHARI_OFFICER_KEYS", json.dumps(OFFICER_KEYS))
    return TEST_ADMIN_KEY
