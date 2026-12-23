#!/usr/bin/env python3
"""Post a saved Gemini stage write-up onto its Vikunja card.

Use this after deploy to attach an existing artifact, for example card #3's
Stage 01 markdown, without re-running Gemini.

    set -a && source /srv/factory/.env && set +a
    /srv/factory/venv/bin/python3 /srv/factory/backfill_artifact.py \
        --task-id 3 \
        --artifact /srv/factory/data/artifacts/track-a/IDEA-0003/01.-raw-concept---thesis.md

Without ``--force``, the script reads existing comments and attachments and
skips a duplicate comment or a file that is already attached. If comments
cannot be listed, it refuses to post unless ``--force`` is set.
"""

from __future__ import annotations

import argparse
import logging
import sys
from pathlib import Path

from gatekeeper import Settings, VikunjaClient, is_placeholder
from stage_executor import artifacts_dir_for, publish_stage_writeup

logger = logging.getLogger("backfill_artifact")


def parse_artifact_header(text: str) -> tuple[str, str]:
    for raw in text.splitlines():
        line = raw.strip()
        if line.startswith("# ") and " — " in line:
            ident, stage = line[2:].split(" — ", 1)
            return ident.strip(), stage.strip()
        if line.startswith("# ") and " - " in line:
            ident, stage = line[2:].split(" - ", 1)
            return ident.strip(), stage.strip()
    return "", ""


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="backfill_artifact")
    parser.add_argument("--task-id", type=int, required=True, help="Vikunja task id, e.g. 3")
    parser.add_argument("--artifact", required=True, help="Path to the saved .md write-up")
    parser.add_argument("--identifier", default="", help="Card identifier if the file header is missing")
    parser.add_argument("--stage", default="", help="Stage title if the file header is missing")
    parser.add_argument(
        "--force",
        action="store_true",
        help="post even if a matching comment or attachment is already on the card",
    )
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")

    if args.task_id <= 0:
        print("backfill_artifact: --task-id must be a positive integer", file=sys.stderr)
        return 2
    path = Path(args.artifact).expanduser()
    if path.suffix.lower() != ".md" or not path.is_file():
        print("backfill_artifact: --artifact must be an existing .md file", file=sys.stderr)
        return 2
    text = path.read_text(encoding="utf-8")
    header_ident, header_stage = parse_artifact_header(text)
    identifier = (args.identifier or header_ident).strip() or f"task-{args.task_id}"
    stage = (args.stage or header_stage).strip()
    if not stage:
        print("backfill_artifact: pass --stage or use an artifact that starts with '# IDENT — Stage'", file=sys.stderr)
        return 2

    try:
        settings = Settings.from_env()
    except ValueError as exc:
        print(f"backfill_artifact: {exc}", file=sys.stderr)
        return 2
    if is_placeholder(settings.vikunja_api_url) or is_placeholder(settings.vikunja_api_token):
        print("backfill_artifact: VIKUNJA_API_URL and VIKUNJA_API_TOKEN must be set", file=sys.stderr)
        return 2

    client = VikunjaClient(settings.vikunja_api_url, settings.vikunja_api_token)
    try:
        notes = publish_stage_writeup(
            client,
            task_id=args.task_id,
            identifier=identifier,
            stage=stage,
            artifact_text=text,
            artifact_path=path,
            settings=settings,
            artifacts_root=artifacts_dir_for(settings),
            skip_existing=True,
            force=args.force,
        )
    finally:
        client.close()
    if notes:
        for note in notes:
            print(f"backfill_artifact: {note}", file=sys.stderr)
        return 1
    print(f"backfill_artifact: posted {path.name} to task {args.task_id}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
