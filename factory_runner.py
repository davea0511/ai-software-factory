"""Vikunja webhook receiver for the always-on factory floor.

Systemd unit (installed on thetick, left disabled until this file and a real
``.env`` are in place):

    ExecStart=/srv/factory/venv/bin/python3 /srv/factory/factory_runner.py
    WorkingDirectory=/srv/factory
    EnvironmentFile=/srv/factory/.env

Binds ``127.0.0.1:8001`` (``FACTORY_BIND_HOST`` / ``FACTORY_BIND_PORT``).
Tailscale Serve forwards ``/webhooks/vikunja`` to ``POST /webhooks/vikunja``.
``GET /artifacts/{path}`` serves saved markdown write-ups as read-only HTML.
``GET /healthz`` is what ``ops/bin/healthcheck.sh`` curls.

Vikunja v2 signs the raw JSON body with HMAC-SHA256 and sends the hex digest
in ``X-Vikunja-Signature``. Missing or unusable secret -> HTTP 401. Present
but wrong signature -> HTTP 403. A verified delivery -> HTTP 202, including
duplicates and ``hermes-bot`` events that are stored and then dropped.

When a card enters an automated Track A or Track B stage, Gemini runs in a
background worker after the 202. Human gates are not executed by the model.
"""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import html
import json
import logging
import re
import sys
from pathlib import Path
from typing import Any
from urllib.parse import unquote

from fastapi import FastAPI, Request
from fastapi.responses import HTMLResponse, JSONResponse, PlainTextResponse, Response

from gatekeeper import Gatekeeper, GatekeeperError, Settings, StateStore, is_placeholder
from stage_executor import (
    GeminiClient,
    StageJob,
    StageWorker,
    artifacts_dir_for,
    gemini_from_settings,
    is_automated_stage,
    job_from_task,
)

logger = logging.getLogger("factory_runner")

TASK_EVENTS = {"task.created", "task.updated"}
COMMENT_EVENTS = {"task.comment.created", "task.comment.edited"}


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


def create_app(
    settings: Settings,
    gatekeeper: Gatekeeper | None = None,
    gemini: GeminiClient | None = None,
    stage_worker: StageWorker | None = None,
) -> FastAPI:
    if gatekeeper is None:
        store = StateStore(settings.state_db_path)
        gate = Gatekeeper(settings, store)
    else:
        store = gatekeeper.store
        gate = gatekeeper
    store.init()
    gemini_client = gemini or gemini_from_settings(settings)
    worker = stage_worker or StageWorker(
        settings,
        store,
        gemini_client,
        gate.telegram,
        vikunja=gate.vikunja,
    )
    app = FastAPI(title="factory_runner", docs_url=None, redoc_url=None, openapi_url=None)
    app.state.settings = settings
    app.state.store = store
    app.state.gatekeeper = gate
    app.state.gemini = gemini_client
    app.state.stage_worker = worker
    app.state.artifacts_dir = artifacts_dir_for(settings)

    @app.get("/healthz")
    def healthz() -> JSONResponse:
        try:
            store.ping()
        except Exception:
            logger.exception("healthz failed")
            return JSONResponse({"status": "error", "service": "factory_runner"}, status_code=500)
        return JSONResponse({"status": "ok", "service": "factory_runner"})

    @app.get("/artifacts/{artifact_path:path}")
    def artifact_view(artifact_path: str, raw: str | None = None) -> Response:
        root: Path = app.state.artifacts_dir
        try:
            target = resolve_artifact_file(root, artifact_path)
        except ArtifactAccessError as exc:
            return JSONResponse({"status": exc.detail}, status_code=exc.status)
        try:
            text = target.read_text(encoding="utf-8")
        except OSError:
            logger.warning("artifact read failed")
            return JSONResponse({"status": "not_found"}, status_code=404)
        if _wants_raw(raw):
            filename = target.name.replace('"', "")
            return PlainTextResponse(
                text,
                media_type="text/plain; charset=utf-8",
                headers={"Content-Disposition": f'inline; filename="{filename}"'},
            )
        title = html.escape(target.name)
        body = render_markdown_html(text)
        page = _artifact_page(title, body)
        return HTMLResponse(page, media_type="text/html; charset=utf-8")

    @app.post("/webhooks/vikunja")
    async def vikunja_webhook(request: Request) -> JSONResponse:
        body = await request.body()
        header = request.headers.get("x-vikunja-signature")
        response, job = await asyncio.to_thread(_process_webhook, app, body, header)
        if job is not None:
            try:
                worker: StageWorker = app.state.stage_worker
                worker.submit(job)
            except Exception:
                logger.exception("could not queue Gemini stage work")
        return response

    return app


def _process_webhook(app: FastAPI, body: bytes, header: str | None) -> tuple[JSONResponse, StageJob | None]:
    settings: Settings = app.state.settings
    verdict = classify_signature(settings.webhook_secret, body, header)
    if verdict in {"unconfigured", "missing"}:
        logger.info("webhook rejected: %s", verdict)
        return JSONResponse({"status": "unauthorized"}, status_code=401), None
    if verdict == "invalid":
        logger.info("webhook rejected: invalid signature")
        return JSONResponse({"status": "forbidden"}, status_code=403), None

    try:
        payload = json.loads(body.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        return JSONResponse({"status": "bad_request"}, status_code=400), None
    if not isinstance(payload, dict):
        return JSONResponse({"status": "bad_request"}, status_code=400), None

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
            return JSONResponse({"status": "duplicate", "event_id": event_id}, status_code=202), None
        try:
            result = _dispatch(settings, gate, event_name, task, doer, payload, app.state.gemini)
        except GatekeeperError:
            store.delete_event(event_id)
            logger.exception("webhook handling failed for event %s", event_name)
            return JSONResponse({"status": "error"}, status_code=500), None
        except Exception:
            store.delete_event(event_id)
            logger.exception("webhook handling failed for event %s", event_name)
            return JSONResponse({"status": "error"}, status_code=500), None
        store.finish_event(event_id, result["status"])

    body_out: dict[str, Any] = {"status": result["status"], "event_id": event_id}
    for key in ("action", "track", "stage"):
        if result.get(key):
            body_out[key] = result[key]
    job = _queued_stage_job(result, task)
    if job is None:
        job = result.get("stage_job") if isinstance(result.get("stage_job"), StageJob) else None
    return JSONResponse(body_out, status_code=202), job


def _dispatch(
    settings: Settings,
    gate: Gatekeeper,
    event_name: str,
    task: dict | None,
    doer: str | None,
    payload: dict | None = None,
    gemini: Any = None,
) -> dict[str, Any]:
    if doer and doer.casefold() == settings.hermes_bot_username.casefold():
        logger.info("dropped hermes-bot event %s", event_name)
        return {"status": "ignored", "action": "hermes_bot"}
    if event_name in COMMENT_EVENTS and getattr(settings, "factory_decision_gate", False):
        return _dispatch_gate_comment(settings, gate, payload or {}, task, doer, gemini)
    if event_name not in TASK_EVENTS or not isinstance(task, dict):
        logger.info("ignored event %s", event_name or "unknown")
        return {"status": "ignored", "action": event_name or "unknown"}
    if getattr(settings, "factory_decision_gate", False):
        gate_result = _dispatch_gate_label(settings, gate, task, doer, gemini)
        if gate_result is not None:
            return gate_result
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


def _dispatch_gate_comment(
    settings: Settings,
    gate: Gatekeeper,
    payload: dict,
    task: dict | None,
    doer: str | None,
    gemini: Any = None,
) -> dict[str, Any]:
    from decision_gate import comment_text_from_payload, handle_gate_decision, parse_gate_command

    decision = parse_gate_command(comment_text_from_payload(payload))
    if decision is None:
        return {"status": "ignored", "action": "comment"}
    if not isinstance(task, dict):
        return {"status": "ignored", "action": "comment"}
    job = handle_gate_decision(
        settings=settings,
        gemini=gemini or gemini_from_settings(settings),
        vikunja=gate.vikunja,
        stage_worker=None,
        task=task,
        decision=decision,
        decided_by=doer or "David Austin",
    )
    return {"status": "accepted", "action": f"gate_{decision.action}", "stage_job": job}


def _dispatch_gate_label(
    settings: Settings,
    gate: Gatekeeper,
    task: dict,
    doer: str | None,
    gemini: Any = None,
) -> dict[str, Any] | None:
    from decision_gate import handle_gate_decision, parse_gate_labels

    decision = parse_gate_labels(task)
    if decision is None:
        return None
    job = handle_gate_decision(
        settings=settings,
        gemini=gemini or gemini_from_settings(settings),
        vikunja=gate.vikunja,
        stage_worker=None,
        task=task,
        decision=decision,
        decided_by=doer or "David Austin",
    )
    return {"status": "accepted", "action": f"gate_{decision.action}", "stage_job": job}


def _queued_stage_job(result: dict[str, Any], task: dict | None) -> StageJob | None:
    if result.get("status") != "accepted" or result.get("action") != "advanced":
        return None
    if not isinstance(task, dict):
        return None
    track = result.get("track")
    stage = result.get("stage")
    if not isinstance(track, str) or not isinstance(stage, str):
        return None
    if not is_automated_stage(stage):
        return None
    return job_from_task(task, track, stage)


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


class ArtifactAccessError(Exception):
    def __init__(self, status: int, detail: str):
        super().__init__(detail)
        self.status = status
        self.detail = detail


def resolve_artifact_file(root: Path, artifact_path: str) -> Path:
    """Return an existing ``.md`` file strictly inside ``root``.

    Rejects ``..``, absolute paths, symlink escapes, and non-markdown files.
    """
    if artifact_path is None:
        raise ArtifactAccessError(400, "bad_request")
    decoded = unquote(str(artifact_path)).strip()
    if not decoded or "\x00" in decoded:
        raise ArtifactAccessError(400, "bad_request")
    relative = Path(decoded)
    if relative.is_absolute() or decoded.startswith(("/", "\\")):
        raise ArtifactAccessError(400, "bad_request")
    if any(part in {"..", ""} for part in relative.parts):
        raise ArtifactAccessError(400, "bad_request")
    try:
        root_resolved = root.expanduser().resolve()
    except OSError as exc:
        raise ArtifactAccessError(404, "not_found") from exc
    candidate = root_resolved / relative
    try:
        resolved = candidate.resolve()
        resolved.relative_to(root_resolved)
    except (OSError, ValueError) as exc:
        raise ArtifactAccessError(400, "bad_request") from exc
    if resolved.suffix.lower() != ".md":
        raise ArtifactAccessError(400, "bad_request")
    if not resolved.is_file():
        raise ArtifactAccessError(404, "not_found")
    return resolved


def render_markdown_html(text: str) -> str:
    """Render a conservative Markdown subset. Raw HTML is escaped first."""
    source = text.replace("\r\n", "\n").replace("\r", "\n")
    placeholders: list[str] = []

    def stash_code(match: re.Match[str]) -> str:
        lang = html.escape(match.group(1) or "")
        code = html.escape(match.group(2).rstrip("\n"))
        css = f' class="language-{lang}"' if lang else ""
        placeholders.append(f"<pre><code{css}>{code}</code></pre>")
        return f"@@CODE{len(placeholders) - 1}@@"

    fenced = re.sub(
        r"```([A-Za-z0-9_+-]*)\n(.*?)```",
        stash_code,
        source,
        flags=re.DOTALL,
    )
    escaped = html.escape(fenced)
    blocks = _markdown_blocks(escaped)
    rendered = "\n".join(blocks)
    for index, block in enumerate(placeholders):
        rendered = rendered.replace(f"@@CODE{index}@@", block)
        rendered = rendered.replace(html.escape(f"@@CODE{index}@@"), block)
    return rendered


def _wants_raw(raw: str | None) -> bool:
    if raw is None:
        return False
    return raw.strip().lower() in {"1", "true", "yes", "raw"}


def _artifact_page(title: str, body: str) -> str:
    return f"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>{title}</title>
<style>
body {{ font-family: system-ui, sans-serif; margin: 0 auto; max-width: 48rem; padding: 1rem; line-height: 1.5; color: #1b1b1b; }}
h1, h2, h3 {{ line-height: 1.25; }}
pre {{ overflow-x: auto; background: #f4f4f4; padding: 0.75rem; }}
code {{ font-family: ui-monospace, monospace; }}
table {{ border-collapse: collapse; width: 100%; margin: 1rem 0; }}
th, td {{ border: 1px solid #ccc; padding: 0.35rem 0.5rem; text-align: left; }}
a {{ word-break: break-word; }}
img {{ max-width: 100%; }}
</style>
</head>
<body>
<article>
{body}
</article>
<p><a href="?raw=1">Raw Markdown</a></p>
</body>
</html>
"""


def _markdown_blocks(escaped: str) -> list[str]:
    lines = escaped.split("\n")
    blocks: list[str] = []
    index = 0
    while index < len(lines):
        line = lines[index]
        stripped = line.strip()
        if not stripped:
            index += 1
            continue
        if stripped.startswith("@@CODE") and stripped.endswith("@@"):
            blocks.append(stripped)
            index += 1
            continue
        heading = re.match(r"^(#{1,6})\s+(.*)$", stripped)
        if heading:
            level = len(heading.group(1))
            blocks.append(f"<h{level}>{_inline_markdown(heading.group(2))}</h{level}>")
            index += 1
            continue
        if stripped in {"---", "***", "___"}:
            blocks.append("<hr>")
            index += 1
            continue
        if _is_table_row(stripped) and index + 1 < len(lines) and _is_table_divider(lines[index + 1].strip()):
            table, index = _consume_table(lines, index)
            blocks.append(table)
            continue
        if re.match(r"^([-*+]|\d+[.)])\s+", stripped):
            html_list, index = _consume_list(lines, index)
            blocks.append(html_list)
            continue
        para = [stripped]
        index += 1
        while index < len(lines) and lines[index].strip() and not _starts_block(lines[index].strip()):
            para.append(lines[index].strip())
            index += 1
        blocks.append(f"<p>{_inline_markdown(' '.join(para))}</p>")
    return blocks


def _starts_block(stripped: str) -> bool:
    if stripped.startswith("@@CODE") and stripped.endswith("@@"):
        return True
    if re.match(r"^#{1,6}\s+", stripped):
        return True
    if stripped in {"---", "***", "___"}:
        return True
    if re.match(r"^([-*+]|\d+[.)])\s+", stripped):
        return True
    if _is_table_row(stripped):
        return True
    return False


def _consume_list(lines: list[str], start: int) -> tuple[str, int]:
    items: list[tuple[int, str, bool]] = []
    index = start
    ordered = bool(re.match(r"^\d+[.)]\s+", lines[start].strip()))
    while index < len(lines):
        raw = lines[index]
        stripped = raw.strip()
        if not stripped:
            break
        match = re.match(r"^(\s*)([-*+]|\d+[.)])\s+(.*)$", raw)
        if not match:
            if items and not _starts_block(stripped):
                level, text, item_ordered = items[-1]
                items[-1] = (level, f"{text} {stripped}", item_ordered)
                index += 1
                continue
            break
        indent = match.group(1).replace("\t", "  ")
        level = min(3, len(indent) // 2)
        item_ordered = bool(re.match(r"^\d+[.)]$", match.group(2)))
        items.append((level, match.group(3), item_ordered))
        index += 1
    return _list_html(items, ordered), index


def _list_html(items: list[tuple[int, str, bool]], ordered: bool) -> str:
    if not items:
        return ""
    min_level = min(level for level, _text, _ordered in items)
    normalized = [(level - min_level, text, item_ordered) for level, text, item_ordered in items]
    parts: list[str] = []
    stack: list[bool] = []
    current = -1
    for level, text, item_ordered in normalized:
        tag_ordered = item_ordered if level == 0 else item_ordered
        if level > current:
            for next_level in range(current + 1, level + 1):
                use_ol = ordered if next_level == 0 else tag_ordered
                parts.append("<ol>" if use_ol else "<ul>")
                stack.append(use_ol)
            current = level
        elif level < current:
            parts.append("</li>")
            while current > level:
                parts.append("</ol>" if stack.pop() else "</ul>")
                parts.append("</li>")
                current -= 1
        else:
            parts.append("</li>")
        parts.append(f"<li>{_inline_markdown(text)}")
    parts.append("</li>")
    while stack:
        parts.append("</ol>" if stack.pop() else "</ul>")
        if stack:
            parts.append("</li>")
    return "".join(parts)


def _is_table_row(stripped: str) -> bool:
    return stripped.startswith("|") and stripped.endswith("|") and stripped.count("|") >= 2


def _is_table_divider(stripped: str) -> bool:
    if not _is_table_row(stripped):
        return False
    cells = [cell.strip() for cell in stripped.strip("|").split("|")]
    return bool(cells) and all(re.fullmatch(r":?-{3,}:?", cell or "") for cell in cells)


def _consume_table(lines: list[str], start: int) -> tuple[str, int]:
    header = [cell.strip() for cell in lines[start].strip().strip("|").split("|")]
    index = start + 2
    rows: list[list[str]] = []
    while index < len(lines) and _is_table_row(lines[index].strip()):
        rows.append([cell.strip() for cell in lines[index].strip().strip("|").split("|")])
        index += 1
    head_html = "".join(f"<th>{_inline_markdown(cell)}</th>" for cell in header)
    body_html = []
    for row in rows:
        padded = row + [""] * max(0, len(header) - len(row))
        body_html.append("<tr>" + "".join(f"<td>{_inline_markdown(cell)}</td>" for cell in padded[: len(header)]) + "</tr>")
    table = f"<table><thead><tr>{head_html}</tr></thead><tbody>{''.join(body_html)}</tbody></table>"
    return table, index


def _inline_markdown(text: str) -> str:
    parts: list[str] = []
    index = 0
    pattern = re.compile(
        r"`([^`]+)`|"
        r"\[([^\]]+)\]\(([^)]+)\)|"
        r"\*\*([^*]+)\*\*|"
        r"__([^_]+)__|"
        r"(?<!\*)\*([^*]+)\*(?!\*)|"
        r"(?<!_)_([^_]+)_(?!_)"
    )
    for match in pattern.finditer(text):
        parts.append(text[index : match.start()])
        if match.group(1) is not None:
            parts.append(f"<code>{match.group(1)}</code>")
        elif match.group(2) is not None:
            href = _safe_href(match.group(3))
            label = _inline_markdown(match.group(2))
            if href:
                parts.append(f'<a href="{href}">{label}</a>')
            else:
                parts.append(label)
        elif match.group(4) is not None:
            parts.append(f"<strong>{match.group(4)}</strong>")
        elif match.group(5) is not None:
            parts.append(f"<strong>{match.group(5)}</strong>")
        elif match.group(6) is not None:
            parts.append(f"<em>{match.group(6)}</em>")
        else:
            parts.append(f"<em>{match.group(7)}</em>")
        index = match.end()
    parts.append(text[index:])
    return "".join(parts)


def _safe_href(url: str) -> str | None:
    raw = html.unescape(url).strip()
    if raw.startswith(("https://", "http://", "/", "#")):
        return html.escape(raw, quote=True)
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
