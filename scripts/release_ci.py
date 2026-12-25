"""Plan the same release in the read-only build and the clean publish checkout."""

import argparse
import os
import subprocess
import sys
from datetime import date, datetime, timezone
from pathlib import Path

from release import NoChanges, due, explicit_steps, git, next_version, numbers, plan, requested_steps


def request(head: str, day: date) -> tuple[str, dict[str, int], bool, date]:
    """Resolve the bundle version, major steps, snapshot flag and changelog date."""
    event, ref = os.environ["GITHUB_EVENT_NAME"], os.environ["GITHUB_REF"]
    if event == "push" and ref.startswith("refs/tags/release/"):
        version = ref.removeprefix("refs/tags/release/")
        numbers(version)
        # Fetch the annotation itself even if checkout peeled the tag.
        git("fetch", "-q", "--no-tags", "--force", "origin", f"+{ref}:{ref}")
        if git("rev-parse", f"{ref}^{{commit}}") != head:
            raise ValueError("the request tag moved after the push")
        tagged = git("for-each-ref", "--format=%(creatordate:short)", ref)
        return version, requested_steps(version), False, date.fromisoformat(tagged)

    if ref != "refs/heads/main":
        raise ValueError("run the workflow on main")
    if event == "schedule":
        return next_version({}, snapshot=True), {}, True, day
    if event != "workflow_dispatch":
        raise ValueError("unexpected release trigger")
    publish = os.environ.get("INPUT_PUBLISH")
    if publish not in ("true", "false"):
        raise ValueError("choose whether to publish a GitHub Release")
    snapshot = publish == "false"
    steps = explicit_steps(os.environ.get("INPUT_STEPS", "").split())
    version = os.environ.get("INPUT_VERSION") or next_version(steps, snapshot=snapshot)
    numbers(version)
    return version, steps, snapshot, day


def prepare(verify: bool) -> None:
    env = os.environ
    scheduled = env["GITHUB_EVENT_NAME"] == "schedule"
    dry_run = env.get("INPUT_DRY_RUN") == "true"
    today = datetime.now(timezone.utc).date()
    if verify and dry_run:
        raise ValueError("cannot publish a preview")
    if scheduled and not verify and not due(env.get("RELEASE_INTERVAL_DAYS", ""), today):
        print("Scheduled releases are disabled or not due yet.")
        return

    head = git("rev-parse", "HEAD")
    if git("status", "--porcelain"):
        raise ValueError("prepare requires a clean checkout")
    if git("merge-base", head, "origin/main") != head:
        raise ValueError("release requested outside main")
    day = date.fromisoformat(env["RELEASE_DAY"]) if verify else today
    version, steps, snapshot, day = request(head, day)
    tag = f"refs/tags/v{version}"
    if git("tag", "--list", f"v{version}"):
        # A retry after the atomic push can finish a failed GitHub upload.
        if snapshot or git("log", "-1", "--format=%P", tag) != head:
            raise ValueError(f"v{version} already exists for a different request")
        saved = git("log", "-1", "--format=%(trailers:key=Release-Date,valueonly)", tag)
        if saved:
            day = date.fromisoformat(saved)
    elif head != git("rev-parse", "origin/main"):
        raise ValueError("main advanced, request a release on its current tip")

    try:
        edits, notes = plan(version, steps, snapshot=snapshot, day=day)
    except NoChanges as exc:
        if not scheduled or verify:
            raise
        print(exc)
        return
    if not verify:
        print(f"{'Snapshot' if snapshot else 'Release'} v{version}\n\n{notes}")
        if dry_run:
            return

    for path, content in edits.items():
        path.write_text(content)
    if edits:
        git("add", "--", *edits)
    fields = {"version": version, "tree": git("write-tree"), "day": day.isoformat(),
              "snapshot": str(snapshot).lower()}
    notes_file = Path("dist/notes.md")
    if verify:
        if (any(env[f"RELEASE_{key.upper()}"] != value for key, value in fields.items())
                or notes_file.read_text() != notes + "\n"):
            raise ValueError("release differs from the tested build")
    else:
        notes_file.parent.mkdir(exist_ok=True)
        notes_file.write_text(notes + "\n")
        with open(env["GITHUB_OUTPUT"], "a") as out:
            for key, value in fields.items():
                print(f"{key}={value}", file=out)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--verify", action="store_true")
    try:
        prepare(parser.parse_args().verify)
    except (ValueError, OSError, subprocess.CalledProcessError) as exc:
        sys.exit(f"Release failed. {exc}")
