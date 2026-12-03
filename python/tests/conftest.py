"""Shared pytest configuration for the Python runtime tests.

The in-process test clients address the app by a virtual host (``httpx`` uses
``http://test``, Starlette's ``TestClient`` ``http://testserver``). Neither is a
loopback name, so the DNS-rebinding Host check (``adapters/_origin.py``) would
refuse them while no auth token is configured. The suite allowlists exactly those
two hosts, the way a deployment allowlists its own name with
``OUMV_ALLOWED_HOSTS``; ``tests/test_origin.py`` clears it to test the gate.
"""

import os

import pytest


@pytest.fixture(autouse=True)
def _allow_test_client_hosts(monkeypatch):
    monkeypatch.setenv("OUMV_ALLOWED_HOSTS", "test,testserver")
    monkeypatch.delenv("OUMV_ALLOWED_ORIGINS", raising=False)


@pytest.fixture(autouse=True)
def _development_tier_for_mounts(monkeypatch):
    """The gate is fail-closed: an unset tier is production.

    The in-process suite mounts tokenless runtimes on purpose, so name the dev
    tier unless the test (or the manifest) already names one. A test that wants
    the unset case deletes it after this fixture, like test_deployment_gate.
    """
    for name in ("APP_ENV", "ENVIRONMENT", "FLASK_ENV", "DJANGO_ENV", "ENV"):
        if os.environ.get(name):
            return
    monkeypatch.setenv("APP_ENV", "development")


@pytest.fixture(autouse=True)
def _in_process_peer_opt_in(monkeypatch):
    """In-process test clients have no TCP peer (the peer is ``testclient``).

    The tokenless peer gate is fail-closed, so the suite opts in explicitly the
    way a host serving an in-process transport has to. ``test_deployment_gate``
    deletes the flag to assert the default refusal.
    """
    monkeypatch.setenv("TOKENSAFE_OUMV_IN_PROCESS", "1")
