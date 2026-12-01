"""Shared pytest configuration for the Python runtime tests.

The in-process test clients address the app by a virtual host (``httpx`` uses
``http://test``, Starlette's ``TestClient`` ``http://testserver``). Neither is a
loopback name, so the DNS-rebinding Host check (``adapters/_origin.py``) would
refuse them while no auth token is configured. The suite allowlists exactly those
two hosts, the way a deployment allowlists its own name with
``OUMV_ALLOWED_HOSTS``; ``tests/test_origin.py`` clears it to test the gate.
"""

import pytest


@pytest.fixture(autouse=True)
def _allow_test_client_hosts(monkeypatch):
    monkeypatch.setenv("OUMV_ALLOWED_HOSTS", "test,testserver")
    monkeypatch.delenv("OUMV_ALLOWED_ORIGINS", raising=False)
