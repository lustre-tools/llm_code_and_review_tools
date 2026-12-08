"""`lreview disposition`: what became of the findings of an earlier
review, in a later version of the commit.

Each unresolved finding gets one disposition between the commit it was
reviewed on (OLD) and the commit under review (NEW): resolved, applies,
gone or unknown. The pass works on local refs. It reads no Gerrit
comment and posts nothing. It is separate from the review of the new
code, so the findings never reach the prompt of that review.

A finding on a patch that did not change is disposed in code. This
covers the same commit and a clean rebase. The other findings go to one
lean agent that has no tool for a subagent. lreview checks the answer
and downgrades each disposition that its evidence does not support.
"""
import json
import os
import re
import subprocess
import tempfile
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

from .since import SinceFocus, range_diff_args, resolve_since
from .validate import MARKERS, Finding, Revision, select_findings

PROMPT_PATH = Path(__file__).resolve().parent / "disposition-prompt.md"

DISPOSITIONS = ("resolved", "applies", "gone", "unknown")
NEEDS_INTERDIFF = ("resolved", "gone")  # evidence must quote the interdiff
RESULT_NAME = "disposition.json"        # in results_dir
MODE = "disposition"
GERRIT_FILES = ("/COMMIT_MSG", "/PATCHSET_LEVEL", "/MERGE_LIST")

DEFAULT_TIMEOUT = 1800
# The prompt goes in a system-prompt file: as the -p argument, a large
# one passes Linux's 128 KiB limit for one argument.
# The agent reads code and git history and writes one file.  Finding
# text and replies come from any commenter, so the agent gets no other
# shell command and no file outside its worktree.
GIT_COMMANDS = ("diff", "range-diff", "show", "log", "grep", "blame",
                "cat-file")


def allowed_tools(worktree: Path) -> list[str]:
    root = f"/{worktree.resolve()}"
    return [f"Read({root}/**)", f"Edit({root}/{RESULT_NAME})",
            *(f"Bash(git {c}:*)" for c in GIT_COMMANDS)]


START_MESSAGE = ("Give the dispositions that the system prompt asks for, "
                 "and write ./disposition.json.")
INLINE_LIMIT = 48 * 1024
EVIDENCE_LIMIT = 2000
MIN_EVIDENCE_LINE = 6

_HUNK_RE = re.compile(r"^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@")


class UsageError(ValueError):
    """A bad argument or input file: the run does not start."""


@dataclass
class Base:
    """One OLD commit that findings were reviewed on, compared with NEW."""
    sha: str
    focus: Optional[SinceFocus]   # None when the commit cannot be compared
    error: Optional[str]          # why not, for the "unknown" note
    interdiff: str                # range-diff text, plus `git diff OLD NEW`
                                  # when both have the same parent


@dataclass
class DispositionConfig:
    repo: Path
    old: str
    new: str
    findings_files: list
    results_dir: Path
    worktrees_dir: Path
    replies_file: Optional[Path] = None
    model: Optional[str] = None
    effort: Optional[str] = None
    timeout: float = DEFAULT_TIMEOUT
    stall_timeout: float = 0
    keep_worktree: bool = False


# --- inputs ----------------------------------------------------------

def load_spec(paths: list) -> dict:
    """Merge the `comments` of gerrit-review.json files into one spec."""
    merged: dict = {}
    for path in paths:
        try:
            data = json.loads(Path(path).read_text())
        except (OSError, ValueError) as exc:
            raise UsageError(f"cannot read findings file {path}: {exc}")
        comments = data.get("comments") if isinstance(data, dict) else None
        if not isinstance(comments, dict):
            raise UsageError(f"findings file {path} has no comments object")
        for file, entries in comments.items():
            if isinstance(entries, list):
                merged.setdefault(file, []).extend(entries)
    return {"comments": merged}


def load_replies(path: Optional[Path]) -> dict:
    """key -> list of reply texts, from a JSON file."""
    if path is None:
        return {}
    try:
        data = json.loads(Path(path).read_text())
    except (OSError, ValueError) as exc:
        raise UsageError(f"cannot read replies file {path}: {exc}")
    if not isinstance(data, dict):
        raise UsageError(f"replies file {path} is not a JSON object")
    out = {}
    for key, value in data.items():
        items = [value] if isinstance(value, str) else value
        if (not isinstance(items, list)
                or not all(isinstance(i, str) for i in items)):
            raise UsageError(f"replies file {path}: the value of {key!r} "
                             "is not a string or a list of strings")
        out[key] = items
    return out


def select(spec: dict, old: str) -> list[Finding]:
    """The findings to dispose, one for each key, in ID order."""
    seen, out = set(), []
    for finding in select_findings(spec, MARKERS,
                                   reviewed=Revision(sha=old)):
        if finding.key not in seen:
            seen.add(finding.key)
            out.append(finding)
    return out


# --- bases -----------------------------------------------------------

def _interdiff(repo: Path, focus: SinceFocus, new: str) -> str:
    from .worktree import run_git
    text = run_git(repo, "-c", "color.ui=never",
                   *range_diff_args(focus.sha, new)).stdout
    if focus.same_base:
        text += "\n" + run_git(repo, "-c", "color.ui=never", "diff",
                               focus.sha, new).stdout
    return text


def make_base(repo: Path, ref: str, new: str) -> Base:
    """Compare one earlier commit with NEW.  Raises ValueError when
    `ref` is not an earlier version of NEW."""
    from .worktree import GitError
    focus = resolve_since(repo, ref, new)
    try:
        text = "" if focus.unchanged else _interdiff(repo, focus, new)
    except GitError as exc:
        raise ValueError(f"cannot compare {focus.sha[:12]} with "
                         f"{new[:12]}: {exc}") from exc
    return Base(focus.sha, focus, None, text)


def group_bases(repo: Path, old_sha: str, new: str,
                findings: list[Finding]) -> dict:
    """base ref -> Base for every commit the findings were reviewed on.
    A commit that cannot be compared gets an error, not an exception;
    OLD itself is checked by the caller."""
    bases: dict = {}
    for finding in findings:
        ref = finding.reviewed_sha or old_sha
        if ref in bases:
            continue
        try:
            if ref.startswith("-"):
                raise ValueError(f"{ref} is not a commit")
            bases[ref] = make_base(repo, ref, new)
        except ValueError as exc:
            bases[ref] = Base(ref, None, str(exc), "")
    return bases


# --- the unchanged patch ---------------------------------------------

def map_line(repo: Path, base: str, new: str, path: str,
             line: Optional[int]) -> tuple:
    """The line a finding is on after a clean rebase, and a note when
    the line is inside a hunk that the new base changed."""
    from .worktree import run_git
    if line is None or path.startswith("/"):
        return line, None
    diff = run_git(repo, "--literal-pathspecs", "diff", "-U0", "--no-color", base, new, "--",
                   path, check=False).stdout
    offset = 0
    for text in diff.splitlines():
        match = _HUNK_RE.match(text)
        if not match:
            continue
        start = int(match.group(1))
        old_len = int(match.group(2) or 1)
        new_len = int(match.group(4) or 1)
        if old_len == 0:
            if line <= start:
                break
        elif line < start:
            break
        elif line < start + old_len:
            return line, ("the new base changed this line; the line "
                          "number may be wrong")
        offset += new_len - old_len
    return line + offset, None


def _item(finding: Finding, base: str, disposition: str, evidence: str,
          new_file=None, new_line=None, note=None) -> dict:
    return {"id": finding.id, "key": finding.key,
            "gerrit_id": finding.gerrit_id, "file": finding.file,
            "line": finding.line, "old": base, "class": finding.cls,
            "message": finding.message, "disposition": disposition,
            "evidence": evidence, "new_file": new_file,
            "new_line": new_line, "note": note}


def dispose_unchanged(repo: Path, finding: Finding, base: str,
                      new: str) -> dict:
    line, note = map_line(repo, base, new, finding.file, finding.line)
    return _item(finding, base, "applies",
                 f"the patch is unchanged since {base[:12]}",
                 new_file=finding.file, new_line=line, note=note)


def _unknown(finding: Finding, base: str, note: str,
             evidence: str = "") -> dict:
    return _item(finding, base, "unknown", evidence, note=note)


# --- the prompt ------------------------------------------------------

def _fence(text: str) -> str:
    longest = max((len(m) for m in re.findall(r"`+", text)), default=0)
    return "`" * max(3, longest + 1)


def _base_section(base: Base, new: str) -> str:
    focus = base.focus
    rdiff = "git " + " ".join(range_diff_args(base.sha, new))
    lines = [f"Interdiff from {base.sha} to {new}:",
             f"  {rdiff}",
             "    the change to the patch itself, commit message included"]
    if focus.same_base:
        lines += [f"  git diff {base.sha} {new}",
                  "    the same code changes as a plain diff; both "
                  "versions have the same parent, so this is exactly "
                  "the interdiff"]
    else:
        lines += [f"The two versions have different parents (the commit "
                  f"was rebased), so `git diff {base.sha} {new}` also "
                  "shows unrelated changes from the new base. Use the "
                  "range-diff."]
    if len(base.interdiff.encode()) < INLINE_LIMIT:
        fence = _fence(base.interdiff)
        lines += ["The interdiff text:", fence, base.interdiff.rstrip(),
                  fence]
    return "\n".join(lines)


def build_prompt(new: str, items: list[tuple], bases: dict,
                 replies: dict) -> str:
    """The protocol plus "This run".  `items` are (Finding, base ref)."""
    listing = []
    for finding, ref in items:
        entry = {"id": finding.id, "file": finding.file,
                 "line": finding.line, "base": bases[ref].sha,
                 "class": finding.cls, "message": finding.message}
        if replies.get(finding.key):
            entry["replies"] = replies[finding.key]
        listing.append(entry)
    used = list(dict.fromkeys(ref for _, ref in items))
    parts = [PROMPT_PATH.read_text().rstrip(), "", "## This run", "",
             f"The later version is the commit {new}, checked out in the "
             "current directory.", "", "Issues:", "```json",
             json.dumps(listing, indent=2), "```", ""]
    parts += ["\n".join(["", _base_section(bases[ref], new)])
              for ref in used]
    return "\n".join(parts) + "\n"


# --- the agent's answer ----------------------------------------------

def _norm(line: str) -> str:
    return line.lstrip(" \t+-").rstrip()


def _changed(line: str) -> Optional[str]:
    """The text of a changed line of a range-diff or a plain diff."""
    if line.startswith("    ") and line[4:5] in ("+", "-"):
        return line[5:]
    if line[:1] in ("+", "-") and not line.startswith(("+++ ", "--- ")):
        return line[1:]
    return None


def interdiff_lines(text: str) -> set:
    """The changed lines of an interdiff: a quoted context line or
    commit message line proves no fix."""
    changed = (_changed(line) for line in text.splitlines())
    return {n for n in map(_norm, filter(None, changed)) if n}


def _evidence_text(value) -> str:
    if isinstance(value, list):
        value = "\n".join(str(v) for v in value)
    return value.strip()[:EVIDENCE_LIMIT] if isinstance(value, str) else ""


def _line_number(value) -> Optional[int]:
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, str) and value.strip().isdigit():
        return int(value)
    return None


def _check_applies(repo: Path, new: str, answer: dict) -> tuple:
    """(new_file, new_line, problem) of an `applies` answer."""
    from .worktree import run_git
    path, line = answer.get("new_file"), _line_number(
        answer.get("new_line"))
    if not isinstance(path, str) or not path.strip():
        return None, None, "applies without a file"
    if path.startswith("/"):
        if path not in GERRIT_FILES:
            return path, line, f"applies names {path}, which is not in the repository"
        if answer.get("new_line") is not None and (line is None
                                                   or line < 1):
            return path, None, "applies with a line outside the file"
        return path, line, None
    shown = run_git(repo, "show", f"{new}:{path}", check=False)
    if shown.returncode != 0:
        return path, line, f"applies names {path}, which is not in {new[:12]}"
    if line is None or not 1 <= line <= len(shown.stdout.splitlines()):
        return path, line, f"applies with a line outside {path}"
    return path, line, None


def normalize(repo: Path, new: str, answers: Optional[dict],
              items: list[tuple], bases: dict) -> list[dict]:
    """One checked entry for each finding sent to the agent."""
    by_id = {}
    for entry in (answers or {}).get("findings") or []:
        if isinstance(entry, dict) and isinstance(entry.get("id"), str):
            by_id.setdefault(entry["id"], entry)
    out = []
    for finding, ref in items:
        base = bases[ref]
        answer = by_id.get(finding.id)
        if answer is None:
            out.append(_unknown(finding, base.sha,
                                "the agent gave no disposition"))
            continue
        disposition = answer.get("disposition")
        evidence = _evidence_text(answer.get("evidence"))
        if disposition not in DISPOSITIONS:
            out.append(_unknown(finding, base.sha,
                                "the agent gave no valid disposition",
                                evidence))
        elif disposition in NEEDS_INTERDIFF:
            known = interdiff_lines(base.interdiff)
            quoted = [n for n in map(_norm, evidence.splitlines())
                      if len(n) >= MIN_EVIDENCE_LINE and n in known]
            if not quoted:
                note = (f"{disposition} with no evidence" if not evidence
                        else f"{disposition} with no line of the "
                             "interdiff in the evidence")
                out.append(_unknown(finding, base.sha, note, evidence))
            else:
                out.append(_item(finding, base.sha, disposition, evidence))
        elif disposition == "applies":
            path, line, problem = _check_applies(repo, new, answer)
            if problem:
                out.append(_unknown(finding, base.sha, problem, evidence))
            else:
                out.append(_item(finding, base.sha, "applies", evidence,
                                 new_file=path, new_line=line))
        else:
            out.append(_item(finding, base.sha, "unknown", evidence))
    return out


# --- output ----------------------------------------------------------

def counts(items: list[dict]) -> dict:
    return {d: sum(1 for i in items if i["disposition"] == d)
            for d in DISPOSITIONS}


def write_atomic(path: Path, data: dict) -> None:
    fd, tmp = tempfile.mkstemp(dir=str(path.parent), prefix=".disposition.",
                               suffix=".tmp")
    try:
        with os.fdopen(fd, "w") as handle:
            json.dump(data, handle, indent=2)
            handle.write("\n")
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


@dataclass
class Outcome:
    status: str = "done"          # done, failed, timeout, stalled
    error: Optional[str] = None
    ran: bool = False
    model: Optional[str] = None
    tokens: Optional[int] = None
    cost_usd: Optional[float] = None
    duration_s: int = 0
    log: Optional[str] = None
    answers: Optional[dict] = None


def _logged_cost(log_path: Path) -> Optional[float]:
    """The cost of the model calls in a log with no final usage."""
    from .telemetry import parse_log
    try:
        calls = parse_log(log_path).calls
    except Exception:  # noqa: BLE001 - an unreadable log has no cost
        return None
    return round(sum(c.cost for c in calls), 6) if calls else None


def run_agent(cfg: DispositionConfig, slug: str, new: str, prompt: str,
              model: str, effort: Optional[str]) -> Outcome:
    """Run the lean agent in a fresh worktree at NEW and read its file.
    Never raises for a failed agent: the outcome says what happened."""
    from . import worktree as wt
    from .agents import get_agent
    from .runner import (ReviewStalled, _log, _run_agent, detect_model,
                         live_token_count, parse_final_usage)

    stamp = time.strftime("%Y%m%d-%H%M%S")
    log_path = cfg.results_dir / f"{slug}-disposition-{stamp}.{os.getpid()}.log"
    out = Outcome(ran=True, log=log_path.name, model=model)
    worktree = cfg.worktrees_dir / f"{slug}-disposition-{os.getpid()}"
    try:
        wt.add_worktree(cfg.repo, worktree, new)
    except wt.GitError as exc:
        out.status, out.error = "failed", f"cannot create a worktree: {exc}"
        return out
    try:
        answer = worktree / RESULT_NAME
        if answer.exists():
            answer.unlink()
        agent = get_agent("claude")
        prompt_file = log_path.with_suffix(".prompt.md")
        prompt_file.write_text(prompt)
        cmd = agent.build_cmd(model, effort, [], START_MESSAGE, lean=True,
                              system_file=str(prompt_file),
                              allowed_tools=allowed_tools(worktree))
        _log(f"[{slug}] disposition started")
        start = time.monotonic()
        try:
            code = _run_agent(cmd, worktree, log_path, cfg.timeout,
                              agent.env(True), None, cfg.stall_timeout)
            if code != 0:
                out.status, out.error = "failed", f"agent exited {code}"
        except subprocess.TimeoutExpired:
            out.status = "timeout"
            out.error = f"timed out after {cfg.timeout}s"
        except ReviewStalled as exc:
            out.status = "stalled"
            out.error = f"no output for {int(exc.silent_s)}s"
        except OSError as exc:
            out.status, out.error = "failed", str(exc)
        out.duration_s = round(time.monotonic() - start)
        tokens, out.cost_usd = parse_final_usage(log_path)
        if out.cost_usd is None:
            out.cost_usd = _logged_cost(log_path)
        out.tokens = tokens if tokens is not None else live_token_count(
            log_path)
        out.model = detect_model(log_path, model)
        if out.error is None:
            try:
                data = json.loads(answer.read_text())
                if not isinstance(data, dict):
                    raise ValueError("expected a JSON object")
                out.answers = data
            except FileNotFoundError:
                out.status, out.error = "failed", f"agent wrote no {RESULT_NAME}"
            except (OSError, ValueError) as exc:
                out.status, out.error = "failed", f"{RESULT_NAME}: {exc}"
    finally:
        if not cfg.keep_worktree:
            wt.remove_worktree(cfg.repo, worktree)
    return out


def summary_entry(new_ref: str, new: str,
                  old_ref: str, old: str, n_findings: int,
                  result: Optional[dict], out: Outcome,
                  effort: Optional[str], subject: str) -> dict:
    return {
        "provider": "local", "local": True, "mode": MODE, "number": None,
        "ref_name": new_ref, "sha": new, "subject": subject,
        "since": {"ref": old_ref, "sha": old},
        "status": out.status, "findings": n_findings,
        "counts": counts(result["findings"]) if result else None,
        "agent": "claude" if out.ran else None, "model": out.model,
        "effort": effort if out.ran else None,
        "tokens": out.tokens if out.ran else 0,
        "cost_usd": out.cost_usd if out.ran else 0.0,
        "duration_s": out.duration_s,
        "json": RESULT_NAME if result else None, "log": out.log,
        "error": out.error,
        "reviewed_at": datetime.now(timezone.utc).isoformat(
            timespec="seconds")}


def _print_item(item: dict) -> None:
    where = item["file"] + (f":{item['line']}" if item["line"] else "")
    if item["disposition"] == "applies" and item["new_file"]:
        where = f"{item['new_file']}:{item['new_line']}"
    note = f"  ({item['note']})" if item["note"] else ""
    print(f"  {item['id']:<5}{item['disposition']:<10}{where}{note}")


def run(cfg: DispositionConfig) -> int:
    """The whole pass.  Returns the exit code."""
    from .gerrit import LocalChange
    from .manifest import locked_summary
    from .models import resolve_effort, validate_selection
    from .worktree import commit_subject, is_git_repo, rev_parse
    from .cli import resolve_model

    repo = cfg.repo
    cfg.results_dir.mkdir(parents=True, exist_ok=True)
    (cfg.results_dir / RESULT_NAME).unlink(missing_ok=True)
    if not is_git_repo(repo):
        print(f"error: {repo} is not a git repository (--repo)")
        return 1
    try:
        old = rev_parse(repo, cfg.old)
        new = rev_parse(repo, cfg.new)
    except Exception as exc:  # noqa: BLE001 - GitError text for the user
        print(f"error: cannot resolve a commit: {exc}")
        return 1
    try:
        spec = load_spec(cfg.findings_files)
        replies = load_replies(cfg.replies_file)
        findings = select(spec, old)
        bases = group_bases(repo, old, new, findings)
        if old not in bases:
            bases[old] = make_base(repo, old, new)
        elif bases[old].error:
            raise ValueError(bases[old].error)
    except (UsageError, ValueError) as exc:
        print(f"error: {exc}")
        return 1
    model = resolve_model("claude", cfg.model)
    effort = resolve_effort("claude", cfg.effort)
    try:
        validate_selection("claude", model, effort)
    except ValueError as exc:
        print(f"error: {exc}")
        return 1
    for key in sorted(set(replies) - {f.key for f in findings}):
        print(f"warning: no finding has the key {key}; reply ignored")

    results_dir = cfg.results_dir
    subject = commit_subject(repo, new)
    slug = LocalChange(ref_name=cfg.new, sha=new, subject=subject).slug

    done: dict = {}   # finding id -> item
    to_ask = []
    for finding in findings:
        ref = finding.reviewed_sha or old
        base = bases[ref]
        if base.focus is None:
            done[finding.id] = _unknown(
                finding, ref, f"cannot compare with {ref[:12]}: "
                f"{base.error}")
        elif base.focus.unchanged:
            done[finding.id] = dispose_unchanged(repo, finding, base.sha,
                                                 new)
        else:
            to_ask.append((finding, ref))

    out = Outcome()
    if to_ask:
        prompt = build_prompt(new, to_ask, bases, replies)
        out = run_agent(cfg, slug, new, prompt, model, effort)
        if out.error is None:
            for item in normalize(repo, new, out.answers, to_ask, bases):
                done[item["id"]] = item
    result = None
    if out.error is None:
        items = [done[f.id] for f in findings]
        result = {
            "old": old, "old_ref": cfg.old, "new": new, "new_ref": cfg.new,
            "agent_ran": out.ran, "model": out.model if out.ran else None,
            "tokens": out.tokens if out.ran else 0,
            "cost_usd": out.cost_usd if out.ran else 0.0,
            "duration_s": out.duration_s, "counts": counts(items),
            "findings": items}
        write_atomic(results_dir / RESULT_NAME, result)
    with locked_summary(results_dir) as current:
        current[f"{slug}-{MODE}"] = summary_entry(
            cfg.new, new, cfg.old, old, len(findings), result, out,
            effort, subject)
    if result is None:
        print(f"error: disposition {out.status}: {out.error}")
        return 1
    for item in result["findings"]:
        _print_item(item)
    print(f"\n{len(findings)} finding(s): "
          + ", ".join(f"{n} {d}" for d, n in result["counts"].items())
          + f"\n  {results_dir / RESULT_NAME}")
    return 0
