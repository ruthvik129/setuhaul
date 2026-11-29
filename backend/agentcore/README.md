# AgentCore entrypoint

`app.py` is a Bedrock AgentCore Runtime entrypoint that forwards `{driver_token, text}` to the engine service over
HTTP (design option a: SQLite stays in one long-lived service). It is code-complete but not deployed or tested
against AWS in this build (no AWS credentials were available).

- The `bedrock_agentcore` import is guarded, so `python -c "import app"` works without the SDK.
- `driver_token` is the engine's `sh_session` value, sent in the body of `POST /api/agent/driver/message` together
  with the `X-Service-Key` header. The engine derives the driver from the token, so a caller cannot ask the agent
  to act for another driver. The route needs `SETUHAUL_SERVICE_KEY` on both sides (engine answers 503 when it is
  unset, 403 on a wrong key) and uses no cookies and no CSRF token. It shares the driver's per-minute rate limit.
- `forward()` returns the engine's TurnResult unchanged, or `{error, status?}` when the engine is unreachable.

## Build and run

    docker build -t setuhaul-agentcore backend/agentcore
    docker run -p 8080:8080 -e SETUHAUL_ENGINE_URL=http://host.docker.internal:8000 \
      -e SETUHAUL_SERVICE_KEY=<same value as the engine> setuhaul-agentcore

Deploy with the AgentCore starter toolkit (`agentcore configure --entrypoint app.py`, `agentcore launch`), and point
`SETUHAUL_ENGINE_URL` at the engine service. The engine must be reachable from the runtime and run as a single
process (one SQLite writer; WAL handles the reads).

## Invoke

    {"driver_token": "<sh_session cookie value>", "text": "I will be 1 hour late"}
