"""Rename Track A Vikunja buckets and insert the new landscape column.

Dry run is the default. Pass --apply to change titles and positions.
Cards stay in their current buckets. A card in the old Stage 04 bucket
stays there after that bucket is renamed to Stage 05.
"""

from __future__ import annotations

import argparse
import os
import sys

import httpx

from gatekeeper import TRACK_A_TITLE_REMAP, TRACKS

NEW_BUCKET = "02. Market Landscape & Trends"
# Live board before this change: buckets 19-22 were Track A stages 01-04.
# Killed is bucket 47. The script matches by title, not by these ids.


def plan(buckets: list[dict]) -> list[str]:
    titles = [str(item.get("title") or "") for item in buckets]
    lines = []
    if NEW_BUCKET not in titles:
        lines.append(f"insert {NEW_BUCKET} after 01. Raw Concept & Thesis")
    else:
        lines.append(f"already present {NEW_BUCKET}")
    for old, new in TRACK_A_TITLE_REMAP.items():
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


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Migrate Track A Vikunja bucket titles")
    parser.add_argument("--project-id", type=int, default=3)
    parser.add_argument("--view-id", type=int, default=20)
    parser.add_argument("--apply", action="store_true", help="Apply changes. Default is a dry run.")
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
        for old, new in TRACK_A_TITLE_REMAP.items():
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
        buckets = _buckets(client, base, headers, args.project_id, args.view_id)
        by_title = {str(item.get("title") or ""): item for item in buckets}
        if NEW_BUCKET not in by_title:
            created = client.put(
                f"{base}/projects/{args.project_id}/views/{args.view_id}/buckets",
                headers={**headers, "Content-Type": "application/json"},
                json={"title": NEW_BUCKET},
            )
            print(f"insert {NEW_BUCKET}: HTTP {created.status_code}")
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
    print("Cards were not moved. A card that sat in the old Stage 04 bucket now sits in Stage 05.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
