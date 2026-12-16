"""Landing conflicts (--conflicts): the change against other open changes.

While the review runs, lreview runs `gerrit conflicts` on the change.  That
command trial-merges the change with the open changes on its files and
says which change moves (gerrit_cli, `gc explain conflicts`).  When it
finds a collision, one claude session reads the result and writes a
short "Landing conflicts" report with the remedies of
gerrit-patch-workflow's deconflicting.md: move a hunk, take a free test
number, stack the changes, or build on an empty merge.  The report goes
at the end of the review's Gerrit message.  The session reports only:
it edits no file and posts nothing.

This is not a lens.  A lens reads the code offline and reports suspect
bugs for the reviewer to settle; a collision needs Gerrit, and the
command finds it without a model.
"""

import json
import os
import subprocess
import time
from pathlib import Path
from typing import Optional

CONFLICTS_PROMPT_PATH = Path(__file__).resolve().parent / "conflicts.md"
_DECONFLICTING = Path("skills") / "gerrit-patch-workflow" / "deconflicting.md"
DECONFLICTING_PATHS = (
    Path(__file__).with_name("deconflicting.md"),  # release wheel
    Path(__file__).resolve().parents[2] / _DECONFLICTING,
    Path.home() / ".claude" / _DECONFLICTING,
)
# What the advisor writes in its worktree.
REPORT_NAME = "landing-conflicts.md"
SECTION_HEADING = "Landing conflicts"
# Every tier, not only changes likely to land soon: an active change
# that collides is worth knowing about.  --max-age keeps the default.
GERRIT_ARGS = ("--all",)
GERRIT_TIMEOUT = 300
ADVISOR_TIMEOUT = 900
ADVISOR_EFFORT = "medium"
# The advisor only reads: no rule lets it edit, rebase, upload or post.
ADVISOR_TOOLS = ("Bash(gerrit conflicts *)", "Bash(gerrit test-numbers *)",
                 "Bash(gerrit explain *)", "Bash(git show *)",
                 "Bash(git log *)", "Bash(git diff *)", "Bash(jq *)",
                 "Read", "Grep", "Glob", "Write")


def applies(change) -> bool:
    """Only an open Gerrit change has open changes to collide with."""
    return (getattr(change, "provider", None) != "github"
            and getattr(change, "number", None) is not None
            and getattr(change, "status", None) in (None, "NEW"))


def change_url(change) -> str:
    """The change as gerrit-cli takes it: its URL on the host it was
    reviewed from, so a number is never looked up on another host."""
    base = (getattr(change, "base_url", None) or "").rstrip("/")
    project = getattr(change, "project", None)
    if base and project:
        return f"{base}/c/{project}/+/{change.number}"
    return str(change.number)


def check(repo: Path, change) -> dict:
    """`gerrit conflicts <change> --repo <repo>`: its JSON, or
    {"error": ...} when the command fails."""
    cmd = ["gerrit", "conflicts", change_url(change), "--repo", str(repo),
           *GERRIT_ARGS]
    try:
        r = subprocess.run(cmd, capture_output=True, text=True,
                           errors="replace", timeout=GERRIT_TIMEOUT)
    except (OSError, subprocess.SubprocessError) as exc:
        return {"error": f"gerrit conflicts: {exc}"}
    try:
        result = json.loads(r.stdout) if r.stdout.strip() else None
    except ValueError:
        result = None
    if r.returncode != 0 or not isinstance(result, dict):
        tail = (r.stderr or r.stdout).strip().splitlines()[-1:] or [""]
        return {"error": f"gerrit conflicts exited {r.returncode}: "
                         f"{tail[0][:300]}"}
    return result


def collisions(result: dict) -> list:
    """What the advisor has to look at: the landing conflicts, the
    silent ones (a test or value defined twice), and a change that does
    not apply on the branch tip.  A clean merge that edits the same
    function (watch) is not a collision on its own."""
    found = [f"conflict {c.get('cn')}" for c in result.get("conflicts") or []]
    found += [f"silent {c.get('cn')}" for c in result.get("silent_only") or []]
    if result.get("status") == "needs-rebase":
        found.append("needs-rebase")
    return found


def deconflicting_path() -> Optional[Path]:
    return next((p for p in DECONFLICTING_PATHS if p.is_file()), None)


def advisor_prompt(change, result_path: Path) -> str:
    guide = deconflicting_path()
    text = CONFLICTS_PROMPT_PATH.read_text()
    return (text
            .replace("{change}", change_url(change))
            .replace("{patchset}", str(getattr(change, "patchset", "")))
            .replace("{subject}", change.subject)
            .replace("{result}", str(result_path))
            .replace("{guide}", str(guide) if guide else
                     "(not found: use `gerrit explain conflicts`)")
            .replace("{report}", REPORT_NAME))


def run(config, change, log_path: Path, result_path: Path) -> dict:
    """Check the change and, on a collision, write the report.  Returns
    the manifest's "conflicts" record: status (clean, report, error or
    failed), the collisions, and the report's text.  The command's
    whole result goes to result_path.  It runs beside the review, so it
    never touches the review's worktree: the advisor gets a worktree of
    its own.  Never raises for a failed check or advisor: the review
    stands whatever happens here."""
    from . import worktree as wt
    from .runner import _log
    start = time.monotonic()
    record = {"status": "error", "collisions": [], "report": None,
              "error": None, "counts": None}
    result = check(config.repo, change)
    result_path.parent.mkdir(parents=True, exist_ok=True)
    result_path.write_text(json.dumps(result, indent=1))
    record["json"] = result_path.name
    if "error" in result:
        record["error"] = result["error"]
        _log(f"[{change.slug}] conflict check failed: {result['error']}")
        return record
    record["counts"] = result.get("counts")
    record["collisions"] = collisions(result)
    if not record["collisions"]:
        record["status"] = "clean"
        record["duration_s"] = round(time.monotonic() - start)
        _log(f"[{change.slug}] landing conflicts: none")
        return record

    _log(f"[{change.slug}] landing conflicts: "
         f"{', '.join(record['collisions'])}; writing the report")
    # kreview_*: reap_orphan_worktrees removes it if this run dies
    tree = (config.worktrees_dir
            / f"kreview_conflicts_{change.slug}.{os.getpid()}")
    try:
        if tree.exists():
            wt.remove_worktree(config.repo, tree)
        wt.add_worktree(config.repo, tree, change.sha)
        _advise(config, change, tree, log_path, result_path, record)
    except Exception as exc:  # noqa: BLE001 - the review stands
        record["error"] = record["error"] or f"advisor: {exc!r}"
    finally:
        wt.remove_worktree(config.repo, tree)
    record["duration_s"] = round(time.monotonic() - start)
    if record["status"] != "report":
        record["status"] = "failed"
        record["error"] = record["error"] or f"advisor wrote no {REPORT_NAME}"
        _log(f"[{change.slug}] conflict report failed: {record['error']}")
    return record


def _advise(config, change, tree: Path, log_path: Path,
            result_path: Path, record: dict) -> None:
    """One claude session in tree writes REPORT_NAME; its text goes
    into record."""
    from .agents import get_agent
    from .runner import _run_agent, ReviewStalled, parse_final_usage
    agent = get_agent("claude")
    model = config.model if config.agent == "claude" else None
    cmd = agent.build_cmd(
        model, ADVISOR_EFFORT, [], advisor_prompt(change, result_path),
        lean=config.lean, allowed_tools=list(ADVISOR_TOOLS))
    env = {**agent.env(config.lean), **config.env}
    try:
        rc = _run_agent(cmd, tree, log_path, ADVISOR_TIMEOUT, env,
                        None, config.stall_timeout)
        if rc != 0:
            record["error"] = f"advisor exited {rc}"
    except subprocess.TimeoutExpired:
        record["error"] = f"advisor timed out after {ADVISOR_TIMEOUT}s"
    except ReviewStalled as exc:
        record["error"] = f"advisor: no output for {int(exc.silent_s)}s"
    except OSError as exc:
        record["error"] = f"advisor: {exc}"
    tokens, cost = parse_final_usage(log_path)
    record.update(tokens=tokens, cost_usd=cost, log=log_path.name)
    report = tree / REPORT_NAME
    text = report.read_text().strip() if report.is_file() else ""
    if text:
        record["status"] = "report"
        record["report"] = text


def section(record: Optional[dict]) -> Optional[str]:
    """The text the Gerrit message gets: the advisor's report under its
    heading; None when there is nothing to say."""
    if not record or record.get("status") != "report":
        return None
    text = record["report"]
    if not text.lstrip().lower().startswith(SECTION_HEADING.lower()):
        text = f"{SECTION_HEADING}:\n\n{text}"
    return text
