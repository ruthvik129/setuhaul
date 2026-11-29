"""AWS Bedrock AgentCore Runtime entrypoint (design option a).

AgentCore hosts this thin forwarder. SQLite stays in ONE long-lived engine service (uvicorn setuhaul.server:app), so
the runtime holds no state and many runtime sessions cannot corrupt the database:

    driver app --{driver_token, text}--> AgentCore runtime (this file) --HTTP--> engine service /api/driver/message

The driver_token is the engine's own sh_session value; it is sent in the body of POST /api/agent/driver/message with
the service credential in the X-Service-Key header, so the engine still derives the driver identity from the session
(M1) and never trusts anything else in the payload. No cookies, no CSRF (not a browser). Not deployed in this build.

    SETUHAUL_ENGINE_URL   default http://127.0.0.1:8000
    SETUHAUL_SERVICE_KEY  must equal the engine's SETUHAUL_SERVICE_KEY (sent as X-Service-Key)
"""

from __future__ import annotations

import os
import uuid
from typing import Any

import httpx

ENGINE_URL = os.environ.get("SETUHAUL_ENGINE_URL", "http://127.0.0.1:8000").rstrip("/")
SERVICE_KEY = os.environ.get("SETUHAUL_SERVICE_KEY", "")
TIMEOUT = float(os.environ.get("SETUHAUL_ENGINE_TIMEOUT", "15"))


def forward(payload: dict[str, Any]) -> dict[str, Any]:
    token = payload.get("driver_token")
    text = (payload.get("text") or "").strip()
    if not token or not text:
        return {"error": "driver_token and text are required"}
    if not SERVICE_KEY:
        return {"error": "SETUHAUL_SERVICE_KEY is not configured"}
    body = {"driver_token": token, "text": text, "client_message_id": payload.get("client_message_id") or f"ac-{uuid.uuid4().hex[:12]}"}
    try:
        r = httpx.post(f"{ENGINE_URL}/api/agent/driver/message", json=body, headers={"X-Service-Key": SERVICE_KEY},
                       timeout=TIMEOUT)
    except httpx.HTTPError as exc:
        return {"error": f"engine unreachable: {type(exc).__name__}"}
    if r.status_code != 200:
        return {"error": r.json().get("detail", "engine error") if r.headers.get("content-type", "").startswith(
            "application/json") else "engine error", "status": r.status_code}
    return r.json()


try:  # the SDK is only needed inside AgentCore; local runs and tests work without it
    from bedrock_agentcore.runtime import BedrockAgentCoreApp
except ImportError:
    BedrockAgentCoreApp = None  # type: ignore[assignment,misc]

if BedrockAgentCoreApp is not None:
    app = BedrockAgentCoreApp()

    @app.entrypoint
    def invoke(payload: dict[str, Any]) -> dict[str, Any]:
        return forward(payload)

if __name__ == "__main__":
    if BedrockAgentCoreApp is None:
        raise SystemExit("bedrock-agentcore is not installed: pip install bedrock-agentcore")
    app.run()
