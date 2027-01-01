"""Rename Track A Vikunja buckets and insert the new stage columns.

Dry run is the default. Pass --apply to change titles and positions.
Cards stay in their current buckets.
If the API token cannot write buckets, pass --db-fallback to update the
Vikunja database directly. Cards are still not moved.
"""

from __future__ import annotations

import argparse
import os
import subprocess
import sys

import httpx

from gatekeeper import TRACK_A_BUCKET_RENAMES, TRACKS

NEW_BUCKETS = (
    "02. Market Landscape & Trends",
    "04. Key Differentiator Stress-Test",
)


def plan(buckets: list[dict]) -> list[str]:
    titles = [str(item.get("title") or "") for item in buckets]
    lines = []
    for title in NEW_BUCKETS:
        if title not in titles:
            lines.append(f"insert {title}")
        else:
            lines.append(f"already present {title}")
    for old, new in TRACK_A_BUCKET_RENAMES:
        if old in titles and new not in titles:
            lines.append(f"rename {old} -> {new}")
        elif new in titles:
            lines.append(f"already renamed {new}")
    lines.append("cards are not moved")
    return lines


def _buckets(client: httpx.Client, base: str, headers: dict, project_id: int, view_id: int) -> list[dict]:
    response = client.get(f"{base}/projects/{project_id}/views/{view_id}/tasks", headers=headers)
    response.raise_for_status()
    payload = response.json()
    rows = payload if isinstance(payload, list) else payload.get("buckets") or []
    return [item for item in rows if isinstance(item, dict)]


def _db_sql(sql: str) -> None:
    container = os.environ.get("VIKUNJA_DB_CONTAINER", "").strip()
    user = os.environ.get("VIKUNJA_DB_USER", "vikunja").strip()
    name = os.environ.get("VIKUNJA_DB_NAME", "vikunja").strip()
    if not container:
        raise SystemExit("VIKUNJA_DB_CONTAINER is required for --db-fallback")
    result = subprocess.run(
        ["docker", "exec", container, "psql", "-U", user, "-d", name, "-c", sql],
        capture_output=True,
        text=True,
        check=False,
    )
    print(result.stdout.strip() or result.stderr.strip())
    if result.returncode != 0:
        raise SystemExit(result.returncode)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Migrate Track A Vikunja bucket titles")
    parser.add_argument("--project-id", type=int, default=3)
    parser.add_argument("--view-id", type=int, default=20)
    parser.add_argument("--apply", action="store_true", help="Apply changes. Default is a dry run.")
    parser.add_argument("--db-fallback", action="store_true", help="Write bucket titles in the Vikunja database if the API returns 401.")
    args = parser.parse_args(argv)
    base = os.environ.get("VIKUNJA_API_URL", "").rstrip("/")
    token = os.environ.get("VIKUNJA_API_TOKEN", "")
    if not base or not token:
        print("VIKUNJA_API_URL and VIKUNJA_API_TOKEN are required", file=sys.stderr)
        return 1
    headers = {"Authorization": f"Bearer {token}", "Accept": "application/json"}
    with httpx.Client(timeout=30.0) as client:
        buckets = _buckets(client, base, headers, args.project_id, args.view_id)
        for line in plan(buckets):
            print(line)
        if not args.apply:
            print("dry run only; pass --apply to rename and insert. Cards are not moved.")
            return 0
        by_title = {str(item.get("title") or ""): item for item in buckets}
        api_failed = False
        for old, new in TRACK_A_BUCKET_RENAMES:
            item = by_title.get(old)
            if not item or new in by_title:
                continue
            bucket_id = item.get("id")
            updated = client.post(
                f"{base}/projects/{args.project_id}/views/{args.view_id}/buckets/{bucket_id}",
                headers={**headers, "Content-Type": "application/json"},
                json={"id": bucket_id, "title": new, "position": item.get("position")},
            )
            print(f"rename {old}: HTTP {updated.status_code}")
            if updated.status_code in {401, 403}:
                api_failed = True
        buckets = _buckets(client, base, headers, args.project_id, args.view_id)
        by_title = {str(item.get("title") or ""): item for item in buckets}
        for title in NEW_BUCKETS:
            if title in by_title:
                continue
            created = client.put(
                f"{base}/projects/{args.project_id}/views/{args.view_id}/buckets",
                headers={**headers, "Content-Type": "application/json"},
                json={"title": title},
            )
            print(f"insert {title}: HTTP {created.status_code}")
            if created.status_code in {401, 403}:
                api_failed = True
        if api_failed and args.db_fallback:
            for old, new in TRACK_A_BUCKET_RENAMES:
                safe_old = old.replace("'", "''")
                safe_new = new.replace("'", "''")
                _db_sql(
                    "UPDATE buckets SET title = '%s' WHERE project_view_id = %d AND title = '%s';"
                    % (safe_new, args.view_id, safe_old)
                )
            for title in NEW_BUCKETS:
                safe = title.replace("'", "''")
                _db_sql(
                    "INSERT INTO buckets (title, project_view_id, position) "
                    "SELECT '%s', %d, 0 WHERE NOT EXISTS ("
                    "SELECT 1 FROM buckets WHERE project_view_id = %d AND title = '%s');"
                    % (safe, args.view_id, args.view_id, safe)
                )
        elif api_failed:
            print("API refused bucket writes. Re-run with --db-fallback after setting VIKUNJA_DB_CONTAINER.")
            return 1
        buckets = _buckets(client, base, headers, args.project_id, args.view_id)
        by_title = {str(item.get("title") or ""): item for item in buckets}
        for index, title in enumerate(TRACKS["A"], start=1):
            item = by_title.get(title)
            if not item:
                print(f"missing bucket {title}")
                continue
            bucket_id = item.get("id")
            positioned = client.post(
                f"{base}/projects/{args.project_id}/views/{args.view_id}/buckets/{bucket_id}",
                headers={**headers, "Content-Type": "application/json"},
                json={"id": bucket_id, "title": title, "position": float(index)},
            )
            print(f"position {title}: HTTP {positioned.status_code}")
    print("Cards were not moved. A card in the old Unit Economics bucket stays there after the rename.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
