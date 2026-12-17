"""Vikunja webhook receiver for the always-on factory floor.

Systemd unit (installed on thetick, left disabled until this file and a real
``.env`` are in place):

    ExecStart=/srv/factory/venv/bin/python3 /srv/factory/factory_runner.py
    WorkingDirectory=/srv/factory
    EnvironmentFile=/srv/factory/.env

Binds ``127.0.0.1:8001`` (``FACTORY_BIND_HOST`` / ``FACTORY_BIND_PORT``).
Tailscale Serve forwards ``/webhooks/vikunja`` to ``POST /webhooks/vikunja``.
``GET /healthz`` is what ``ops/bin/healthcheck.sh`` curls.

Vikunja v2 signs the raw JSON body with HMAC-SHA256 and sends the hex digest
in ``X-Vikunja-Signature``. Missing or unusable secret -> HTTP 401. Present
but wrong signature -> HTTP 403. A verified delivery -> HTTP 202, including
duplicates and ``hermes-bot`` events that are stored and then dropped.
"""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import logging
import sys
from typing import Any

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse

from gatekeeper import Gatekeeper, GatekeeperError, Settings, StateStore, is_placeholder

logger = logging.getLogger("factory_runner")

TASK_EVENTS = {"task.created", "task.updated"}


def sign_body(secret: str, body: bytes) -> str:
    """Hex HMAC-SHA256 of the raw body. Same construction as Vikunja's sender."""
    return hmac.new(secret.encode("utf-8"), body, hashlib.sha256).hexdigest()


def classify_signature(secret: str, body: bytes, header: str | None) -> str:
    """Return ``unconfigured``, ``missing``, ``invalid``, or ``ok``.

    The secret is not usable when it is empty or starts with ``CHANGE_ME``.
    Comparison is constant-time for equal-length hex digests.
    """
    if is_placeholder(secret):
        return "unconfigured"
    if header is None or header.strip() == "":
        return "missing"
    provided = header.strip().lower()
    if provided.startswith("sha256="):
        provided = provided[len("sha256=") :]
    expected = sign_body(secret, body)
    if len(provided) != len(expected):
        return "invalid"
    if not hmac.compare_digest(provided, expected):
        return "invalid"
    return "ok"


def create_app(settings: Settings, gatekeeper: Gatekeeper | None = None) -> FastAPI:
    if gatekeeper is None:
        store = StateStore(settings.state_db_path)
        gate = Gatekeeper(settings, store)
    else:
        store = gatekeeper.store
        gate = gatekeeper
    store.init()
    app = FastAPI(title="factory_runner", docs_url=None, redoc_url=None, openapi_url=None)
    app.state.settings = settings
    app.state.store = store
    app.state.gatekeeper = gate

    @app.get("/healthz")
    def healthz() -> JSONResponse:
        try:
            store.ping()
        except Exception:
            logger.exception("healthz failed")
            return JSONResponse({"status": "error", "service": "factory_runner"}, status_code=500)
        return JSONResponse({"status": "ok", "service": "factory_runner"})

    @app.post("/webhooks/vikunja")
    async def vikunja_webhook(request: Request) -> JSONResponse:
        body = await request.body()
        header = request.headers.get("x-vikunja-signature")
        return await asyncio.to_thread(_process_webhook, app, body, header)

    return app


def _process_webhook(app: FastAPI, body: bytes, header: str | None) -> JSONResponse:
    settings: Settings = app.state.settings
    verdict = classify_signature(settings.webhook_secret, body, header)
    if verdict in {"unconfigured", "missing"}:
        logger.info("webhook rejected: %s", verdict)
        return JSONResponse({"status": "unauthorized"}, status_code=401)
    if verdict == "invalid":
        logger.info("webhook rejected: invalid signature")
        return JSONResponse({"status": "forbidden"}, status_code=403)

    try:
        payload = json.loads(body.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        return JSONResponse({"status": "bad_request"}, status_code=400)
    if not isinstance(payload, dict):
        return JSONResponse({"status": "bad_request"}, status_code=400)

    event_name = payload.get("event_name") if isinstance(payload.get("event_name"), str) else ""
    task = _task_from_payload(payload)
    task_id = task.get("id") if isinstance(task, dict) else None
    if not isinstance(task_id, int):
        task_id = None
    doer = _doer_username(payload)
    event_id = hashlib.sha256(body).hexdigest()
    store: StateStore = app.state.store
    gate: Gatekeeper = app.state.gatekeeper

    with store.lock:
        claim = store.begin_event(event_id, event_name or "unknown", task_id, doer)
        if claim == "duplicate":
            return JSONResponse({"status": "duplicate", "event_id": event_id}, status_code=202)
        try:
            result = _dispatch(settings, gate, event_name, task, doer)
        except GatekeeperError:
            store.delete_event(event_id)
            logger.exception("webhook handling failed for event %s", event_name)
            return JSONResponse({"status": "error"}, status_code=500)
        except Exception:
            store.delete_event(event_id)
            logger.exception("webhook handling failed for event %s", event_name)
            return JSONResponse({"status": "error"}, status_code=500)
        store.finish_event(event_id, result["status"])

    body_out: dict[str, Any] = {"status": result["status"], "event_id": event_id}
    for key in ("action", "track", "stage"):
        if result.get(key):
            body_out[key] = result[key]
    return JSONResponse(body_out, status_code=202)


def _dispatch(
    settings: Settings,
    gate: Gatekeeper,
    event_name: str,
    task: dict | None,
    doer: str | None,
) -> dict[str, Any]:
    if doer and doer.casefold() == settings.hermes_bot_username.casefold():
        logger.info("dropped hermes-bot event %s", event_name)
        return {"status": "ignored", "action": "hermes_bot"}
    if event_name not in TASK_EVENTS or not isinstance(task, dict):
        logger.info("ignored event %s", event_name or "unknown")
        return {"status": "ignored", "action": event_name or "unknown"}
    outcome = gate.handle_task(task)
    logger.info(
        "event %s task=%s action=%s stage=%s",
        event_name,
        task.get("id"),
        outcome.action,
        outcome.stage,
    )
    return {
        "status": "accepted",
        "action": outcome.action,
        "track": outcome.track,
        "stage": outcome.stage,
    }


def _task_from_payload(payload: dict) -> dict | None:
    data = payload.get("data")
    if not isinstance(data, dict):
        return None
    task = data.get("task")
    if isinstance(task, dict):
        return task
    if "id" in data and ("title" in data or "buckets" in data):
        return data
    return None


def _doer_username(payload: dict) -> str | None:
    data = payload.get("data")
    if not isinstance(data, dict):
        return None
    doer = data.get("doer")
    if isinstance(doer, dict):
        for key in ("username", "name"):
            value = doer.get(key)
            if isinstance(value, str) and value.strip():
                return value.strip()
    return None


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
    try:
        settings = Settings.from_env()
    except ValueError as exc:
        print(f"factory_runner: {exc}", file=sys.stderr)
        raise SystemExit(2) from exc
    app = create_app(settings)
    import uvicorn

    uvicorn.run(app, host=settings.host, port=settings.port, log_level="info")


if __name__ == "__main__":
    main()
