"""Parallel execution of headless review runs.

Each change is reviewed by a headless agent process, prompted with the
review-prompts review-core.md instruction, inside a dedicated git
worktree of the source repository. The prompt writes
./gerrit-review.json (in the worktree) only when it finds issues, and
./review-metadata.json for every completed analysis; the runner
collects both into the run's own directory, <results-dir>/runs/<run id>,
so concurrent runs over the same changes never overwrite each other.
When the run ends, under the summary lock, each review is published to
the change-keyed names at the top of the results directory
(gerrit-review-<change>_ps<N>.json and friends) that summary.json,
`post` and `render` read: those always hold the latest run to finish.
review-metadata.json doubles as the completion marker: a run that
produced neither file did not finish and is recorded as failed, not
clean.
"""

import json
import os
import re
import shlex
import shutil
import signal
import subprocess
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional

from .agents import (get_agent, scrub_agy_worktree,
                     write_agy_offline_hooks, write_cursor_permissions)
from .defaults import (  # noqa: F401 (DEFAULT_STALL_TIMEOUT re-exported)
    DEFAULT_AGENT, DEFAULT_STALL_TIMEOUT, DEFAULT_TIMEOUT)
from .models import validate_selection
from .gerrit import ResolvedChange
from .artifacts import REVIEW_RESULT_NAME, validate_review_result
from .manifest import SUMMARY_NAME, locked_summary  # noqa: F401 (re-export)
from .markdown import write_review_markdown
from .ui import console, elapsed as _elapsed, format_tokens  # noqa: F401
from . import worktree as wt
from .telemetry import result_tokens

REVIEW_JSON_NAME = "gerrit-review.json"
METADATA_JSON_NAME = "review-metadata.json"

# Review modes: "full" runs the review-prompts review-core.md
# pipeline; "light" runs the bundled single-pass light-prompt.md
REVIEW_MODES = ("full", "light")
LIGHT_PROMPT_PATH = Path(__file__).resolve().parent / "light-prompt.md"

# Review status values recorded in the summary manifest
STATUS_FINDINGS = "findings"
STATUS_CLEAN = "clean"
STATUS_FAILED = "failed"
STATUS_TIMEOUT = "timeout"
STATUS_INVALID_JSON = "invalid-json"
STATUS_STALLED = "stalled"


# Grace period between SIGTERM and SIGKILL when a review times out
_KILL_GRACE_SECONDS = 15

# Live review process groups. Agents run in their own sessions (so
# the timeout path can group-kill them), which also means a Ctrl+C
# SIGINT never reaches them on its own — an interrupted batch must
# kill them explicitly or they keep running (and billing) headless.
# Maps each process group to the review's working directory.
_RUNNING_PGIDS: dict = {}
_RUNNING_PGIDS_LOCK = threading.Lock()


def kill_stragglers(dirs) -> int:
    """SIGKILL every process whose working directory is inside one of
    dirs.  The agent starts some commands in process groups of their
    own, which outlive a kill of the review's group.  Returns how many
    were killed; nothing where there is no /proc."""
    roots = [str(Path(d)) for d in dirs]
    killed = 0
    for proc_dir in Path("/proc").glob("[0-9]*"):
        try:
            cwd = os.readlink(proc_dir / "cwd")
            pid = int(proc_dir.name)
        except (OSError, ValueError):
            continue
        if pid == os.getpid() or not any(
                cwd == r or cwd.startswith(r + "/") for r in roots):
            continue
        try:
            os.kill(pid, signal.SIGKILL)
            killed += 1
        except (ProcessLookupError, PermissionError):
            pass
    return killed


def kill_running_reviews(grace: float = 5.0) -> int:
    """SIGTERM every live review process group, SIGKILL survivors
    after a grace period, then anything still working in a review's
    directory; returns how many groups were signalled."""
    with _RUNNING_PGIDS_LOCK:
        pgids = list(_RUNNING_PGIDS)
        dirs = list(_RUNNING_PGIDS.values())
    for pgid in pgids:
        try:
            os.killpg(pgid, signal.SIGTERM)
        except (ProcessLookupError, PermissionError):
            pass
    if pgids:
        deadline = time.monotonic() + grace
        while time.monotonic() < deadline:
            with _RUNNING_PGIDS_LOCK:
                if not _RUNNING_PGIDS:
                    break
            time.sleep(0.2)
        with _RUNNING_PGIDS_LOCK:
            survivors = list(_RUNNING_PGIDS)
        for pgid in survivors:
            try:
                os.killpg(pgid, signal.SIGKILL)
            except (ProcessLookupError, PermissionError):
                pass
        kill_stragglers(dirs)
    return len(pgids)

# Seconds between status updates: fast in-place redraws on a TTY,
# sparse appended lines otherwise
PROGRESS_INTERVAL = 60
TTY_PROGRESS_INTERVAL = 10

# Short model names recognized in --model values, stream-json init
# events, and Assisted-by lines
_MODEL_NAMES = ("fable", "opus", "sonnet", "haiku")

_MODEL_JSON_RE = re.compile(r'"model"\s*:\s*"([^"]+)"')

# Live token counter events emitted by claude's stream-json output
_ESTIMATED_TOKENS_RE = re.compile(r'"estimated_tokens"\s*:\s*(\d+)')


def _log(msg: str) -> None:
    console.event(msg)


def _read_tail(path: Path, size: int) -> str:
    try:
        with open(path, "rb") as f:
            f.seek(0, os.SEEK_END)
            f.seek(max(0, f.tell() - size))
            return f.read().decode(errors="replace")
    except OSError:
        return ""


def live_token_count(log_path: Path) -> Optional[int]:
    """Tokens consumed so far, from the stream-json usage events.

    Sums input/cache-creation/cache-read/output over the assistant
    messages seen so far, deduplicated by message id (the same
    message can be logged more than once; the last one wins). This
    tracks the final result-event total to ~1% — only the
    per-message output_tokens are partial.

    codex reports usage once, in the final turn.completed event, so
    this stays None until its run ends (the status line falls back to
    log size, which is the liveness signal that matters) and then
    reports the real total. Last resort is the legacy estimated_tokens
    event of older claude versions.
    """
    usage_by_id: dict = {}
    try:
        with open(log_path, errors="replace") as f:
            for line in f:
                if '"usage"' not in line:
                    continue
                try:
                    obj = json.loads(line)
                except json.JSONDecodeError:
                    continue  # e.g. a line still being written
                if obj.get("type") == "assistant":
                    msg = obj.get("message") or {}
                    usage = msg.get("usage")
                    if isinstance(usage, dict):
                        usage_by_id[msg.get("id")] = usage
                elif obj.get("event") == "step_update":
                    su = obj.get("step_update") or {}
                    usage = su.get("usage")
                    if isinstance(usage, dict) and su.get("step_index") is not None:
                        usage_by_id[("agy", su["step_index"])] = usage
    except OSError:
        return None
    if usage_by_id:
        return sum(
            usage.get(key, 0) or 0
            for usage in usage_by_id.values()
            for key in ("input_tokens", "cache_creation_input_tokens",
                        "cache_read_input_tokens", "cache_read_tokens",
                        "output_tokens"))
    tokens, _ = parse_final_usage(log_path)
    if tokens is not None:
        return tokens
    matches = _ESTIMATED_TOKENS_RE.findall(_read_tail(log_path, 16384))
    return int(matches[-1]) if matches else None


def parse_final_usage(log_path: Path):
    """Total tokens and cost from the agent's final usage event.

    claude's stream-json result event carries both; cursor's carries
    usage only, in camelCase. codex's
    turn.completed event carries usage only — a ChatGPT-plan run has
    no dollar figure to report — and its input_tokens already include
    the cached ones (cached_input_tokens is a subset, and
    reasoning_output_tokens a subset of output_tokens), so the total
    is input + output and nothing else. auggie's closing billing
    event carries cost only.

    Returns (tokens, cost_usd), either possibly None.
    """
    tail = _read_tail(log_path, 262144)
    for line in reversed(tail.splitlines()):
        squashed = line.replace(" ", "")
        if ('"type":"result"' not in squashed
                and '"type":"turn.completed"' not in squashed
                and '"event":"result"' not in squashed
                and '"type":"billing"' not in squashed):
            continue
        try:
            obj = json.loads(line)
        except json.JSONDecodeError:
            continue
        if obj.get("type") == "billing":
            if obj.get("usage_unit") != "usd":
                return None, None
            return None, obj.get("total_cost")
        if obj.get("type") == "turn.completed":
            usage = obj.get("usage") or {}
            tokens = (usage.get("input_tokens", 0)
                      + usage.get("output_tokens", 0))
            return (tokens or None), None
        if obj.get("event") == "result":
            res = obj.get("result") or {}
            tokens = result_tokens(res.get("usage") or {})
            return (tokens or None), None
        if obj.get("type") != "result":
            continue
        tokens = result_tokens(obj.get("usage") or {})
        cost = obj.get("total_cost_usd")
        billing = obj.get("billing") or {}
        if billing.get("usage_unit") == "usd":
            cost = billing.get("total_cost")
        return (tokens or None), cost
    return None, None


# A provider's safety classifier ending the turn, as codex and claude
# report it.
_PROVIDER_REFUSAL_RE = re.compile(
    r"flagged for possible|cybersecurity risk|usage polic|"
    r"unable to respond to this request", re.IGNORECASE)


# The agent cannot sign in, or its plan's usage limit is reached. Every
# later review would fail the same way, some after billing for the work
# done before the check, so once one review fails like this no further
# review starts in this process.
_LOGIN_FAILURE_RE = re.compile(
    r"failed to authenticate|authentication required|oauth session expired|"
    r"invalid api key|please run /login|not logged in", re.IGNORECASE)
_USAGE_LIMIT_RE = re.compile(
    r"hit your (\S+ )?limit|usage limit|limit will reset|"
    r"out of extra usage|quota reached", re.IGNORECASE)
_LOGIN_FAILED = threading.Event()


def agent_error(log_path: Path) -> Optional[str]:
    """The error the agent's event stream ended on, or None.

    codex reports a failed turn as turn.failed (after an error event
    with the same message); claude as a result event with is_error.
    """
    message = None
    for line in _read_tail(log_path, 65536).splitlines():
        if '"type"' not in line and '"event"' not in line:
            continue
        try:
            obj = json.loads(line)
        except json.JSONDecodeError:
            continue
        if not isinstance(obj, dict):
            continue
        kind = obj.get("type")
        if kind == "turn.failed":
            message = (obj.get("error") or {}).get("message") or message
        elif kind == "error" and obj.get("message"):
            message = obj["message"]
        elif kind == "result" and obj.get("is_error"):
            message = str(obj.get("result") or obj.get("subtype") or "")
        elif obj.get("event") == "result":
            res = obj.get("result") or {}
            if isinstance(res, dict):
                if res.get("error"):
                    message = str(res["error"])
                elif res.get("status") not in (None, "SUCCESS"):
                    message = str(res["status"])
    if message:
        message = " ".join(message.split())
        if len(message) > 300:
            message = message[:297] + "..."
    return message or None


# What claude prints when --resume names a session it does not have.
_NO_SESSION_TEXT = "No conversation found with session ID"


def parse_session_id(log_path: Path) -> Optional[str]:
    """The claude, cursor or agy session/conversation ID a stream-json log
    reports, or None.

    Every claude and cursor event carries session_id, and every agy event
    carries conversation_id; the init event opens the log and the result
    event closes it, so the head and the tail are enough.
    """
    try:
        with open(log_path, errors="replace") as f:
            head = f.read(65536)
    except OSError:
        return None
    for text in (head, _read_tail(log_path, 65536)):
        for line in text.splitlines():
            if '"session_id"' not in line and '"conversation_id"' not in line:
                continue
            try:
                obj = json.loads(line)
            except json.JSONDecodeError:
                continue
            if not isinstance(obj, dict):
                continue
            if obj.get("session_id"):
                return obj["session_id"]
            if obj.get("conversation_id"):
                return obj["conversation_id"]
            for key in ("result", "step_update"):
                sub = obj.get(key)
                if isinstance(sub, dict) and sub.get("conversation_id"):
                    return sub["conversation_id"]
    return None


RUNS_SUBDIR = "runs"
_RUN_SEQ = iter(range(1, 1 << 62))
_RUN_SEQ_LOCK = threading.Lock()


def new_run_id() -> str:
    """<start time>.<pid>, plus a sequence number after the first in
    one process, so no two invocations ever share a run directory."""
    with _RUN_SEQ_LOCK:
        seq = next(_RUN_SEQ)
    run_id = f"{time.strftime('%Y%m%d-%H%M%S')}.{os.getpid()}"
    return run_id if seq == 1 else f"{run_id}-{seq}"


def reviewed_label(change) -> str:
    """What a review run looked at: "ps<N> <sha12>" or "commit <sha12>"."""
    if change.patchset:
        return f"ps{change.patchset} {change.sha[:12]}"
    return f"commit {change.sha[:12]}"


def artifact_tag(mode: str) -> str:
    """Filename/manifest-key suffix separating review modes.

    Full-mode artifacts keep their historical unsuffixed names; other
    modes are namespaced so a light run never overwrites or
    supersedes a full run's results for the same change+patchset.
    """
    return "" if mode == "full" else f"-{mode}"


@dataclass
class ReviewResult:
    change: ResolvedChange
    status: str
    mode: str = "full"
    findings: int = 0
    severity: Optional[str] = None
    model: Optional[str] = None
    agent: str = DEFAULT_AGENT
    effort: Optional[str] = None
    # "<lens model>/<lens effort>" for a --lenses review, else None
    lenses: Optional[str] = None
    tokens: Optional[int] = None
    cost_usd: Optional[float] = None
    duration: float = 0.0
    json_path: Optional[Path] = None
    markdown_path: Optional[Path] = None
    memory_path: Optional[Path] = None
    memory_updated: bool = False
    memory_reviews: Optional[int] = None
    session_id: Optional[str] = None
    session_options: Optional[dict] = None
    log_path: Optional[Path] = None
    error: Optional[str] = None
    telemetry: Optional[dict] = None
    # One entry per attempt that stalled (see stall_point)
    stalls: list = field(default_factory=list)
    # The agent whose provider refused the review, when this result is
    # its rerun on BatchConfig.fallback_agent
    fallback_from: Optional[str] = None
    # The manifest's "validation" record when --validate ran (validate.py)
    validation: Optional[dict] = None
    # The manifest's "conflicts" record when --conflicts ran (conflicts.py)
    conflicts: Optional[dict] = None
    # The run directory this review's artifacts were written to; None
    # for a result whose artifacts sit in the results directory itself
    run_dir: Optional[Path] = None
    metadata_path: Optional[Path] = None
    invalid_path: Optional[Path] = None


@dataclass
class BatchConfig:
    repo: Path
    results_dir: Path
    worktrees_dir: Path
    prompts_dir: Path = Path.home() / "review-prompts" / "kernel"
    jobs: int = 5
    timeout: int = DEFAULT_TIMEOUT
    # Kill a review whose log has not grown for this many seconds (0:
    # never), and start it once more unless stall_retry is off
    stall_timeout: float = DEFAULT_STALL_TIMEOUT
    stall_retry: bool = True
    keep_worktrees: bool = False
    mode: str = "full"
    agent: str = DEFAULT_AGENT
    model: Optional[str] = None
    effort: Optional[str] = None
    # When set, the lreview-db directory: reviews read their per-change
    # memory document before analyzing and rewrite it afterwards
    memory_db: Optional[Path] = None
    # With memory_db and the claude agent: fork and continue the
    # session recorded in the memory document instead of starting cold
    resume: bool = True
    # Start the agent with only what a review uses (agents.LEAN_*)
    lean: bool = False
    # claude, full mode: put the protocol and the files it always loads
    # in the system prompt and the commit in the first message
    preload: bool = False
    # Review a commit with Lustre-change: trailers, or a change off
    # upstream master that matches one on master, as a backport
    backport: bool = False
    # full mode: lenses feed the reviewer (lenses.py), as subagents on
    # claude and agy and run by lreview for the other agents;
    # lens_model None means the review's own model, lens_plan is one of
    # lenses.LENS_PLANS
    lenses: bool = False
    lens_plan: str = "auto"
    lens_model: Optional[str] = None
    lens_effort: Optional[str] = None
    # Beside each Gerrit review: `gerrit conflicts` on the change, and on
    # a collision a report for the review's message (conflicts.py)
    conflicts: bool = False
    # Added to the agent's environment (e.g. lreview bench's offline PATH)
    env: dict = field(default_factory=dict)
    agent_args: list[str] = field(default_factory=list)
    # claude and cursor: permission rules for an allowlist run (see
    # expand_allowed_tools), each in its agent's syntax. Empty:
    # --dangerously-skip-permissions (claude) or --force (cursor).
    allowed_tools: list[str] = field(default_factory=list)
    # cursor and agy: deny rules (lreview bench offline)
    denied_tools: list[str] = field(default_factory=list)
    # A review the provider's safety classifier refuses
    # (_PROVIDER_REFUSAL_RE) runs once more on this agent, with
    # fallback_model (None: that agent's default)
    fallback_agent: Optional[str] = None
    fallback_model: Optional[str] = None
    # --validate: after each review, show the selected findings on
    # ltvm VMs (validate.py); None: no validation
    validate: Optional[Any] = None
    # Names this invocation's directory under results_dir/runs
    run_id: Optional[str] = None

    @property
    def run_dir(self) -> Path:
        return self.results_dir / RUNS_SUBDIR / self.run_id

    def __post_init__(self) -> None:
        if self.run_id is None:
            self.run_id = new_run_id()
        # git -C <repo> resolves relative paths against the repo, not
        # our cwd — always hand git absolute paths.
        self.repo = Path(self.repo).expanduser().resolve()
        self.results_dir = Path(self.results_dir).expanduser().resolve()
        self.worktrees_dir = Path(self.worktrees_dir).expanduser().resolve()
        self.prompts_dir = Path(self.prompts_dir).expanduser().resolve()
        get_agent(self.agent)  # fail fast on unknown agents
        if self.allowed_tools and self.agent not in ("claude", "cursor"):
            raise ValueError("--allow-tool needs the claude or cursor agent")
        for rule in self.allowed_tools:
            if self.agent == "claude" and "," in rule:
                raise ValueError(f"--allow-tool rule has a comma: {rule}")
        # A model that cannot do the requested effort only fails once
        # codex is running, after the worktree is built — check here,
        # before anything expensive happens.
        validate_selection(self.agent, self.model, self.effort)
        if self.mode not in REVIEW_MODES:
            raise ValueError(
                f"mode must be one of {REVIEW_MODES}, got {self.mode!r}")
        if self.fallback_agent:
            get_agent(self.fallback_agent)
        if self.lenses:
            from .lenses import validate_lens_options
            err = validate_lens_options(self.agent, self.mode,
                                        self.lens_model, self.lens_effort,
                                        self.lens_plan)
            if err:
                raise ValueError(err)
            if self.agent != "agy":
                validate_selection(self.agent,
                                   self.lens_model or self.model,
                                   self.lens_effort)
        if self.jobs < 1:
            raise ValueError(f"jobs must be >= 1, got {self.jobs}")
        if self.validate is not None:
            # The validator is always a claude session, whatever agent
            # ran the review.
            validate_selection("claude", self.validate.model,
                               self.validate.effort)
        if self.stall_timeout < 0:
            raise ValueError(
                f"stall_timeout must be >= 0, got {self.stall_timeout}")


def review_prompt(config: BatchConfig,
                  change: Optional[ResolvedChange] = None,
                  session=None,
                  worktree: Optional[Path] = None) -> str:
    """The instruction that initiates a review.

    This is the review-prompts README quick-start form (also what its
    own kernel/scripts automation uses) — a plain prompt referencing
    review-core.md by absolute path; the wording "deep dive
    regression analysis" is deliberate, per the README it gets better
    prompt compliance than calling it a review. The worktree's HEAD
    is the patch, so "the top commit" needs no SHA.

    In light mode the instruction references the bundled
    light-prompt.md instead — one focused pass, with the review-prompts
    directory passed along so the driver can load lustre-style.md.

    With memory enabled, the prompt additionally points at the
    memory-protocol instructions and the change's memory document.
    Resuming a session, it first says where the code is now: the
    conversation remembers the previous run's worktree, which is gone.

    A change with a --since focus gets a closing section that limits
    the review to what changed from the earlier version.

    A port gets the backport rules, so only reviews of ports pay for
    them. They stay out of preload_file(): reviews share that file.
    """
    if getattr(change, "provider", None) == "github":
        # GitHub PR reviews use their own prompt and output contract
        # (review-result.json); --mode and --memory do not apply.
        return (f"Using {config.prompts_dir}/review-core.md, run a deep dive "
                f"regression analysis of the complete pull request range "
                f"{change.base_sha}...{change.sha}. Read the full range, not just HEAD. "
                f"Write {REVIEW_RESULT_NAME} version 1 with message and findings; inline "
                "findings must name added PR lines, while commit-message and general findings "
                "use location_kind commit_message or summary with null path and line.")
    preloaded = _preloading(config, change)
    if preloaded:
        prompt = ("Run a deep dive regression analysis of the top commit "
                  "of the git repository in the current directory, "
                  "following the Lustre Patch Analysis Protocol in your "
                  "system prompt")
    elif config.mode == "light":
        prompt = (f"Using the prompt {LIGHT_PROMPT_PATH} run a light "
                  "regression review of the top commit; the "
                  "review-prompts knowledge directory is "
                  f"{config.prompts_dir}")
    else:
        prompt = (f"Using the prompt {config.prompts_dir}/review-core.md "
                  "run a deep dive regression analysis of the top commit")
    if config.memory_db is not None and change is not None:
        from .memory import MEMORY_PROMPT_PATH, ensure_doc
        doc = ensure_doc(config.memory_db, change)
        now = (f"patchset {change.patchset} ({change.sha[:12]})"
               if change.patchset else f"commit {change.sha[:12]}")
        prompt += (f". Additionally follow the instructions in "
                   f"{MEMORY_PROMPT_PATH} — your review memory "
                   f"document for this change is {doc}; you are "
                   f"reviewing {now}")
        if session is not None:
            prompt = (f"This continues your earlier review of this "
                      f"change, which looked at {session.reviewed}. That "
                      f"run's worktree is gone: the code is now checked "
                      f"out in {worktree}, at {now}. Review it again: "
                      + prompt)
    focus = getattr(change, "since", None)
    if focus is not None:
        from .since import focus_prompt
        prompt += ".\n\n" + focus_prompt(focus, change.sha)
    upstreams = getattr(change, "backport", None)
    if upstreams:
        from .backport import backport_prompt
        prompt += ".\n\n" + backport_prompt(upstreams)
    if getattr(change, "gates", ""):
        prompt += ".\n\n" + change.gates.rstrip().rstrip(".")
    if config.lenses and not preloaded:
        from .lenses import task_text
        prompt += (".\n\nThe protocol has one more task for this review, "
                   "between TASK 1C and Task 2:\n\n"
                   + task_text(config.prompts_dir,
                               agent=config.agent).rstrip().rstrip("."))
    if config.mode == "full" and not preloaded:
        prompt += ".\n\n" + CLOSING_NOTE
    if preloaded and worktree is not None:
        prompt += commit_text(worktree)
    if preloaded and config.agent in ("codex", "cursor", "agy"):
        # The protocol first: the same text leads every review's prompt,
        # so the provider's prefix cache shares it between them.
        prompt = preload_file(config).read_text() + "\n\n" + prompt
    return prompt


# lreview reads the review from the two files and never the closing
# message, which the protocol asks to be a summary: about a tenth of a
# review's time and output went into writing it.
CLOSING_NOTE = (
    "Nothing reads your final message: lreview takes the review from "
    "the files.  Write ./gerrit-review.json (when there are regressions) "
    "and ./review-metadata.json in a single tool call, and check both "
    "with `python3 -m json.tool` in that same call.  In place of the "
    "protocol's OUTPUT FORMAT summary, end with the single line "
    "`FINAL REGRESSIONS FOUND: <number>`.")


# What the protocol loads for every review, in its order.  Preloading
# them saves the agent the round trips, and it skips none of them.
PRELOAD_FILES = ("review-core.md", "technical-patterns.md",
                 "subsystem/build.md", "lustre-commit-message.md",
                 "lustre-style.md", "subsystem/subsystem.md")
# A command-line argument past 128KB fails to exec; leave the commit
# out of the prompt well before that.
PRELOAD_COMMIT_LIMIT = 96 * 1024


def _preloading(config: BatchConfig, change) -> bool:
    return (config.preload and config.mode == "full"
            and config.agent in ("claude", "codex", "cursor", "agy")
            and getattr(change, "provider", None) != "github")


def _prompt_on_stdin(config: BatchConfig, change) -> bool:
    """codex, cursor and agy have no system-prompt file: the preloaded
    protocol leads the first message, which goes in on stdin."""
    return (config.agent in ("codex", "cursor", "agy")
            and _preloading(config, change))


def preload_file(config: BatchConfig) -> Path:
    """The protocol and its always-loaded files as one system-prompt
    file.  It is the same for every review with the same prompts, so
    concurrent reviews share its prompt cache."""
    parts = [
        "# Lustre review protocol (preloaded by lreview)\n\n"
        f"The prompt directory is {config.prompts_dir}. The protocol "
        "(review-core.md) and the files it always loads are included "
        "below exactly as they are there; they are already loaded, so "
        "do not read them again. Load every other file the protocol "
        "calls for from the prompt directory, as it directs.\n"]
    if config.lenses:
        parts[0] += ("For this review lreview adds TASK 1D to "
                     "review-core.md below; it is not in the file.\n")
    for name in PRELOAD_FILES:
        text = (config.prompts_dir / name).read_text()
        if config.lenses and name == "review-core.md":
            from .lenses import with_task
            text = with_task(text, config.prompts_dir, agent=config.agent,
                             plan=config.lens_plan)
        parts.append(f"\n\n======== {name} ========\n\n{text}")
    parts.append(f"\n\n======== lreview ========\n\n{CLOSING_NOTE}\n")
    content = "".join(parts)
    import hashlib
    digest = hashlib.sha256(content.encode()).hexdigest()[:12]
    dest = config.results_dir / f".preload-{digest}.md"
    if not dest.exists():
        dest.write_text(content)
    return dest


def commit_text(worktree: Path) -> str:
    """The commit under review, for the first message."""
    try:
        shown = subprocess.run(
            ["git", "-C", str(worktree), "show", "--stat", "--patch",
             "--format=fuller", "HEAD"],
            capture_output=True, text=True, timeout=60).stdout
    except (OSError, subprocess.TimeoutExpired):
        return ""
    if not shown:
        return ""
    if len(shown.encode()) > PRELOAD_COMMIT_LIMIT:
        return (".\n\nThe commit is too large to include here; read it "
                "with git show HEAD.")
    return (".\n\nThe commit follows, as git show --stat --patch "
            "--format=fuller HEAD prints it; there is no need to show it "
            "again.\n\n" + shown)


def compaction_settings(doc: Optional[Path] = None,
                        upstreams: Optional[list] = None) -> str:
    """Claude settings for one review: when the conversation is
    compacted, a SessionStart hook puts the memory instructions and
    the backport rules back."""
    text = "The conversation was compacted."
    if doc is not None:
        from .memory import MEMORY_PROMPT_PATH
        text += (f" Before continuing the "
                 f"review, re-read the memory protocol {MEMORY_PROMPT_PATH} "
                 f"and your review memory document {doc}, and keep saving "
                 f"your notes to that document as the protocol says.")
    if upstreams:
        from .backport import compaction_note
        text += " " + compaction_note(upstreams)
    return json.dumps({"hooks": {"SessionStart": [{
        "matcher": "compact",
        "hooks": [{"type": "command", "command": "echo " + shlex.quote(text)}],
    }]}})


def plugin_settings(config: BatchConfig) -> Optional[str]:
    """--settings that keep the user's plugins out of a lean claude
    review, or None."""
    if not (config.lean and config.agent == "claude"):
        return None
    from .agents import plugins_off_settings
    off = plugins_off_settings()
    return json.dumps(off) if off else None


def expand_allowed_tools(config: BatchConfig,
                         worktree: Optional[Path]) -> list[str]:
    """Return the allowlist rules with the placeholders filled in.

    {worktree} is the review worktree and {prompts} is the prompts
    directory, both absolute. A Read or Edit rule takes an absolute
    path with a leading "//", so "Edit(/{worktree}/**)" lets the agent
    write only inside its worktree.
    """
    wt_text = str(worktree) if worktree is not None else ""
    out = []
    for rule in config.allowed_tools:
        if "{worktree}" in rule and not wt_text:
            raise ValueError(f"no worktree for the rule {rule}")
        out.append(rule.replace("{worktree}", wt_text)
                   .replace("{prompts}", str(config.prompts_dir)))
    return out


def build_agent_cmd(config: BatchConfig,
                    change: Optional[ResolvedChange] = None,
                    session=None,
                    worktree: Optional[Path] = None) -> list[str]:
    """Headless review command for the configured agent.

    All agents receive the same instruction prompt; claude runs with
    stream-json output (events appear in the log as they happen, so
    the log doubles as a liveness/token signal — text mode buffers
    everything until the end).
    """
    spec = get_agent(config.agent)
    doc = None
    if (config.memory_db is not None and change is not None
            and getattr(change, "provider", None) != "github"):
        from .memory import ensure_doc
        doc = ensure_doc(config.memory_db, change)
    upstreams = getattr(change, "backport", None)
    settings = {}
    if doc or upstreams:
        settings.update(json.loads(compaction_settings(doc, upstreams)))
    settings.update(json.loads(plugin_settings(config) or "{}"))
    return spec.build_cmd(
        config.model, config.effort, config.agent_args,
        review_prompt(config, change, session, worktree),
        resume=session.session_id if session is not None else None,
        settings=json.dumps(settings) if settings else None, lean=config.lean,
        system_file=(str(preload_file(config))
                     if _preloading(config, change)
                     and config.agent == "claude" else None),
        prompt_on_stdin=_prompt_on_stdin(config, change),
        allowed_tools=expand_allowed_tools(config, worktree),
        denied_tools=config.denied_tools,
        worktree=worktree, **lens_args(config, worktree))


def lens_args(config: BatchConfig, worktree: Optional[Path] = None) -> dict:
    """build_cmd arguments for a --lenses review (claude only): the Agent
    tool and the lens agent type, its prompt carrying this review's commit.
    agy loads its lens agent from <worktree>/.agents/agents/lens.md."""
    if not config.lenses or config.agent != "claude":
        return {}
    from .lenses import LENS_REVIEW_TOOLS, agents_json, commit_diff
    return {"extra_tools": LENS_REVIEW_TOOLS,
            "agents": agents_json(config.lens_model or config.model,
                                  config.lens_effort, commit_diff(worktree))}


LENS_ENV = {"CLAUDE_CODE_DISABLE_BACKGROUND_TASKS": "1"}


def lens_env(config: BatchConfig) -> dict:
    """Environment for a --lenses review: Agent calls block until the
    lens returns, so the reviewer waits for the lenses instead of
    working alongside them."""
    if not config.lenses or config.agent != "claude":
        return {}
    return dict(LENS_ENV)


def external_lenses(config: BatchConfig) -> bool:
    """Whether lreview runs this review's lenses itself (run_lenses):
    the agent has no subagent lreview can define."""
    from .lenses import NATIVE_LENS_AGENTS
    return config.lenses and config.agent not in NATIVE_LENS_AGENTS


def lenses_mid_review(config: BatchConfig) -> bool:
    """Whether the reviewer stops after TASK 1C for lreview to run the
    lenses on its list, and is then resumed (codex, cursor).  The other
    external agents get their lenses before the reviewer starts."""
    from .lenses import RESUME_LENS_AGENTS
    return config.lenses and config.agent in RESUME_LENS_AGENTS


def resume_id(agent: str, log_path: Path) -> Optional[str]:
    """The session to resume a review in: codex's thread id from its
    thread.started event, else parse_session_id."""
    if agent != "codex":
        return parse_session_id(log_path)
    try:
        with open(log_path, errors="replace") as f:
            for line in f:
                if '"thread.started"' not in line:
                    continue
                try:
                    obj = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if isinstance(obj, dict) and obj.get("thread_id"):
                    return obj["thread_id"]
    except OSError:
        pass
    return None


def _add_usage(total: tuple, more: tuple) -> tuple:
    tokens, cost = total
    if more[0]:
        tokens = (tokens or 0) + more[0]
    if more[1] is not None:
        cost = (cost or 0) + more[1]
    return tokens, cost


# The lenses lreview runs get at most this share of the review's
# timeout; the reviewer has the rest.
LENS_TIMEOUT_SHARE = 0.5


def lens_log_path(log_path: Path, lens: str) -> Path:
    """A lens's log beside the review's, named so that nothing taking
    kreview-*.log picks it up."""
    return log_path.with_suffix(f".lens-{lens}.jsonl")


def run_lenses(config: BatchConfig, change, worktree_dir: Path,
               log_path: Path, extra_env: dict,
               changes: Optional[str] = None,
               runs: Optional[list] = None) -> tuple:
    """Run the lens reviewers at once, each a headless run of the
    review's agent that writes its LENS file in the worktree, and wait
    for them.  runs are the LensRuns the reviewer planned; without them
    the commit's size decides.  changes is the reviewer's TASK 1C list,
    when it wrote one.  A lens
    that fails or runs out of time leaves no file; the reviewer is told
    to go on without it.  Returns the lenses' (tokens, cost), either
    possibly None."""
    from .lenses import (LENS_OUTPUT_DIR, commit_diff, external_lens_prompt,
                         runs_by_size)
    spec = get_agent(config.agent)
    (worktree_dir / LENS_OUTPUT_DIR).mkdir(exist_ok=True)
    diff = commit_diff(worktree_dir)
    if not runs:
        runs = runs_by_size(config.lens_plan, diff)
    on_stdin = config.agent in ("codex", "cursor")
    timeout = max(1.0, config.timeout * LENS_TIMEOUT_SHARE)

    def one(lens_run) -> tuple:
        lens = lens_run.name
        lens_log = lens_log_path(log_path, lens)
        prompt = external_lens_prompt(lens_run, config.prompts_dir,
                                      worktree_dir, diff, changes)
        stdin_path = None
        if on_stdin:
            stdin_path = lens_log.with_suffix(".prompt.md")
            stdin_path.write_text(prompt)
        cmd = spec.build_cmd(
            config.lens_model or config.model, config.lens_effort,
            config.agent_args, prompt, lean=config.lean,
            prompt_on_stdin=on_stdin,
            allowed_tools=expand_allowed_tools(config, worktree_dir),
            denied_tools=config.denied_tools, worktree=worktree_dir)
        try:
            rc = _run_agent(cmd, worktree_dir, lens_log, timeout,
                            extra_env, stdin_path)
            outcome = "done" if rc == 0 else f"exited {rc}"
        except subprocess.TimeoutExpired:
            outcome = f"timed out after {int(timeout)}s"
        except OSError as exc:
            outcome = f"failed: {exc}"
        if not (worktree_dir / LENS_OUTPUT_DIR / f"LENS-{lens}.json").is_file():
            outcome += ", no LENS file of that name"
        return lens, outcome, parse_final_usage(lens_log)

    _log(f"[{change.slug}] running {len(runs)} lens reviewer(s): "
         + ", ".join(r.name for r in runs))
    with ThreadPoolExecutor(max_workers=len(runs)) as pool:
        done = list(pool.map(one, runs))
    usage = (None, None)
    for _, _, more in done:
        usage = _add_usage(usage, more)
    _log(f"[{change.slug}] lenses: "
         + "; ".join(f"{lens} {outcome}" for lens, outcome, _ in done))
    return usage


def _review_until_lenses(config: BatchConfig, change, worktree_dir: Path,
                         log_path: Path, extra_env: dict, run, cmd,
                         stdin_path):
    """codex and cursor: run the reviewer up to TASK 1C, run the lenses
    on the list it wrote, and return the command that resumes it, with
    the (tokens, cost) spent so far.  A reviewer that did not stop for
    the lenses has done its review: its log becomes the review's, and
    the command returned is None, with that run's exit code."""
    from .lenses import (CHANGES_NAME, LENS_OUTPUT_DIR,
                         RESUME_AFTER_LENSES, read_plan)
    first_log = log_path.with_suffix(".before-lenses.jsonl")
    try:
        rc = run(cmd, stdin_path, first_log)
    except (ReviewStalled, subprocess.TimeoutExpired):
        first_log.replace(log_path)
        raise
    changes = worktree_dir / LENS_OUTPUT_DIR / CHANGES_NAME
    thread = resume_id(config.agent, first_log)
    if rc != 0 or not changes.is_file() or not thread:
        _log(f"[{change.slug}] note: the reviewer did not stop for the "
             "lenses; its run is the review")
        first_log.replace(log_path)
        return None, rc, (None, None)
    runs = None
    if config.lens_plan == "auto":
        runs = read_plan(worktree_dir)
        if runs is None:
            _log(f"[{change.slug}] note: no usable lens plan from the "
                 "reviewer; planning by the commit's size")
    usage = _add_usage(parse_final_usage(first_log),
                       run_lenses(config, change, worktree_dir, log_path,
                                  extra_env, changes.read_text(
                                      errors="replace"), runs))
    _log(f"[{change.slug}] resuming the reviewer")
    resume = get_agent(config.agent).build_cmd(
        config.model, config.effort, config.agent_args,
        RESUME_AFTER_LENSES, resume=thread, lean=config.lean,
        allowed_tools=expand_allowed_tools(config, worktree_dir),
        denied_tools=config.denied_tools, worktree=worktree_dir)
    return resume, None, usage


def lens_label(config: BatchConfig) -> Optional[str]:
    """How the lenses ran, for the results: "<model>/<effort>" (or the
    subagent model tier for agy), with the plan unless it is auto."""
    if not config.lenses:
        return None
    plan = "" if config.lens_plan == "auto" else f"/{config.lens_plan}"
    if config.agent == "agy":
        return (config.lens_model or "inherit") + plan
    return (f"{config.lens_model or config.model or 'default'}/"
            f"{config.lens_effort or 'default'}{plan}")


def attach_backport(config: BatchConfig, change: ResolvedChange) -> None:
    """Mark a port for a backport review. A failure leaves a normal
    review: the trailers are a hint, not a reason to skip the review."""
    if not config.backport or getattr(change, "provider", None) == "github":
        return
    from .backport import detect
    try:
        change.backport = detect(config.repo, change.sha, change)
    except Exception as exc:  # noqa: BLE001 - see above
        _log(f"[{change.slug}] warning: backport check failed: {exc}")
    if change.backport:
        missing = sum(1 for u in change.backport if u.sha is None)
        unmarked = any(u.unmarked for u in change.backport)
        _log(f"[{change.slug}] backport review, "
             f"{len(change.backport)} upstream change(s)"
             + (f", {missing} not found" if missing else "")
             + (", NO Lustre-change trailers" if unmarked else ""))


def attach_gates(config: BatchConfig, change: ResolvedChange) -> None:
    """Look up the test version gates a change adds. As a hint: a failure
    leaves the review without it."""
    if getattr(change, "provider", None) == "github":
        return
    from .gates import gate_facts
    try:
        change.gates = gate_facts(config.repo, change,
                                  getattr(change, "backport", None))
    except Exception as exc:  # noqa: BLE001 - see above
        _log(f"[{change.slug}] warning: version gate check failed: {exc}")


def prepare_worktree(config: BatchConfig, change: ResolvedChange) -> Path:
    """Fetch the change (if needed) and create its review worktree.

    The directory name carries the pid so concurrent lreview
    invocations reviewing the same change never remove each other's
    live worktrees.
    """
    # The repository's own remotes for the project first: a private
    # project refuses the anonymous URL, which stays as the fallback.
    urls = [change.fetch_url()]
    if getattr(change, "base_url", None) and getattr(change, "project", None):
        urls = wt.gerrit_remote_urls(config.repo, change.base_url,
                                     change.project) + urls
    if not wt.commit_exists(config.repo, change.sha):
        wt.fetch_change(config.repo, urls, change.ref)
        if not wt.commit_exists(config.repo, change.sha):
            raise wt.GitError(
                f"fetched {change.ref} but {change.sha} still missing")
    if getattr(change, "base_sha", None) and not wt.commit_exists(config.repo, change.base_sha):
        wt.fetch_change(config.repo, urls, change.base_sha)
        if not wt.commit_exists(config.repo, change.base_sha):
            raise wt.GitError(f"fetched base {change.base_sha} but it is still missing")
    dest = config.worktrees_dir / f"kreview_{change.slug}.{os.getpid()}"
    if dest.exists():
        wt.remove_worktree(config.repo, dest)
        if dest.exists():
            shutil.rmtree(dest)
    # Clear registrations whose directories are gone (e.g. a worktree
    # deleted out-of-band), which would otherwise fail the add forever.
    wt.prune_worktrees(config.repo)
    wt.add_worktree(config.repo, dest, change.sha)
    if config.agent == "agy":
        try:
            scrub_agy_worktree(dest)
        except Exception:
            wt.remove_worktree(config.repo, dest)
            raise
    return dest


def count_findings(spec: dict) -> int:
    """The findings that need action. A comment with unresolved: false
    is a note: it gets posted, but it does not count."""
    entries = spec.get("findings")
    if not isinstance(entries, list):
        comments = spec.get("comments") or {}
        entries = (sum(comments.values(), []) if isinstance(comments, dict)
                   else comments)
    return sum(1 for entry in entries if entry.get("unresolved", True))


def short_model_name(text: str) -> Optional[str]:
    """Reduce a model id / Assisted-by line to a short model name."""
    lower = text.lower()
    for name in _MODEL_NAMES:
        if name in lower:
            return name
    return None


def detect_model(log_path: Optional[Path],
                 configured: Optional[str] = None) -> Optional[str]:
    """Best-effort short name of the model that ran the review.

    An explicit --model wins; otherwise the "model" field of the
    stream-json init event (start of the log) is used, falling back to
    the review's own "Assisted-by: <agent>:<model>" output line.
    """
    if configured:
        return short_model_name(configured) or configured[:40]
    if not log_path:
        return None
    try:
        raw = log_path.read_text(errors="replace")
    except OSError:
        return None

    match = _MODEL_JSON_RE.search(raw[:8000])
    if match:
        short = short_model_name(match.group(1))
        if short:
            return short

    for line in reversed(raw[-8000:].splitlines()):
        if "assisted-by:" in line.lower():
            short = short_model_name(line)
            if short:
                return short
            tail = line.rsplit(":", 1)[-1].strip()
            return tail[:40] or None
    if match:
        return match.group(1)[:40]
    return None


# A running review quiet this long says so on the status line
QUIET_NOTE_SECONDS = 120


def _quiet_for(log_path: Path) -> float:
    """Seconds since the review's log last grew."""
    try:
        return max(0.0, time.time() - log_path.stat().st_mtime)
    except OSError:
        return 0.0


class ProgressTracker:
    """Tracks running reviews and maintains the live status line.

    On a TTY the line is redrawn in place every few seconds (and
    immediately when a review starts or finishes); otherwise it is
    printed as a plain line once per PROGRESS_INTERVAL.
    """

    def __init__(self, total: int):
        self.total = total
        self.done = 0
        self._running: dict[str, tuple[float, Path]] = {}
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._thread: Optional[threading.Thread] = None

    def start(self, slug: str, log_path: Path) -> None:
        with self._lock:
            self._running[slug] = (time.monotonic(), log_path)
        self._refresh()

    def finish(self, slug: str) -> None:
        with self._lock:
            self._running.pop(slug, None)
            self.done += 1
        self._refresh()

    def status_line(self) -> Optional[str]:
        with self._lock:
            if not self._running:
                return None
            now = time.monotonic()
            parts = []
            for slug, (started, log_path) in sorted(self._running.items()):
                part = f"{slug} {_elapsed(now - started)}"
                tokens = live_token_count(log_path)
                if tokens is not None:
                    part += f" {format_tokens(tokens)} tok"
                else:
                    try:
                        part += f" {log_path.stat().st_size // 1024}KB"
                    except OSError:
                        pass
                quiet = _quiet_for(log_path)
                if quiet >= QUIET_NOTE_SECONDS:
                    part += f" quiet {_elapsed(quiet)}"
                parts.append(part)
            return (f"running: {', '.join(parts)} | "
                    f"done {self.done}/{self.total}")

    def _refresh(self) -> None:
        line = self.status_line()
        if line:
            console.status(console.color("dim", line))
        else:
            console.clear_status()

    def _heartbeat(self) -> None:
        interval = (TTY_PROGRESS_INTERVAL if console.is_tty
                    else PROGRESS_INTERVAL)
        while not self._stop.wait(interval):
            self._refresh()

    def __enter__(self) -> "ProgressTracker":
        self._thread = threading.Thread(target=self._heartbeat, daemon=True)
        self._thread.start()
        return self

    def __exit__(self, *exc) -> None:
        self._stop.set()
        if self._thread:
            self._thread.join(timeout=5)
        console.clear_status()


# Sent once, in the same session, to a claude review that ended with
# neither file: some clean reviews (mostly --since ones) say the
# protocol asks for review-metadata.json and then do not write it.
METADATA_NUDGE = (
    "You ended the review without writing ./review-metadata.json.  "
    "lreview reads the review only from the files, and counts a review "
    "without that file as failed, clean or not.  Write it now as the "
    "protocol specifies, and ./gerrit-review.json as well if you found "
    "regressions.  Do not review the commit again.")
_METADATA_NUDGE_TIMEOUT = 600


def _ask_for_metadata(config: BatchConfig, change, log_path: Path,
                      worktree_dir: Path, extra_env: dict):
    """Resume a claude, cursor or agy review that ended without
    review-metadata.json and ask for the file once.

    Returns that turn's (tokens, cost_usd), or None when it could not
    be asked.  The turn has its own log beside the review's, named so
    that nothing taking kreview-*.log for a review picks it up.
    """
    if config.agent not in ("claude", "cursor", "agy"):
        return None
    session_id = parse_session_id(log_path)
    if not session_id:
        return None
    nudge_log = log_path.with_suffix(".metadata-nudge.jsonl")
    # The same allowlist as the review: without one, claude skips
    # permissions and cursor runs --force.
    cmd = get_agent(config.agent).build_cmd(
        config.model, config.effort, config.agent_args, METADATA_NUDGE,
        resume=session_id, lean=config.lean,
        settings=plugin_settings(config),
        system_file=(str(preload_file(config))
                     if _preloading(config, change)
                     and config.agent == "claude" else None),
        allowed_tools=expand_allowed_tools(config, worktree_dir),
        denied_tools=config.denied_tools,
        worktree=worktree_dir)
    _log(f"[{change.slug}] note: the review ended without "
         f"{METADATA_JSON_NAME}; asking for it once")
    try:
        _run_agent(cmd, worktree_dir, nudge_log,
                   min(config.timeout, _METADATA_NUDGE_TIMEOUT), extra_env,
                   stall_timeout=config.stall_timeout)
    except (subprocess.TimeoutExpired, ReviewStalled, OSError) as exc:
        _log(f"[{change.slug}] warning: asking for {METADATA_JSON_NAME} "
             f"failed: {exc}")
        return None
    return parse_final_usage(nudge_log)


class ReviewStalled(Exception):
    """The agent wrote nothing to its log for the stall limit."""

    def __init__(self, silent_s: float):
        super().__init__(f"no output for {int(silent_s)}s")
        self.silent_s = silent_s


def _run_agent(cmd: list[str], cwd: Path, log_path: Path,
               timeout: float, extra_env: Optional[dict] = None,
               stdin_path: Optional[Path] = None,
               stall_timeout: float = 0) -> int:
    """Run the agent in its own process group; kill the whole group on
    timeout so MCP servers / hook children don't outlive the review.

    Raises subprocess.TimeoutExpired after the group is killed, or
    ReviewStalled when stall_timeout is set and the log has not grown
    for that long.
    """
    with open(log_path, "w") as log_file:
        env = os.environ.copy()
        # The reviewer needs its own agent credentials only. GitHub
        # credentials belong to the parent poster and must never reach
        # an agent or its shell tools.
        env.pop("GH_TOKEN", None); env.pop("GITHUB_TOKEN", None)
        if os.environ.get("CI"):
            env.setdefault("CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC", "1")
        env.update(extra_env or {})
        stdin = open(stdin_path, "rb") if stdin_path else subprocess.DEVNULL
        proc = subprocess.Popen(
            cmd,
            cwd=str(cwd),
            stdin=stdin,
            stdout=log_file,
            stderr=subprocess.STDOUT,
            start_new_session=True,
            env=env,
        )
        if stdin_path:
            stdin.close()
        with _RUNNING_PGIDS_LOCK:
            _RUNNING_PGIDS[proc.pid] = Path(cwd).resolve()
        try:
            return _wait_for_agent(proc, log_file, timeout, stall_timeout)
        except (subprocess.TimeoutExpired, ReviewStalled):
            try:
                os.killpg(proc.pid, signal.SIGTERM)
            except ProcessLookupError:
                pass
            try:
                proc.wait(timeout=_KILL_GRACE_SECONDS)
            except subprocess.TimeoutExpired:
                try:
                    os.killpg(proc.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
                proc.wait()
            kill_stragglers([Path(cwd).resolve()])
            raise
        finally:
            with _RUNNING_PGIDS_LOCK:
                _RUNNING_PGIDS.pop(proc.pid, None)


def _wait_for_agent(proc, log_file, timeout: float,
                    stall_timeout: float) -> int:
    """Wait for the agent to exit, watching its log for progress."""
    if not stall_timeout:
        return proc.wait(timeout=timeout)
    deadline = time.monotonic() + timeout
    poll = min(5.0, max(0.05, stall_timeout / 10))
    last_size = -1
    last_growth = time.monotonic()
    while True:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise subprocess.TimeoutExpired(proc.args, timeout)
        try:
            return proc.wait(timeout=min(poll, remaining))
        except subprocess.TimeoutExpired:
            pass
        size = os.fstat(log_file.fileno()).st_size
        now = time.monotonic()
        if size != last_size:
            last_size, last_growth = size, now
        elif now - last_growth >= stall_timeout:
            raise ReviewStalled(now - last_growth)


def stall_point(log_path: Path) -> dict:
    """What a stalled review was waiting on, from its event log.

    Returns {"waiting_on": "start" | "tool" | "model", "detail": text}:
    "start" when the agent wrote no event at all, "tool" when a tool
    call (a codex command, a claude tool use, a cursor tool_call) was
    issued and never
    answered, naming the newest such call, else "model".
    """
    try:
        with open(log_path, errors="replace") as f:
            lines = f.read().splitlines()
    except OSError:
        lines = []
    pending: dict = {}
    last = None
    for line in lines:
        try:
            obj = json.loads(line)
        except json.JSONDecodeError:
            continue
        if not isinstance(obj, dict) or (not obj.get("type")
                                         and not obj.get("event")):
            continue
        agy_event = obj.get("event")
        if agy_event:
            if agy_event == "step_update":
                su = obj.get("step_update")
                if isinstance(su, dict) and su.get("step_type") in ("tool", "subagent"):
                    key = f"agy:{su.get('step_index')}"
                    if su.get("state") == "ACTIVE":
                        from .telemetry import _describe, agy_tool
                        name, params, _ = agy_tool(su)
                        pending[key] = "tool " + _describe(name, params)
                    else:
                        pending.pop(key, None)
            last = obj
            continue
        kind = obj["type"]
        item = obj.get("item") if isinstance(obj.get("item"), dict) else {}
        if kind == "item.started" and item.get("id"):
            what = item.get("command") or item.get("type") or "a tool call"
            pending[item["id"]] = f"command {' '.join(str(what).split())}"
        elif kind == "item.completed" and item.get("id"):
            pending.pop(item["id"], None)
        elif kind == "tool_call" and obj.get("call_id"):
            if obj.get("subtype") == "started":
                from .telemetry import _describe, cursor_tool
                name, args, _ = cursor_tool(obj)
                pending[obj["call_id"]] = "tool " + _describe(name, args)
            else:
                pending.pop(obj["call_id"], None)
        message = obj.get("message")
        content = (message.get("content")
                   if isinstance(message, dict) else None)
        for block in content if isinstance(content, list) else ():
            if not isinstance(block, dict):
                continue
            if block.get("type") == "tool_use" and block.get("id"):
                from .telemetry import _describe
                pending[block["id"]] = "tool " + _describe(
                    block.get("name") or "?", block.get("input"))
            elif block.get("type") == "tool_result":
                pending.pop(block.get("tool_use_id"), None)
        last = obj
    if last is None:
        return {"waiting_on": "start",
                "detail": "the agent wrote no events at all"}
    if pending:
        detail = list(pending.values())[-1]
        if len(detail) > 200:
            detail = detail[:197] + "..."
        return {"waiting_on": "tool", "detail": detail}
    if last.get("event"):
        kind = last["event"]
        su = last.get("step_update")
        if isinstance(su, dict) and su.get("step_type"):
            kind += f" {su['step_type']}"
        return {"waiting_on": "model",
                "detail": f"no tool call was running; the last event was {kind}"}
    item = last.get("item") if isinstance(last.get("item"), dict) else {}
    kind = last["type"]
    if item.get("type"):
        kind += f" {item['type']}"
    elif last.get("subtype"):
        kind += f" {last['subtype']}"
    elif isinstance(last.get("message"), dict):
        blocks = last["message"].get("content")
        if isinstance(blocks, list) and blocks:
            kinds = {b.get("type") for b in blocks if isinstance(b, dict)}
            kind += " " + "/".join(sorted(k for k in kinds if k))
    return {"waiting_on": "model",
            "detail": f"no tool call was running; the last event was {kind}"}


def stall_error(stalls: list, stall_timeout: float) -> str:
    """The error a review that stalled for good reports."""
    last = stalls[-1]
    error = (f"no output for {last['silent_s']}s "
             f"(--stall-timeout {int(stall_timeout)}), waiting on "
             f"{_STALL_WAITING[last['waiting_on']]}: {last['detail']}")
    if len(stalls) > 1:
        error += (f"; the first attempt stalled too, after "
                  f"{stalls[0]['silent_s']}s")
    return error


_STALL_WAITING = {"start": "the agent to start",
                  "tool": "a tool call",
                  "model": "the model"}


def _collect_json(source: Path, dest: Path, validate=None):
    """Load and copy a JSON artifact; returns (spec, error).

    Output that does not parse or that `validate` rejects is kept as
    dest.invalid, never under dest: an earlier run's manifest entry
    may name dest, and `post` would send whatever is there.
    """
    try:
        spec = json.loads(source.read_text())
    except (json.JSONDecodeError, OSError) as exc:
        try:
            shutil.copy(source, dest.with_suffix(".invalid"))
        except OSError:
            pass
        return None, str(exc)
    if not isinstance(spec, dict):
        try:
            shutil.copy(source, dest.with_suffix(".invalid"))
        except OSError:
            pass
        return None, f"expected a JSON object, got {type(spec).__name__}"
    if validate is not None:
        try:
            validate(spec)
        except Exception as exc:  # noqa: BLE001 - any rejection
            try:
                shutil.copy(source, dest.with_suffix(".invalid"))
            except OSError:
                pass
            return None, str(exc)
    try:
        shutil.copy(source, dest)
    except OSError as exc:
        return None, str(exc)
    return spec, None


def run_log_path(config: BatchConfig, change: ResolvedChange) -> Path:
    """Per-run log file, named for the run (start time and pid, so
    concurrent invocations reviewing the same change never share a
    log). Every run's log is preserved — they are the only ground
    truth for comparing runs — and summary.json records which log
    belongs to the current entry."""
    return (config.results_dir /
            f"kreview-{change.slug}{artifact_tag(config.mode)}"
            f"-{config.run_id}.log")


def run_review(
    config: BatchConfig,
    change: ResolvedChange,
    worktree_dir: Path,
    log_path: Optional[Path] = None,
    session=None,
) -> ReviewResult:
    """Run one headless kreview in its worktree and collect the output."""
    stalls: list = []
    result = _run_review(config, change, worktree_dir, log_path, session,
                         stalls)
    result.stalls = stalls
    return result


def _run_review(config, change, worktree_dir, log_path, session,
                stalls: list) -> ReviewResult:
    tag = artifact_tag(config.mode)
    json_prefix = ("review-result"
                   if getattr(change, "provider", None) == "github"
                   else "gerrit-review")
    if log_path is None:
        log_path = run_log_path(config, change)
    if config.agent == "cursor" and config.allowed_tools:
        write_cursor_permissions(
            worktree_dir, expand_allowed_tools(config, worktree_dir),
            config.denied_tools)
    if config.agent == "agy" and config.denied_tools:
        write_agy_offline_hooks(worktree_dir)
    if config.agent == "agy" and config.lenses:
        from .lenses import commit_diff, write_agy_lens_agent
        write_agy_lens_agent(worktree_dir, config.lens_model,
                             commit_diff(worktree_dir))
    extra_env = {**get_agent(config.agent).env(config.lean),
                 **lens_env(config), **config.env}
    start = time.monotonic()
    # What the lenses and a reviewer's run before them spent
    side_usage = (None, None)
    if external_lenses(config) and not lenses_mid_review(config):
        side_usage = run_lenses(config, change, worktree_dir, log_path,
                                extra_env)
    cmd = build_agent_cmd(config, change, session, worktree_dir)
    stdin_path = None
    if _prompt_on_stdin(config, change):
        prompt_body = review_prompt(config, change, session, worktree_dir)
        if config.agent == "agy":
            stdin_path = log_path.with_suffix(".prompt.jsonl")
            stdin_path.write_text(
                json.dumps({"event": "user",
                            "message": {"content": prompt_body}}) + "\n")
        else:
            stdin_path = log_path.with_suffix(".prompt.md")
            stdin_path.write_text(prompt_body)

    def run(cmd, stdin_path=None, log=None) -> int:
        left = max(1.0, config.timeout - (time.monotonic() - start))
        return _run_agent(cmd, worktree_dir, log or log_path, left,
                          extra_env, stdin_path, config.stall_timeout)

    _log(f"[{change.slug}] {console.color('cyan', 'review started')}: "
         f"{change.subject[:60]}")
    returncode = None
    try:
        if lenses_mid_review(config):
            cmd, returncode, side_usage = _review_until_lenses(
                config, change, worktree_dir, log_path, extra_env, run,
                cmd, stdin_path)
            stdin_path = None
        while returncode is None:
            try:
                returncode = run(cmd, stdin_path)
                if (session is not None and returncode != 0
                        and _NO_SESSION_TEXT in _read_tail(log_path, 4096)):
                    _log(f"[{change.slug}] note: Claude could not resume "
                         f"session {session.session_id}; starting a fresh "
                         "one")
                    session = None
                    cmd = build_agent_cmd(config, change, None,
                                          worktree_dir)
                    returncode = run(cmd)
                break
            except ReviewStalled as exc:
                stall = stall_point(log_path)
                stall["silent_s"] = int(exc.silent_s)
                stall["tokens"] = live_token_count(log_path)
                stalls.append(stall)
                left = config.timeout - (time.monotonic() - start)
                if (len(stalls) > 1 or not config.stall_retry
                        or left < 2 * config.stall_timeout):
                    raise
                # The stalled attempt's log is kept beside the review's,
                # named so that nothing taking kreview-*.log picks it up.
                kept = log_path.with_suffix(".stalled.jsonl")
                try:
                    log_path.replace(kept)
                    stall["log"] = kept.name
                except OSError:
                    pass
                _remove_artifacts(worktree_dir,
                                  keep_lenses=external_lenses(config))
                _log(f"[{change.slug}] {console.color('yellow', 'STALLED')}"
                     f" after {stall['silent_s']}s without output, waiting "
                     f"on {_STALL_WAITING[stall['waiting_on']]} "
                     f"({stall['detail']}); starting it once more")
    except ReviewStalled:
        duration = time.monotonic() - start
        error = stall_error(stalls, config.stall_timeout)
        _log(f"[{change.slug}] {console.color('red', 'STALLED')} "
             f"({error}), see {log_path}")
        return ReviewResult(
            change, STATUS_STALLED, mode=config.mode, duration=duration,
            log_path=log_path, model=detect_model(log_path, config.model),
            tokens=live_token_count(log_path), error=error)
    except subprocess.TimeoutExpired:
        duration = time.monotonic() - start
        _log(f"[{change.slug}] {console.color('red', 'TIMEOUT')} "
             f"after {int(duration)}s")
        return ReviewResult(
            change, STATUS_TIMEOUT, mode=config.mode, duration=duration,
            log_path=log_path,
            model=detect_model(log_path, config.model),
            tokens=live_token_count(log_path),
            error=f"timed out after {config.timeout}s")
    except OSError as exc:
        return ReviewResult(
            change, STATUS_FAILED, mode=config.mode,
            duration=time.monotonic() - start,
            log_path=log_path, model=detect_model(None, config.model),
            error=str(exc))

    duration = time.monotonic() - start
    model = detect_model(log_path, config.model)
    tokens, cost_usd = parse_final_usage(log_path)
    if tokens is None:
        tokens = live_token_count(log_path)
    tokens, cost_usd = _add_usage((tokens, cost_usd), side_usage)
    review_json = worktree_dir / (REVIEW_RESULT_NAME if getattr(change, "provider", None) == "github" else REVIEW_JSON_NAME)
    metadata_json = worktree_dir / METADATA_JSON_NAME
    asked_for_metadata = False
    if (returncode == 0 and not review_json.is_file()
            and not metadata_json.is_file()
            and getattr(change, "provider", None) != "github"):
        usage = _ask_for_metadata(config, change, log_path, worktree_dir,
                                  extra_env)
        if usage is not None:
            asked_for_metadata = True
            more_tokens, more_cost = usage
            if more_tokens:
                tokens = (tokens or 0) + more_tokens
            if more_cost is not None:
                cost_usd = (cost_usd or 0) + more_cost

    memory_doc = None
    if (config.memory_db is not None
            and getattr(change, "provider", None) != "github"):
        from .memory import ensure_doc
        try:
            memory_doc = ensure_doc(config.memory_db, change)
        except OSError:
            pass

    from .lenses import PREEXISTING_JSON_NAME, record_preexisting
    preexisting = worktree_dir / PREEXISTING_JSON_NAME
    if preexisting.is_file():
        n = record_preexisting(preexisting, config.results_dir,
                               f"{change.slug}{tag}", change.slug, change.sha)
        if n:
            _log(f"[{change.slug}] {n} pre-existing issue(s) recorded in "
                 f"{config.results_dir / 'pre-existing.jsonl'}")

    # review-metadata.json is written for every completed analysis;
    # collect it (best effort) and use it as the completion marker.
    run_dir = config.run_dir
    run_dir.mkdir(parents=True, exist_ok=True)
    severity = None
    metadata_path = None
    if metadata_json.is_file():
        metadata_path = run_dir / f"review-metadata-{change.slug}{tag}.json"
        metadata, _ = _collect_json(metadata_json, metadata_path)
        if metadata:
            severity = metadata.get("issue-severity-score")
        else:
            metadata_path = None

    stats = _elapsed(duration)
    if tokens is not None:
        stats += f", {format_tokens(tokens)} tok"
    if cost_usd is not None:
        stats += f", ${cost_usd:.2f}"

    if not review_json.is_file():
        if returncode != 0:
            error = f"{config.agent} exited {returncode}"
            reason = agent_error(log_path)
            if reason:
                error += f": {reason}"
                if _PROVIDER_REFUSAL_RE.search(reason):
                    error += (" (the model provider refused the review; "
                              "lreview cannot change that, but a rerun "
                              "or another --agent may get through)")
                if _LOGIN_FAILURE_RE.search(reason):
                    if not _LOGIN_FAILED.is_set():
                        _log(f"{config.agent} cannot sign in; no further "
                             "review will start (log in again and rerun)")
                    _LOGIN_FAILED.set()
                elif _USAGE_LIMIT_RE.search(reason):
                    if not _LOGIN_FAILED.is_set():
                        _log(f"{config.agent} reached its usage limit; no "
                             "further review will start (rerun after the "
                             "reset)")
                    _LOGIN_FAILED.set()
            _log(f"[{change.slug}] {console.color('red', 'FAILED')} "
                 f"({error}), see {log_path}")
            return ReviewResult(
                change, STATUS_FAILED, mode=config.mode, duration=duration,
                log_path=log_path, model=model, tokens=tokens,
                cost_usd=cost_usd, error=error)
        if getattr(change, "provider", None) == "github":
            # A PR review writes review-result.json even when clean;
            # review-metadata.json alone is the Gerrit contract, which
            # the review-core.md prompt can lead the agent to follow.
            error = f"no {REVIEW_RESULT_NAME} produced"
            if (worktree_dir / REVIEW_JSON_NAME).is_file():
                error += f" (the agent wrote {REVIEW_JSON_NAME} instead)"
            _log(f"[{change.slug}] {console.color('red', 'FAILED')} — "
                 f"{error}, see {log_path}")
            return ReviewResult(
                change, STATUS_FAILED, mode=config.mode, duration=duration,
                log_path=log_path, model=model, tokens=tokens,
                cost_usd=cost_usd, error=error)
        if not metadata_json.is_file():
            _log(f"[{change.slug}] {console.color('red', 'FAILED')} — "
                 f"review did not complete (no {METADATA_JSON_NAME}), "
                 f"see {log_path}")
            return ReviewResult(
                change, STATUS_FAILED, mode=config.mode, duration=duration,
                log_path=log_path, model=model, tokens=tokens,
                cost_usd=cost_usd,
                error=f"no {METADATA_JSON_NAME} produced — review did not "
                      "run to completion"
                      + (", nor when asked again" if asked_for_metadata
                         else ""))
        # Publishing a clean review (publish_result) drops the
        # change's earlier findings JSON from the results directory.
        markdown_path = None
        try:
            markdown_path = write_review_markdown(
                run_dir, change, None, severity=severity,
                model=model, tokens=tokens, cost_usd=cost_usd,
                duration=duration, memory=memory_doc, tag=tag)
        except Exception as exc:  # noqa: BLE001 - the report is a
            # convenience; never fail the review over it
            _log(f"[{change.slug}] warning: markdown report failed: {exc}")
        _log(f"[{change.slug}] {console.color('green', 'clean')} — "
             f"no findings ({stats})")
        return ReviewResult(
            change, STATUS_CLEAN, mode=config.mode, severity=severity,
            model=model,
            tokens=tokens, cost_usd=cost_usd, duration=duration,
            markdown_path=markdown_path, log_path=log_path,
            run_dir=run_dir, metadata_path=metadata_path)

    dest_json = run_dir / f"{json_prefix}-{change.slug}{tag}.json"
    validate = None
    if getattr(change, "provider", None) == "github":
        def validate(spec):
            validate_review_result(spec, worktree_dir, change.base_sha,
                                   change.sha)
    spec, error = _collect_json(review_json, dest_json, validate)
    if spec is None:
        _log(f"[{change.slug}] {console.color('red', 'INVALID JSON')} "
             f"output: {error}")
        invalid = dest_json.with_suffix(".invalid")
        return ReviewResult(
            change, STATUS_INVALID_JSON, mode=config.mode,
            duration=duration,
            log_path=log_path, model=model, tokens=tokens,
            cost_usd=cost_usd, error=error, run_dir=run_dir,
            metadata_path=metadata_path,
            invalid_path=invalid if invalid.is_file() else None)

    findings = count_findings(spec)
    markdown_path = None
    try:
        markdown_path = write_review_markdown(
            run_dir, change, spec, severity=severity,
            model=model, tokens=tokens, cost_usd=cost_usd,
            duration=duration, memory=memory_doc, tag=tag)
    except Exception as exc:  # noqa: BLE001 - the report is a
        # convenience; never fail the review over it
        _log(f"[{change.slug}] warning: markdown report failed: {exc}")

    severity_color = {"urgent": "red", "high": "red",
                      "medium": "yellow"}.get(severity or "", "green")
    severity_note = (
        f", severity {console.color(severity_color, severity)}"
        if severity else "")
    _log(f"[{change.slug}] "
         f"{console.color('yellow', f'{findings} finding(s)')}"
         f"{severity_note} ({stats}) -> {dest_json.name}")
    return ReviewResult(
        change, STATUS_FINDINGS, mode=config.mode, findings=findings,
        severity=severity,
        model=model, tokens=tokens, cost_usd=cost_usd, duration=duration,
        json_path=dest_json, markdown_path=markdown_path,
        log_path=log_path, run_dir=run_dir, metadata_path=metadata_path)


def _refusal_fallback(config: BatchConfig,
                      result: ReviewResult) -> Optional[BatchConfig]:
    """The config to review again with when the provider's safety
    classifier refused this review and a different fallback agent is
    set, else None.  The rerun keeps the review's mode and scope but
    none of the first agent's own settings (model, effort, arguments,
    lenses), which need not apply to the other agent."""
    fallback = config.fallback_agent
    if (not fallback or fallback == config.agent
            or result.status != STATUS_FAILED
            or not _PROVIDER_REFUSAL_RE.search(result.error or "")):
        return None
    import dataclasses
    return dataclasses.replace(
        config, agent=fallback, model=config.fallback_model, effort=None,
        agent_args=[], lenses=False, lens_model=None, lens_effort=None,
        allowed_tools=(config.allowed_tools
                       if fallback in ("claude", "cursor") else []),
        fallback_agent=None, fallback_model=None)


def _review_and_cleanup(
    config: BatchConfig,
    change: ResolvedChange,
    worktree_dir: Path,
    tracker: Optional[ProgressTracker] = None,
    cleanup: bool = True,
) -> ReviewResult:
    """Worker wrapper: never lets an exception escape into the pool."""
    if _LOGIN_FAILED.is_set():
        return ReviewResult(change, STATUS_FAILED, mode=config.mode,
                            agent=config.agent, effort=config.effort,
                            error="not started: the agent could not sign "
                                  "in, or reached its usage limit, earlier "
                                  "in this run")
    log_path = run_log_path(config, change)
    if tracker:
        tracker.start(change.slug, log_path)

    memory_path = None
    memory_before = None
    # GitHub PR reviews use their own prompt/output contract and have
    # no Gerrit Change-Id — the review memory does not apply to them.
    if (config.memory_db is not None
            and getattr(change, "provider", None) != "github"):
        from .memory import ensure_doc
        try:
            memory_path = ensure_doc(config.memory_db, change)
            # content comparison, not mtime — filesystem timestamp
            # granularity can lump a fast run into one tick
            memory_before = memory_path.read_bytes()
        except OSError as exc:
            _log(f"[{change.slug}] warning: memory doc unavailable: {exc}")

    session = None
    if memory_path is not None and config.agent == "claude" and config.resume:
        from .agents import claude_session_exists
        from .memory import read_session
        session = read_session(memory_path, config.mode)
        if session is not None and not claude_session_exists(
                session.session_id):
            _log(f"[{change.slug}] note: Claude no longer has session "
                 f"{session.session_id}; starting a fresh one from the "
                 "memory document")
            session = None
        elif session is not None:
            _log(f"[{change.slug}] resuming Claude session "
                 f"{session.session_id} ({session.reviewed})")

    conflict_check = None
    try:
        conflict_check = _start_conflicts(config, change, log_path)
        result = run_review(config, change, worktree_dir,
                            log_path=log_path, session=session)
        fallback = _refusal_fallback(config, result)
        if fallback is not None:
            _log(f"[{change.slug}] the provider refused the review on "
                 f"{config.agent}; reviewing it again with "
                 f"{fallback.agent}")
            _remove_artifacts(worktree_dir)
            refused_agent = config.agent
            config = fallback
            log_path = log_path.with_suffix(".fallback.log")
            result = run_review(config, change, worktree_dir,
                                log_path=log_path, session=None)
            result.fallback_from = refused_agent
        if tracker:
            tracker.finish(change.slug)
            tracker = None
        if config.validate is not None and result.status == STATUS_FINDINGS:
            result.validation = _validate(config, change, worktree_dir,
                                          result)
        if conflict_check is not None:
            record = conflict_check.join()
            conflict_check = None
            if result.status in (STATUS_FINDINGS, STATUS_CLEAN):
                result.conflicts = record
                _add_conflicts_markdown(result)
    except Exception as exc:  # noqa: BLE001 - one bad review must not
        # abort the batch or strand the other results
        _log(f"[{change.slug}] FAILED with unexpected error: {exc!r}")
        result = ReviewResult(change, STATUS_FAILED,
                              mode=config.mode, error=repr(exc))
    finally:
        if conflict_check is not None:
            conflict_check.join()   # never leave its session running
        if tracker:
            tracker.finish(change.slug)
        if cleanup and not config.keep_worktrees:
            wt.remove_worktree(config.repo, worktree_dir)

    result.agent = config.agent
    result.effort = config.effort
    result.lenses = lens_label(config)
    if config.agent == "claude" and result.log_path:
        result.session_id = parse_session_id(result.log_path)
        if result.session_id:
            from .session import session_options
            result.session_options = session_options(config, change)
    if result.log_path and result.log_path.is_file():
        result.telemetry = record_telemetry(config, result)
    if memory_path is not None:
        result.memory_path = memory_path
        try:
            result.memory_updated = (
                memory_path.read_bytes() != memory_before)
        except OSError:
            result.memory_updated = False
        if not result.memory_updated and result.status in (
                STATUS_FINDINGS, STATUS_CLEAN):
            _log(f"[{change.slug}] warning: the review did not update "
                 f"its memory document ({memory_path.name})")
        # Count completed -m iterations in the document itself; the
        # counter is bumped here (deterministically), never by the
        # agent, and only for runs that finished the analysis.
        if result.status in (STATUS_FINDINGS, STATUS_CLEAN):
            from .memory import bump_review_count
            try:
                result.memory_reviews = bump_review_count(
                    memory_path,
                    doc_includes_this_run=result.memory_updated)
            except OSError as exc:
                _log(f"[{change.slug}] warning: could not bump the "
                     f"memory review counter: {exc}")
            if result.session_id:
                from .memory import record_session
                try:
                    record_session(memory_path, config.mode,
                                   result.session_id, reviewed_label(change))
                except OSError as exc:
                    _log(f"[{change.slug}] warning: could not record the "
                         f"Claude session: {exc}")
    return result


def _validate(config: BatchConfig, change, worktree_dir: Path,
              result: ReviewResult) -> Optional[dict]:
    """Validate a review's findings on VMs (validate.py); None when no
    finding is in the selected classes.  A failed validation is a
    record with an error, never a failed review."""
    from .validate import validate_change
    if getattr(change, "provider", None) == "github":
        return None
    try:
        spec = (json.loads(result.json_path.read_text())
                if result.json_path else None)
    except (OSError, json.JSONDecodeError) as exc:
        _log(f"[{change.slug}] validation skipped: {exc}")
        return None
    try:
        return validate_change(config, config.validate, change,
                               worktree_dir, spec, config.mode)
    except Exception as exc:  # noqa: BLE001 - the review stands
        _log(f"[{change.slug}] validation FAILED: {exc!r}")
        return {"status": "failed", "error": repr(exc), "json": None,
                "counts": None, "posted": False}


def _add_conflicts_markdown(result: ReviewResult) -> None:
    """The landing conflicts report at the end of the review's
    Markdown report too."""
    from .conflicts import section
    text = section(result.conflicts)
    path = result.markdown_path
    if not text or path is None or not path.is_file():
        return
    try:
        with open(path, "a") as f:
            f.write(f"\n\n## Landing conflicts\n\n```\n{text}\n```\n")
    except OSError as exc:
        _log(f"[{result.change.slug}] warning: could not add the "
             f"landing conflicts to {path.name}: {exc}")


class _ConflictCheck:
    """The landing conflicts step (conflicts.py) in a thread of its own,
    started with the review: it needs nothing the review produces and
    never touches the review's worktree."""

    def __init__(self, config: BatchConfig, change, log_path: Path):
        self.record: Optional[dict] = None
        self._thread = threading.Thread(
            target=self._run, args=(config, change, log_path),
            name=f"conflicts-{change.slug}", daemon=True)
        self._thread.start()

    def _run(self, config, change, log_path) -> None:
        from . import conflicts
        # Not kreview-*.log, which stats and chat take for a review's log
        advisor_log = log_path.with_name(
            "conflicts-" + log_path.name.removeprefix("kreview-"))
        result_path = (config.run_dir / f"conflicts-{change.slug}"
                       f"{artifact_tag(config.mode)}.json")
        try:
            self.record = conflicts.run(config, change, advisor_log,
                                        result_path)
        except Exception as exc:  # noqa: BLE001 - the review stands
            _log(f"[{change.slug}] conflict check FAILED: {exc!r}")
            self.record = {"status": "error", "error": repr(exc),
                           "collisions": [], "report": None}

    def join(self) -> Optional[dict]:
        self._thread.join()
        return self.record


def _start_conflicts(config: BatchConfig, change,
                     log_path: Path) -> Optional[_ConflictCheck]:
    """Start the landing conflicts step for a change on Gerrit; None
    when it is off or does not apply."""
    from .conflicts import applies
    if not config.conflicts or not applies(change):
        return None
    return _ConflictCheck(config, change, log_path)


def record_telemetry(config: BatchConfig, result: ReviewResult):
    """Save where the review's time and money went beside its log, and
    return the summary the manifest keeps."""
    from .telemetry import write_telemetry
    from .prompts import _git_out
    run = {
        "mode": config.mode, "agent": config.agent, "model": config.model,
        "effort": config.effort, "lean": config.lean,
        "preload": config.preload, "lenses": lens_label(config),
        "memory": config.memory_db is not None,
        "since": getattr(result.change, "since", None) is not None,
        "prompts_rev": _git_out(config.prompts_dir, "rev-parse",
                                "--short=12", "HEAD"),
        "status": result.status, "findings": result.findings,
        "duration_s": round(result.duration, 1),
        "stalls": len(result.stalls),
    }
    try:
        summary = write_telemetry(
            result.log_path, telemetry_path(result.log_path), run)
    except Exception as exc:  # noqa: BLE001 - never fail a review on it
        _log(f"[{result.change.slug}] warning: telemetry failed: {exc}")
        return None
    if not summary:
        return None
    keep = ("wall_s", "model_s", "tool_s", "calls", "main_calls",
            "tool_calls", "starting_context", "peak_context", "split_usd",
            "tokens")
    compact = {k: summary.get(k) for k in keep}
    compact["categories_usd"] = {
        k: round(v.get("cost", 0), 4)
        for k, v in (summary.get("categories") or {}).items()}
    return compact


def telemetry_path(log_path: Path) -> Path:
    return log_path.with_suffix(".telemetry.json")


def _stash_stale_artifacts(config: BatchConfig, repo_dir: Path) -> None:
    """Move pre-existing review artifacts out of an in-place repo so a
    stale gerrit-review.json is never collected as this run's result."""
    from .lenses import PREEXISTING_JSON_NAME, lens_files
    for path in [repo_dir / name for name in
                 (REVIEW_JSON_NAME, REVIEW_RESULT_NAME, METADATA_JSON_NAME,
                  PREEXISTING_JSON_NAME)
                 ] + lens_files(repo_dir):
        if path.exists():
            dest = config.results_dir / f"stale-{os.getpid()}-{path.name}"
            shutil.move(str(path), dest)
            _log(f"note: moved pre-existing {path.name} from the repo "
                 f"to {dest}")


def _remove_artifacts(repo_dir: Path, keep_lenses: bool = False) -> None:
    """keep_lenses: leave the LENS files that lreview's own lenses
    wrote, for the reviewer started again after a stall."""
    from .lenses import LENS_OUTPUT_DIR, PREEXISTING_JSON_NAME, lens_files
    for path in [repo_dir / name for name in
                 (REVIEW_JSON_NAME, REVIEW_RESULT_NAME, METADATA_JSON_NAME,
                  PREEXISTING_JSON_NAME)
                 ] + ([] if keep_lenses else lens_files(repo_dir)):
        try:
            path.unlink()
        except OSError:
            pass
    try:  # only when the lenses left it empty
        (repo_dir / LENS_OUTPUT_DIR).rmdir()
    except OSError:
        pass


def run_batch(
    config: BatchConfig,
    changes: list[ResolvedChange],
    in_place: bool = False,
) -> list[ReviewResult]:
    """Prepare worktrees sequentially, then review in parallel.

    With in_place=True (single local review of the checked-out HEAD),
    the review runs directly in config.repo — no worktree is created
    or removed, and the generated artifact files are cleaned from the
    repo after collection.

    Results collected so far (including on KeyboardInterrupt) are
    always persisted to the summary manifest.
    """
    if in_place and len(changes) != 1:
        raise ValueError("in_place reviews take exactly one change")
    config.results_dir.mkdir(parents=True, exist_ok=True)
    # Every batch gets a run directory of its own, even one reusing a
    # config whose run has already written there
    while True:
        try:
            config.run_dir.mkdir(parents=True)
            break
        except FileExistsError:
            config.run_id = new_run_id()
    if not in_place and not config.keep_worktrees:
        stranded = wt.reap_orphan_worktrees(config.worktrees_dir)
        if stranded:
            _log(f"reaped {stranded} worktree(s) left by killed runs")

    # (change, directory, cleanup?) — in-place runs use the repo
    # itself and must never be removed
    prepared: list[tuple[ResolvedChange, Path, bool]] = []
    results: list[ReviewResult] = []
    # In-place agy --lenses writes .agents/agents/lens.md into config.repo;
    # snapshot any pre-existing file/symlink/dirs so finally restores them cleanly.
    in_place_lens_backup = None
    if in_place and config.agent == "agy" and config.lenses:
        from .lenses import AGY_LENS_AGENT_REL
        lens_path = config.repo / AGY_LENS_AGENT_REL
        if lens_path.is_symlink():
            prev = ("symlink", os.readlink(lens_path))
        elif lens_path.is_file():
            prev = ("file", lens_path.read_bytes())
        else:
            prev = None
        in_place_lens_backup = (
            lens_path,
            prev,
            [p for p in (lens_path.parent, lens_path.parent.parent)
             if not p.exists()],
        )
    for change in changes:
        if in_place:
            _stash_stale_artifacts(config, config.repo)
            attach_backport(config, change)
            attach_gates(config, change)
            prepared.append((change, config.repo, False))
            continue
        try:
            prepared.append(
                (change, prepare_worktree(config, change), True))
            attach_backport(config, change)
            attach_gates(config, change)
        except Exception as exc:  # noqa: BLE001 - record and continue
            _log(f"[{change.slug}] worktree setup failed: {exc}")
            results.append(ReviewResult(
                change, STATUS_FAILED, mode=config.mode,
                agent=config.agent, effort=config.effort,
                error=str(exc)))

    interrupted = False
    try:
        if prepared:
            pool = ThreadPoolExecutor(max_workers=config.jobs)
            with ProgressTracker(total=len(prepared)) as tracker:
                futures = [
                    pool.submit(
                        _review_and_cleanup, config, change, wtree,
                        tracker, cleanup)
                    for change, wtree, cleanup in prepared
                ]
                try:
                    for future in futures:
                        results.append(future.result())
                except KeyboardInterrupt:
                    interrupted = True
                    if config.validate is not None:
                        config.validate.cancel.set()
                    killed = kill_running_reviews()
                    _log(f"interrupted — killed {killed} running "
                         "review(s), cancelling pending ones")
                    pool.shutdown(wait=True, cancel_futures=True)
                    for future in futures:
                        if future.done() and not future.cancelled():
                            result = future.result()
                            if result not in results:
                                results.append(result)
                    raise
                finally:
                    if not interrupted:
                        pool.shutdown(wait=True)
                    if not config.keep_worktrees:
                        for _, wtree, cleanup in prepared:
                            if cleanup and wtree.exists():
                                wt.remove_worktree(config.repo, wtree)
                    if in_place:
                        _remove_artifacts(config.repo)
                        if in_place_lens_backup is not None:
                            lens_path, prev, created_dirs = in_place_lens_backup
                            if prev is not None:
                                kind, value = prev
                                try:
                                    lens_path.unlink()
                                except OSError:
                                    pass
                                if kind == "symlink":
                                    lens_path.symlink_to(value)
                                else:
                                    lens_path.write_bytes(value)
                            else:
                                try:
                                    lens_path.unlink()
                                except OSError:
                                    pass
                                for d in created_dirs:
                                    try:
                                        d.rmdir()
                                    except OSError:
                                        pass
    finally:
        update_summary(config.results_dir, results, repo=config.repo)

    return results


def _publish_copy(src: Path, dest: Path) -> None:
    """Copy src over dest atomically, so a reader never sees half."""
    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp = dest.with_name(f".{dest.name}.{os.getpid()}.tmp")
    shutil.copyfile(src, tmp)
    os.replace(tmp, dest)


def publish_result(results_dir: Path, result: ReviewResult) -> None:
    """Copy a review's run-directory artifacts to the change-keyed
    names at the top of results_dir, the ones summary.json names and
    `post` and `render` read.  Called under the summary lock, so the
    published files and the manifest entry always come from the same
    run.  A clean review removes the change's earlier findings JSON;
    a review that produced nothing usable publishes nothing."""
    run_dir = result.run_dir
    if run_dir is None or result.status not in (
            STATUS_FINDINGS, STATUS_CLEAN, STATUS_INVALID_JSON):
        return
    change = result.change
    tag = artifact_tag(result.mode)

    def canonical(path: Path) -> Path:
        return results_dir / path.relative_to(run_dir)

    try:
        for path in (result.metadata_path, result.markdown_path,
                     result.json_path, result.invalid_path):
            if path is not None and path.is_file():
                _publish_copy(path, canonical(path))
        if result.validation:
            from .validate import publish_validation
            publish_validation(results_dir, run_dir, result.validation)
        if result.status == STATUS_CLEAN:
            prefix = ("review-result"
                      if getattr(change, "provider", None) == "github"
                      else "gerrit-review")
            stale = results_dir / f"{prefix}-{change.slug}{tag}.json"
            for path in (stale, stale.with_suffix(".invalid")):
                if path.exists():
                    path.unlink()
                    _log(f"[{change.slug}] note: removed superseded "
                         f"{path.name}")
    except (OSError, ValueError) as exc:
        _log(f"[{change.slug}] warning: could not publish the review to "
             f"{results_dir}: {exc}")


def update_summary(results_dir: Path, results: list[ReviewResult],
                   repo: Optional[Path] = None) -> None:
    """Merge results into the summary manifest (keyed by change).

    A posted flag survives a re-review of the same revision; a review
    of a newer patchset resets it but keeps a last_posted record so an
    earlier posted review is never silently forgotten.
    """
    if not results:
        return
    with locked_summary(results_dir) as summary:
        for result in results:
            change = result.change
            publish_result(results_dir, result)
            # Local reviews have no change number; key them by slug;
            # GitHub PRs by repo#number. Non-full modes are namespaced
            # (e.g. "64620-light") so a light run never replaces a
            # full run's manifest entry.
            key = (f"github:{change.project}#{change.number}"
                   if getattr(change, "provider", None) == "github"
                   else str(change.number) if change.number else change.slug)
            key += artifact_tag(result.mode)
            old = summary.get(key)

            entry = {
                "provider": getattr(change, "provider", "gerrit" if change.number else "local"),
                "number": change.number,
                "local": change.number is None,
                "mode": result.mode,
                "ref_name": getattr(change, "ref_name", None),
                "patchset": change.patchset,
                "sha": change.sha,
                "head_sha": change.sha,
                "base_sha": getattr(change, "base_sha", None),
                "repository": getattr(change, "project", None),
                "web_url": getattr(change, "url", None),
                "subject": change.subject,
                "base_url": change.base_url,
                "repo": str(repo) if repo else None,
                "since": ({"ref": change.since.ref, "sha": change.since.sha}
                          if getattr(change, "since", None) else None),
                "status": result.status,
                "findings": result.findings,
                "severity": result.severity,
                "model": result.model,
                "agent": result.agent,
                "effort": result.effort,
                "lenses": result.lenses,
                "tokens": result.tokens,
                "cost_usd": result.cost_usd,
                "duration_s": round(result.duration),
                "json": result.json_path.name if result.json_path else None,
                "markdown": (f"{result.markdown_path.parent.name}/"
                             f"{result.markdown_path.name}"
                             if result.markdown_path else None),
                "memory": (str(result.memory_path)
                           if result.memory_path else None),
                "memory_reviews": result.memory_reviews,
                "session": ({"id": result.session_id,
                             **(result.session_options or {})}
                            if result.session_id else None),
                "log": result.log_path.name if result.log_path else None,
                "run": (str(result.run_dir.relative_to(results_dir))
                        if result.run_dir
                        and result.run_dir.is_relative_to(results_dir)
                        else None),
                "telemetry": result.telemetry,
                "error": result.error,
                "stalls": result.stalls or None,
                "fallback_from": result.fallback_from,
                "validation": result.validation,
                "conflicts": result.conflicts,
                "posted": False,
                "reviewed_at": datetime.now(timezone.utc).isoformat(
                    timespec="seconds"),
            }

            if old and old.get("posted"):
                if old.get("sha") == change.sha:
                    entry["posted"] = True
                    entry["posted_at"] = old.get("posted_at")
                    entry["posted_prefix"] = old.get("posted_prefix")
                else:
                    entry["last_posted"] = {
                        "sha": old.get("sha"),
                        "patchset": old.get("patchset"),
                        "posted_at": old.get("posted_at"),
                    }

            # The Gerrit post `lreview post` would send, for a program
            # that posts the review itself.
            if (result.status in (STATUS_FINDINGS, STATUS_CLEAN)
                    and entry["provider"] != "github"):
                from .poster import post_name, report_post
                try:
                    report_post(results_dir, entry,
                                post_name(change.slug,
                                          artifact_tag(result.mode)))
                except Exception as exc:  # noqa: BLE001 - an error
                    # here would skip the save of the whole manifest
                    _log(f"[{change.slug}] warning: could not write the "
                         f"Gerrit post to {results_dir}: {exc}")

            summary[key] = entry
