import httpx
import pytest
import urllib.request

from tokensafe_python.core.side_effects import (
    SideEffectBlockedError,
    guard_broker_publish,
    intercept_outbound_side_effects,
)


def test_httpx_fail_closed_and_record_stub():
    with intercept_outbound_side_effects({"mode": "fail_closed"}, sandbox_session="py-s1") as g:
        with pytest.raises(SideEffectBlockedError):
            httpx.Client().post("https://payments.example.com/charge")
    assert g.blocked is True
    assert g.captured[0]["action"] == "blocked"

    with intercept_outbound_side_effects({"mode": "record_stub"}) as g2:
        resp = httpx.Client().post("https://email.example.com/send")
        assert resp.status_code == 200
        assert resp.json() == {"oumv_stub": True}
    assert g2.captured[0]["action"] == "stubbed"


def test_urllib_guard_and_broker():
    with intercept_outbound_side_effects({"mode": "fail_closed"}) as g:
        with pytest.raises(SideEffectBlockedError):
            urllib.request.urlopen("https://external.example.com/hook")
        with pytest.raises(SideEffectBlockedError):
            guard_broker_publish("kafka", "orders.created")
    assert [c["kind"] for c in g.captured] == ["http", "broker"]


def test_allowlist_propagates_headers():
    seen = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["session"] = request.headers.get("X-OUMV-Sandbox-Session")
        seen["trace"] = request.headers.get("traceparent")
        return httpx.Response(200, json={"ok": True})

    transport = httpx.MockTransport(handler)
    with intercept_outbound_side_effects(
        {"mode": "fail_closed", "allowHosts": ["orders.internal"]},
        sandbox_session="sess-py",
        traceparent="00-aa-bb-01",
    ) as g:
        client = httpx.Client(transport=transport)
        resp = client.get("http://orders.internal/health")
        assert resp.status_code == 200
    assert seen == {"session": "sess-py", "trace": "00-aa-bb-01"}
    assert g.captured[0]["action"] == "allowed"
