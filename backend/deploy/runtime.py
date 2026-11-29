"""AgentCore Runtime entrypoint for the DEMO deployment: the whole FastAPI app, agent and SQLite in one session.

AgentCore only exposes GET /ping and POST /invocations on 0.0.0.0:8080. /invocations carries one ordinary API request
in an envelope and runs it against setuhaul.server.app inside this process, so auth, CSRF and the booking engine are
unchanged. These two routes live on a separate outer app; the API app itself is not modified. Every caller must use the SAME runtimeSessionId (deploy/lambda_proxy.py does): another id is another
microVM with another database. The database lives in /tmp and is gone when the session ends.

    in:  {"method", "path", "query", "headers": {..}, "body_b64"}
    out: {"status", "headers": [[name, value], ..], "body_b64"}
"""

from __future__ import annotations

import base64
import os

import httpx
from fastapi import FastAPI, HTTPException
from pydantic import BaseModel

from setuhaul import server

METHODS = {"GET", "POST"}
# /api/events is an endless stream; one invocation is one request and one response, so the web app polls instead.
BLOCKED = {"/api/events"}


class Envelope(BaseModel):
    method: str
    path: str
    query: str = ""
    headers: dict[str, str] = {}
    body_b64: str = ""


# The outer app runs the API's own startup (database, ticker, model warm-up) and shutdown.
app = FastAPI(lifespan=lambda _: server.lifespan(server.app), docs_url=None, redoc_url=None, openapi_url=None)


@app.get("/ping")
def ping() -> dict[str, str]:
    return {"status": "Healthy"}


@app.post("/invocations")
async def invocations(env: Envelope) -> dict:
    method = env.method.upper()
    if method not in METHODS or not env.path.startswith("/api/") or ".." in env.path or "?" in env.path \
            or env.path.rstrip("/") in BLOCKED:
        raise HTTPException(400, "Unsupported request.")
    url = httpx.URL(scheme="http", host="app", path=env.path, query=env.query.encode())
    transport = httpx.ASGITransport(app=server.app, raise_app_exceptions=False)
    async with httpx.AsyncClient(transport=transport) as client:
        r = await client.request(method, url, headers=env.headers, content=base64.b64decode(env.body_b64))
    return {"status": r.status_code, "headers": [[k, v] for k, v in r.headers.multi_items()],
            "body_b64": base64.b64encode(r.content).decode()}


# Cloud defaults: only /tmp is meant for writing, and the browser always arrives over https. Applied when run, not on
# import, so tests and local imports keep their own settings (the server reads these lazily).
DEFAULTS = {"SETUHAUL_DB": "/tmp/setuhaul.db", "SETUHAUL_SIM_DB": "/tmp/sim.db",
            "SETUHAUL_TRACE_DIR": "/tmp/traces", "SETUHAUL_COOKIE_SECURE": "1"}


if __name__ == "__main__":
    import uvicorn

    for name, value in DEFAULTS.items():
        os.environ.setdefault(name, value)
    uvicorn.run(app, host="0.0.0.0", port=8080)
