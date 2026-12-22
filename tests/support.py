"""Shared fixtures for factory_runner and gatekeeper tests."""

from __future__ import annotations

import json
import os
import subprocess
from contextlib import contextmanager
from pathlib import Path

import yaml

from factory_runner import sign_body


def sample_state() -> dict:
    return {
        "project_id": "ai-software-factory",
        "version": "2.2.0",
        "sync_mode": "one_way_git_to_vikunja",
        "pre_effort_utc": "",
        "pre_effort_sha": "",
        "post_effort_utc": "",
        "post_effort_sha": "",
        "recovery_flags": {
            "high_risk": False,
            "contract_change": False,
            "loop_suspected": False,
            "scope_drift": False,
            "spec_gap_found": False,
            "budget_watch": False,
            "needs_human_gate": False,
        },
        "active_milestone": {
            "id": "M1-VPS-BOOTSTRAP",
            "status": "IN_REVIEW",
            "token_budget": 150000,
            "tokens_consumed": 0,
            "strike_count": 0,
        },
        "frozen_contracts": [
            "src/contracts/primitives.ts",
            "src/contracts/entities.ts",
            "src/contracts/local-repo.ts",
            "src/contracts/sync-api.ts",
        ],
        "micro_pr_queue": [],
        "blockers": [],
    }


def init_repo(repo: Path, state: dict | None = None) -> str:
    repo.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "-b", "main"], cwd=repo, check=True, capture_output=True, text=True)
    write_state(repo, sample_state() if state is None else state)
    subprocess.run(["git", "add", "--", "PROJECT_STATE.yaml"], cwd=repo, check=True, capture_output=True, text=True)
    subprocess.run(
        [
            "git",
            "-c",
            "user.name=test",
            "-c",
            "user.email=test@example.com",
            "-c",
            "commit.gpgsign=false",
            "commit",
            "-m",
            "init",
        ],
        cwd=repo,
        check=True,
        capture_output=True,
        text=True,
    )
    return git_stdout(repo, "rev-parse", "HEAD")


def write_state(repo: Path, state: dict) -> None:
    (repo / "PROJECT_STATE.yaml").write_text(
        yaml.safe_dump(state, sort_keys=False, allow_unicode=True),
        encoding="utf-8",
    )


def read_state(repo: Path) -> dict:
    loaded = yaml.safe_load((repo / "PROJECT_STATE.yaml").read_text(encoding="utf-8"))
    if not isinstance(loaded, dict):
        raise AssertionError("PROJECT_STATE.yaml did not load as a mapping")
    return loaded


def git_stdout(repo: Path, *args: str) -> str:
    result = subprocess.run(["git", *args], cwd=repo, check=True, capture_output=True, text=True)
    return result.stdout.strip()


def git_subjects(repo: Path) -> list[str]:
    text = git_stdout(repo, "log", "--format=%s")
    return text.splitlines() if text else []


def task_body(
    *,
    task_id: int = 41,
    identifier: str = "FEAT-0001",
    title: str = "Implement Core Health Check Endpoint",
    stage: str = "02. Modular PRD Drafting",
    bucket_id: int = 8,
    project_id: int = 3,
    project_view_id: int = 2,
    doer: str = "dave",
    event_name: str = "task.updated",
    when: str = "2026-12-16T20:00:00Z",
    bucket_limit: int | None = None,
) -> bytes:
    bucket: dict = {
        "id": bucket_id,
        "title": stage,
        "project_view_id": project_view_id,
    }
    if bucket_limit is not None:
        bucket["limit"] = bucket_limit
    payload = {
        "event_name": event_name,
        "time": when,
        "data": {
            "task": {
                "id": task_id,
                "title": title,
                "identifier": identifier,
                "project_id": project_id,
                "bucket_id": 0,
                "buckets": [bucket],
            },
            "doer": {"id": 2, "username": doer},
        },
    }
    return json.dumps(payload, separators=(",", ":")).encode("utf-8")


def signed_headers(secret: str, body: bytes) -> dict[str, str]:
    return {"X-Vikunja-Signature": sign_body(secret, body), "Content-Type": "application/json"}


def close_app(app, timeout: float = 10.0) -> None:
    worker = getattr(app.state, "stage_worker", None)
    if worker is not None:
        worker.wait_idle(timeout=timeout)
        worker.close()
    app.state.store.close()
    app.state.gatekeeper.close()


@contextmanager
def temporary_env(**values: str | None):
    previous = {key: os.environ.get(key) for key in values}
    for key, value in values.items():
        if value is None:
            os.environ.pop(key, None)
        else:
            os.environ[key] = value
    try:
        yield
    finally:
        for key, value in previous.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value
