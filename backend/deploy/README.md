# Serverless demo deployment (AgentCore)

    Browser -> Next.js (Amplify) --/api/*--> Lambda Function URL -> AgentCore Runtime: FastAPI + agent + SQLite

**Demo only.** Every request uses one AgentCore session, so everyone shares one database. It lives in `/tmp` and resets
to the seed whenever that session ends (idle timeout, 8 hour maximum lifetime, or replacement). No scaling. The screens
poll every 4 s instead of using the event stream.

Tested locally (packaged code, Lambda handler, Next production build). **Not yet run on AWS.** Console labels may
differ slightly. Use one region throughout (the steps assume `us-east-1`).

## 1. Build the ZIP

    cd backend
    .venv/bin/python deploy/build_runtime.py      # -> deploy/dist/setuhaul-runtime.zip

## 2. AgentCore Runtime

Console: Amazon Bedrock AgentCore -> Runtime -> Host agent -> direct code (ZIP) upload.

- ZIP: `deploy/dist/setuhaul-runtime.zip` (upload to a private S3 bucket first if asked)
- Python 3.12, entry point `runtime.py`, network mode Public, inbound auth IAM
- Idle session timeout **28800**, maximum lifetime **28800** (the default idle timeout, 15 minutes, resets the data)
- Environment: `OPENROUTER_API_KEY` (use a key with a spending limit). `SETUHAUL_ALLOWED_ORIGINS` comes in step 5.

Wait for READY and copy the runtime ARN.

## 3. Lambda proxy

- Create a function: Python 3.13, name `setuhaul-proxy`. Paste `deploy/lambda_proxy.py` into a file named
  `lambda_proxy.py`; set the handler to `lambda_proxy.handler`; timeout **60 s**.
- Environment: `RUNTIME_ARN` (from step 2) and `PROXY_KEY` (a long random string: `openssl rand -hex 32`).
- Add this to the function's role:

      {"Version": "2012-10-17", "Statement": [{"Effect": "Allow", "Action": "bedrock-agentcore:InvokeAgentRuntime",
        "Resource": ["<runtime ARN>", "<runtime ARN>/*"]}]}

- Configuration -> Function URL -> auth type NONE. The URL is public; the function rejects callers without `PROXY_KEY`.

Check (expect JSON with `"ok": true`):

    curl -H "x-setuhaul-proxy: <PROXY_KEY>" <function URL>api/health

## 4. Web app on Amplify

Push the whole project to a **private** GitHub repository, then Amplify -> Create new app -> connect it, tick
**monorepo** and enter `web` as the app root. Amplify reads `amplify.yml` at the repository root and builds only `web/`.
Set the environment variables:

- `AMPLIFY_MONOREPO_APP_ROOT`: `web`
- `SETUHAUL_API_URL`: the Function URL **without** the trailing slash
- `SETUHAUL_PROXY_KEY`: the same value as `PROXY_KEY`

Then turn on **Access control** (a password) for the branch. The app shows the sign-in code on screen, so without a
password anyone with the link can act as coordinator and spend your OpenRouter credit.

## 5. Connect the two

1. On the AgentCore runtime set `SETUHAUL_ALLOWED_ORIGINS` to the Amplify URL (`https://...amplifyapp.com`, no slash).
   Without it every POST after sign-in answers 403 "Origin not allowed".
2. On the Lambda set `SESSION_ID` to a new value of at least 33 characters, for example
   `setuhaul-demo-shared-session-000002`. A running session keeps the old code and settings, so change it after
   **every** runtime update. This also resets the data.

## 6. Check on AWS

Sign in as driver and coordinator (see the root README), send a delay message, book a slot, watch the coordinator
board update within a few seconds, and run the simulation. Open the app a few minutes before presenting: the first
request starts the session.

Not verified until you try it: that Amplify forwards `/api/*` to the Function URL with cookies intact, that the
background checks keep running between requests, and driver chat latency (the proxy gives up after 55 s).

Logs: CloudWatch, groups `/aws/lambda/setuhaul-proxy` and `/aws/bedrock-agentcore/runtimes/...`.

## Clean up

Delete the Amplify app, the Lambda (and its role), the AgentCore runtime, the ZIP in S3 and the log groups.
