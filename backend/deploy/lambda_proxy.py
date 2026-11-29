"""Lambda behind a Function URL: turns a web /api/* request into one AgentCore invocation (see deploy/runtime.py).

Env: RUNTIME_ARN (required), PROXY_KEY (required; the web app sends it as x-setuhaul-proxy, so the public Function
URL cannot be used directly), SESSION_ID (optional, at least 33 characters, the ONE session everybody shares).
Handler: lambda_proxy.handler. Standard library and boto3 only.
"""

from __future__ import annotations

import base64
import hmac
import json
import os
import time

import boto3
from botocore.config import Config
from botocore.exceptions import ClientError

DEFAULT_SESSION_ID = "setuhaul-demo-shared-session-000001"
FORWARD = ("content-type", "cookie", "x-csrf-token", "origin")
_client = None


def client():
    global _client
    if _client is None:
        # No automatic retries: a repeated POST could repeat a booking action.
        _client = boto3.client("bedrock-agentcore",
                               config=Config(read_timeout=55, connect_timeout=5, retries={"total_max_attempts": 1}))
    return _client


def reply(status: int, detail: str) -> dict:
    return {"statusCode": status, "headers": {"content-type": "application/json"},
            "body": json.dumps({"detail": detail})}


def invoke(payload: bytes) -> dict:
    for attempt in range(4):
        try:
            res = client().invoke_agent_runtime(
                agentRuntimeArn=os.environ["RUNTIME_ARN"],
                runtimeSessionId=os.environ.get("SESSION_ID") or DEFAULT_SESSION_ID,
                contentType="application/json", accept="application/json", payload=payload)
            return json.loads(res["response"].read())
        except ClientError as exc:
            # Raised while the session is starting or stopping: the request did not run, so repeating it is safe.
            if exc.response["Error"]["Code"] != "RetryableConflictException" or attempt == 3:
                raise
            time.sleep(1 + attempt)
    raise AssertionError("unreachable")


def handler(event: dict, _context=None) -> dict:
    headers = {k.lower(): v for k, v in (event.get("headers") or {}).items()}
    key = os.environ.get("PROXY_KEY", "")
    if not key or not hmac.compare_digest(headers.get("x-setuhaul-proxy", "").encode(), key.encode()):
        return reply(403, "Forbidden.")
    forwarded = {k: headers[k] for k in FORWARD if k in headers}
    if event.get("cookies"):  # Function URLs move the Cookie header into this list
        forwarded["cookie"] = "; ".join(event["cookies"])
    body = event.get("body") or ""
    raw = base64.b64decode(body) if event.get("isBase64Encoded") else body.encode()
    envelope = {"method": event["requestContext"]["http"]["method"], "path": event["rawPath"],
                "query": event.get("rawQueryString", ""), "headers": forwarded,
                "body_b64": base64.b64encode(raw).decode()}
    try:
        out = invoke(json.dumps(envelope).encode())
        status = out["status"]
    except Exception as exc:
        print(f"[proxy] {type(exc).__name__}: {exc}", flush=True)
        return reply(502, "SetuHaul is starting or unavailable. Try again in a moment.")
    cookies = [v for k, v in out["headers"] if k.lower() == "set-cookie"]
    keep = {k: v for k, v in out["headers"] if k.lower() in ("content-type", "retry-after")}
    return {"statusCode": status, "headers": keep, "cookies": cookies,
            "body": out["body_b64"], "isBase64Encoded": True}
