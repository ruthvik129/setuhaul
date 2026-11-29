"""Demo deployment path: Function URL event -> lambda_proxy -> /invocations -> the real API. No AWS, no network."""

from __future__ import annotations

import base64
import io
import json
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

pytest.importorskip("boto3", reason="the proxy needs boto3 (preinstalled on Lambda)")

from deploy import lambda_proxy, runtime  # noqa: E402
from setuhaul import auth, db, sim  # noqa: E402

COORD = "9000020001"


@pytest.fixture
def call(tmp_path: Path, monkeypatch):
    monkeypatch.setenv("SETUHAUL_DB", str(tmp_path / "work.db"))
    monkeypatch.setenv("SETUHAUL_SIM_DB", str(tmp_path / "sim.db"))
    monkeypatch.setenv("SETUHAUL_COOKIE_SECURE", "1")
    monkeypatch.delenv("SETUHAUL_DEMO", raising=False)
    monkeypatch.setenv("PROXY_KEY", "test-proxy-key")
    monkeypatch.setenv("RUNTIME_ARN", "arn:test")
    db.fresh_from_seed(tmp_path / "work.db")
    auth.reset_limits()
    with TestClient(runtime.app) as http:
        class FakeAgentCore:
            def invoke_agent_runtime(self, **kw):
                assert len(kw["runtimeSessionId"]) >= 33
                r = http.post("/invocations", content=kw["payload"], headers={"content-type": "application/json"})
                assert r.status_code == 200, r.text
                return {"response": io.BytesIO(r.content)}

        monkeypatch.setattr(lambda_proxy, "_client", FakeAgentCore())

        def _call(method, path, body=None, cookies=(), headers=None, query="", key="test-proxy-key"):
            event = {"requestContext": {"http": {"method": method}}, "rawPath": path, "rawQueryString": query,
                     "headers": {"x-setuhaul-proxy": key, "content-type": "application/json", **(headers or {})},
                     "cookies": list(cookies), "body": json.dumps(body) if body is not None else ""}
            out = lambda_proxy.handler(event)
            text = out["body"]
            if out.get("isBase64Encoded"):
                text = base64.b64decode(text).decode()
            return out["statusCode"], json.loads(text), out.get("cookies", [])

        yield _call
    sim.end()


def test_sign_in_cookies_and_csrf_survive_the_two_hops(call):
    _, body, _ = call("POST", "/api/auth/otp/request", {"phone": COORD})
    status, me, set_cookies = call("POST", "/api/auth/otp/verify", {"phone": COORD, "code": body["demo_code"]})
    assert status == 200 and me["role"] == "coordinator"
    assert len(set_cookies) == 2 and all("Secure" in c for c in set_cookies)
    jar = [c.split(";")[0] for c in set_cookies]
    csrf = next(c.split("=", 1)[1] for c in jar if c.startswith("sh_csrf="))

    assert call("GET", "/api/coord/board", cookies=jar, query="sim=0")[0] == 200
    assert call("POST", "/api/coord/schedule/propose", cookies=jar)[0] == 403  # no CSRF header
    assert call("POST", "/api/coord/schedule/propose", cookies=jar, headers={"x-csrf-token": csrf})[0] == 200
    assert call("GET", "/api/auth/me")[0] == 401


def test_proxy_refuses_callers_without_the_key(call, monkeypatch):
    assert call("GET", "/api/health", key="wrong")[0] == 403
    monkeypatch.delenv("PROXY_KEY")
    assert call("GET", "/api/health", key="")[0] == 403


@pytest.mark.parametrize("path", ["/api/events", "/ping", "/invocations", "/api/../ping"])
def test_invocations_only_serves_request_response_api_routes(path):
    with TestClient(runtime.app) as http:
        assert http.post("/invocations", json={"method": "GET", "path": path}).status_code == 400
