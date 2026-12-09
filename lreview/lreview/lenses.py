"""Lens reviews (--lenses): five lenses feed the reviewer.

After categorising the change, the reviewer starts five subagents at
once, one per class of bug (lens.md). Each digs into its class across
the whole change and writes every candidate it cannot rule out to
review-context/LENS-<lens>.json; the reviewer verifies them all in the
protocol's own Task 2/3 and reports as usual. On lreview bench this
found more known bugs in one run than two or three ordinary runs
together, at the same precision (docs/lens-review-evaluation.md).

On claude the lenses run as the custom agent type "lens", defined per
review with --agents, so their model and effort are set here, apart from
the reviewer's.  The other agents have no subagent lreview can define
with its own model and effort, so lreview runs the five lenses itself,
as headless runs of the same agent.  On codex, cursor and agy, which
lreview can resume, the reviewer stops after TASK 1C and writes its list
of changed functions; lreview runs the lenses with that list and then
resumes the reviewer, the same order as on claude.  auggie, gemini and
opencode cannot be resumed by session, so their lenses run before the
reviewer starts, without a list.
"""

import json
import re
from pathlib import Path
from typing import Optional

from .defaults import AGY_LENS_MODEL

LENS_PROMPT_PATH = Path(__file__).resolve().parent / "lens.md"
# TASK 1D says "five": keep them in step.
LENSES = ("concurrency", "lifecycle", "data", "semantics", "build")
LENS_AGENT = "lens"
# The agents that start the lenses themselves, as subagents; lreview
# runs them for every other agent (run_lenses in runner.py).
NATIVE_LENS_AGENTS = ("claude",)
# The agents whose reviewer lreview stops after TASK 1C and resumes
# once the lenses have run on its list (RESUME_AFTER_LENSES).
RESUME_LENS_AGENTS = ("codex", "cursor", "agy")
# Where that reviewer writes its TASK 1C list for the lenses.
CHANGES_NAME = "CHANGES.md"
WAIT_LINE = "WAITING FOR LENSES"
RESUME_AFTER_LENSES = (
    "The five lenses have finished.  Continue the review from TASK 1D: "
    "read every ./review-context/LENS-*.json and settle each candidate "
    "as TASK 1D says, then carry on with Task 2 and the rest of the "
    "protocol, and write the output files as the first message asked.")
# What a lens runs with: it reads code and writes its LENS file.
LENS_TOOLS = ("Bash", "Read", "Write", "Grep", "Glob")
# What --lens-model took for agy when its lenses were subagents.  agy
# refuses them as the model of a run, so every lens would fail.
AGY_OLD_LENS_TIERS = ("inherit", "flash_lite", "flash", "pro")
# Tools the reviewer needs on top of the lean set: Agent starts the
# lenses; TodoWrite was in the measured setup.
LENS_REVIEW_TOOLS = ("Agent", "TodoWrite")
LENS_OUTPUT_DIR = "review-context"
DEFAULT_LENS_EFFORT = "medium"
# The commit's diff goes into the lens agent's prompt up to this size
# once JSON-escaped (a non-ASCII character takes up to 12 bytes); a
# larger one the lenses read themselves.  --agents is one argument,
# which Linux caps at 128 KiB.
INLINE_DIFF_MAX = 60_000

# The protocol section this task goes in front of.
TASK_2_HEADING = "### Task 2: Analyze the changes for regressions"


# How the reviewer settles a lens candidate.  On lreview bench it
# dropped much of what the lenses found with reasons it never checked.
SETTLE_RULES = """\
- Eliminate a candidate (ELIMINATED) only by pointing at what prevents
  it: the lock that is held, the check that runs first, the ordering that
  guarantees it, or the code that shows the claim is wrong.  "Low
  confidence", "speculative", "debug only", "unlikely" and "an existing
  pattern" are not reasons on their own.
- "Pre-existing" or "unchanged" needs the parent commit: read the code in
  `git show HEAD^:<file>` and compare it with what the patch does.  Code
  the patch adds, moves, reorders or calls from a new place is the
  patch's, even where similar code existed before; so is an old bug the
  patch makes reachable or more likely.  A real bug that the patch did
  none of this to is PRE-EXISTING, not ELIMINATED.
- An assumption about how the code is used ("no caller does that", "that
  configuration is not deployed") eliminates a candidate only when the
  code enforces it.
- A candidate you can neither confirm nor eliminate this way is
  UNSETTLED, not ELIMINATED.
- A candidate about a test script under `lustre/tests/` is CONFIRMED when
  the test can give a wrong result: it passes without exercising the
  change, fails in a configuration the test suite runs (interop with
  older servers or routers, for one), or carries on after its own setup
  failed.  The EXCLUSIONS rule on test scripts does not cover these.
"""

PREEXISTING_JSON_NAME = "pre-existing.json"

REPORTING = f"""\
Report CONFIRMED candidates as findings.  Report each UNSETTLED one as
`(minor)`, saying what the possible bug is and what could not be settled.
PRE-EXISTING bugs are not inline comments: list them at the end of the
`message` in gerrit-review.json under "Pre-existing issues (not
introduced by this change)", one line each with file:line, and also write
them to `./{PREEXISTING_JSON_NAME}` as
`{{"issues": [{{"file": ..., "line": ..., "function": ..., "claim": ...,
"evidence": ...}}]}}`.  Write gerrit-review.json for them even when they
are the only thing to report."""

def validate_lens_options(agent: str, mode: str,
                          lens_model: Optional[str] = None,
                          lens_effort: Optional[str] = None) -> Optional[str]:
    """Return an error string if a --lenses combination is unsupported,
    else None."""
    if mode != "full":
        return "--lenses needs --mode full"
    if agent == "agy" and lens_model in AGY_OLD_LENS_TIERS:
        return (f"--lens-model {lens_model} was an agy subagent tier; agy "
                "lenses now take a model name from 'agy models' (default "
                f"{AGY_LENS_MODEL})")
    return None


def task_text(prompts_dir: Path, agent: str = "claude") -> str:
    """TASK 1D: start the lenses, then settle what they find."""
    names = ", ".join(f"`{lens}`" for lens in LENSES)
    if agent in RESUME_LENS_AGENTS:
        head = f"""### TASK 1D: Specialist lenses (lreview runs them while you wait)

One reviewer carrying every check through every change misses bugs that a
focused pass finds.  Do this for every change, however small: the size of
a change says little about its bugs.  After TASK 1C, write your TASK 1C
list (the changed functions and their CHANGE categories) to
`./{LENS_OUTPUT_DIR}/{CHANGES_NAME}`, then end your turn at once with the
single line `{WAIT_LINE}`.  Do not start Task 2 and write no other
output file yet.  lreview then runs five specialist reviewers over this
commit, one per lens: {names}, each given your list, and resumes this
conversation when they have finished.  Each writes every candidate it
could not rule out to `./{LENS_OUTPUT_DIR}/LENS-<lens>.json`.  When you
are resumed, read every `./{LENS_OUTPUT_DIR}/LENS-*.json`.  A lens whose
file is missing or unreadable did not finish: say which in your summary
and go on.  A lens candidate is not evidence by itself and a lens's
silence proves nothing; still do your own Task 2 analysis.

"""
        skip_line = "\n"
    elif agent not in NATIVE_LENS_AGENTS:
        head = f"""### TASK 1D: Specialist lenses (already run)

One reviewer carrying every check through every change misses bugs that a
focused pass finds.  Before this review started, lreview ran five
specialist reviewers over this commit, one per lens: {names}.  Each
wrote every candidate it could not rule out to
`./{LENS_OUTPUT_DIR}/LENS-<lens>.json`.  After TASK 1C, read every
`./{LENS_OUTPUT_DIR}/LENS-*.json`.  A lens whose file is missing or
unreadable did not finish: say which in your summary and go on.  A lens
candidate is not evidence by itself and a lens's silence proves nothing;
still do your own Task 2 analysis.

"""
        skip_line = "\n"
    else:
        head = f"""### TASK 1D: Specialist lenses (mandatory when the Agent tool is available)

One reviewer carrying every check through every change misses bugs that a
focused pass finds.  Do this for every change, however small: the size of
a change says little about its bugs.  After TASK 1C, launch five specialist subagents **in a
single message** (five Agent tool calls, so they run in parallel), one per
lens: {names}.  Use
`subagent_type: "{LENS_AGENT}"` when that agent type exists, else the default.  Each
prompt says:

    Follow the lens instructions in your system prompt (if it has none,
    read {LENS_PROMPT_PATH} and follow that).
    Lens: <lens>
    Prompt directory: {prompts_dir}
    Commit: HEAD of the repository in <current directory>
    Output directory: <current directory>/{LENS_OUTPUT_DIR}
    Changed functions and CHANGE categories: <your TASK 1C list>

Give both directories as absolute paths.  While they run you have nothing
to wait on: when they return, read every
`./{LENS_OUTPUT_DIR}/LENS-*.json`.  A lens candidate is not evidence by
itself and a lens's silence proves nothing; still do your own Task 2
analysis.

"""
        skip_line = "\nIf the Agent tool is not available, skip this task.\n\n"
    settle = f"""Every candidate is a suspect bug for Task 2; treat it like one you found
yourself and verify it against the code in Task 2 and Task 3.  Lens
candidates are lost far more often by being dismissed than by being
wrong.  Settle each one on its own:

{SETTLE_RULES}
{REPORTING}

Before Task 3, list every candidate with its disposition:

    LENS DISPOSITIONS:
    - <lens> <n>: CONFIRMED | ELIMINATED (<file:line that prevents it>) |
      PRE-EXISTING (<HEAD^ file:line>) | UNSETTLED

then output:

    LENSES: <N> candidates from <M> lenses; <K> confirmed, <E> eliminated, <P> pre-existing, <U> unsettled
"""
    return head + settle + skip_line


def with_task(protocol: str, prompts_dir: Path, agent: str = "claude") -> str:
    """review-core.md with TASK 1D in front of Task 2, where it was
    measured; at the end when that heading has moved."""
    task = task_text(prompts_dir, agent=agent)
    if TASK_2_HEADING in protocol:
        return protocol.replace(TASK_2_HEADING, task + TASK_2_HEADING, 1)
    return protocol.rstrip("\n") + "\n\n" + task


def lens_prompt(commit_diff: Optional[str] = None) -> str:
    """The lens agent's system prompt: lens.md, and the commit's diff
    when it is small enough.  The five lenses of a review share it, so
    it is cached once instead of each lens reading the same files."""
    text = ("You are a specialist Lustre kernel code reviewer.  Follow "
            "these lens instructions exactly.\n\n"
            + LENS_PROMPT_PATH.read_text())
    if commit_diff and len(json.dumps(commit_diff)) <= INLINE_DIFF_MAX:
        text = text.replace(
            "1. `git show HEAD` and read the whole diff once.",
            "1. Read the whole diff once: it is at the end of these "
            "instructions (`git show HEAD`).", 1)
        text += ("\n\n## The commit under review (`git show HEAD`)\n\n"
                 "```\n" + commit_diff + "\n```\n")
    return text


def external_lens_prompt(lens: str, prompts_dir: Path, worktree: Path,
                         diff: Optional[str] = None,
                         changes: Optional[str] = None) -> str:
    """The whole prompt of a lens lreview runs itself: the lens agent's
    instructions, then the task the reviewer gives a lens subagent.
    changes is the reviewer's TASK 1C list; without one the lens takes
    every function the diff touches.  The shell finds the output path:
    lenses that typed out a long worktree path got a character wrong,
    and their file was lost."""
    lens_file = f"{LENS_OUTPUT_DIR}/LENS-{lens}.json"
    if changes and changes.strip():
        listed = ("Changed functions and CHANGE categories (the lead "
                  "reviewer's list):\n\n"
                  + "".join(f"        {line}\n"
                            for line in changes.strip().splitlines()))
    else:
        listed = ("Changed functions and CHANGE categories: none given; "
                  "take every function the diff adds,\n    removes or "
                  "changes, and decide each one's CHANGE category "
                  "yourself.\n")
    return (lens_prompt(diff) + f"""

## Your task

    Lens: {lens}
    Prompt directory: {prompts_dir}
    Commit: HEAD of the repository in {worktree}
    Output directory: ./{LENS_OUTPUT_DIR}
    """ + listed + f"""
Write your LENS file from the shell with the command below, in place of
the absolute path the instructions above ask for.  Leave the path as it
is; do not type it out.

```
cat > "$(git rev-parse --show-toplevel)/{_repo_prefix(worktree)}{lens_file}" <<'EOF'
<your JSON>
EOF
```

Only if the shell refuses the command, write {worktree}/{lens_file}
with a file tool.
""")


def _repo_prefix(worktree: Path) -> str:
    """Where worktree is below its repository's top: "" at the top, else
    "<dir>/" (an in-place review started in a subdirectory)."""
    import subprocess
    try:
        return subprocess.run(
            ["git", "-C", str(worktree), "rev-parse", "--show-prefix"],
            capture_output=True, text=True, timeout=60).stdout.strip()
    except (OSError, subprocess.SubprocessError):
        return ""


def commit_diff(worktree: Optional[Path]) -> Optional[str]:
    """`git show HEAD` in the review's worktree, None when unavailable."""
    if worktree is None:
        return None
    import subprocess
    try:
        r = subprocess.run(["git", "-C", str(worktree), "show", "HEAD"],
                           capture_output=True, timeout=60)
    except (OSError, subprocess.SubprocessError):
        return None
    if r.returncode != 0:
        return None
    return r.stdout.decode("utf-8", errors="replace")


def agents_json(model: Optional[str], effort: Optional[str],
                diff: Optional[str] = None) -> str:
    """claude --agents: the lens agent type with its model and effort;
    diff is the commit, for the lens prompt."""
    spec = {"description": "Specialist lens reviewer for one Lustre "
                           "commit; follows the lens instructions in its "
                           "prompt",
            "prompt": lens_prompt(diff),
            "tools": list(LENS_TOOLS)}
    if model:
        spec["model"] = model
    if effort:
        spec["effort"] = effort
    return json.dumps({LENS_AGENT: spec})


def lens_files(repo_dir: Path) -> list:
    """The lenses' files, and the reviewer's list for them."""
    out = repo_dir / LENS_OUTPUT_DIR
    return sorted(out.glob("LENS-*.json")) + (
        [out / CHANGES_NAME] if (out / CHANGES_NAME).is_file() else [])


def record_preexisting(path: Path, results_dir: Path, slug: str,
                       change_label: str, sha: str) -> int:
    """Keep the pre-existing bugs a review reported: a copy beside the
    review's other files, and one line each in pre-existing.jsonl, the
    database across reviews.  Each line has a key from file and
    function (the line when there is no function): reviews word the
    same bug differently, so the key finds reports about the same
    place and the claims tell them apart.  Returns how many were
    recorded."""
    import hashlib
    import time
    try:
        issues = json.loads(path.read_text()).get("issues") or []
    except (OSError, ValueError, AttributeError):
        return 0
    issues = [i for i in issues if isinstance(i, dict)]
    if not issues:
        return 0
    (results_dir / f"pre-existing-{slug}.json").write_text(
        json.dumps({"issues": issues}, indent=1))
    with open(results_dir / "pre-existing.jsonl", "a") as db:
        for i in issues:
            where = i.get("function") or f"line {i.get('line')}"
            key = hashlib.sha256(json.dumps(
                [i.get("file"), where]).encode()).hexdigest()[:16]
            db.write(json.dumps({"key": key, "change": change_label, "sha": sha,
                                 "date": time.strftime("%Y-%m-%d"), **i}) + "\n")
    return len(issues)


# What chat gets of a lens review at most; a review writes 6 KB on average.
DOSSIER_MAX = 60_000
_LENS_FILE_RE = re.compile(r"LENS-(%s)\.json" % "|".join(LENSES))
_HEREDOC_RE = re.compile(r"<<-?\s*['\"]?(\w+)['\"]?[^\n]*\n(.*?)\n\1\b", re.S)
_VERDICT_RE = re.compile(
    r"LENS DISPOSITIONS|^LENSES: |\b(?:CONFIRMED|ELIMINATED|PRE-EXISTING|"
    r"UNSETTLED)\b", re.M)


def dossier(log_path: Path) -> str:
    """What the lenses suspected and how the reviewer settled it, from
    a claude review's log; "" when the log has none.  The lenses' files
    themselves go with the review's worktree."""
    candidates: dict = {}
    verdicts: list = []
    try:
        lines = open(log_path, errors="replace")
    except OSError:
        return ""
    with lines:
        for line in lines:
            if "LENS" not in line and not _VERDICT_RE.search(line):
                continue
            try:
                event = json.loads(line)
            except ValueError:
                continue
            if not isinstance(event, dict) or event.get("type") != "assistant":
                continue
            for block in (event.get("message") or {}).get("content") or []:
                if event.get("parent_tool_use_id"):
                    if block.get("type") == "tool_use":
                        found = _lens_write(block.get("input") or {})
                        if found:
                            candidates[found[0]] = found[1]
                elif (block.get("type") == "text"
                        and _VERDICT_RE.search(block["text"])):
                    verdicts.append(block["text"].strip())
    parts = [f"### {lens}\n{candidates[lens]}"
             for lens in LENSES if lens in candidates]
    if not parts:
        return ""
    text = "## What the lenses suspected\n\n" + "\n\n".join(parts)
    text += "\n\n## How the reviewer settled it\n\n" + (
        "\n\n".join(verdicts) or "The review's log has no verdicts.")
    if len(text) > DOSSIER_MAX:
        text = text[:DOSSIER_MAX] + "\n[cut]"
    return text


def _lens_write(tool_input: dict) -> Optional[tuple]:
    """(lens, JSON text) when a lens's tool call writes its file."""
    if "file_path" in tool_input:
        where, text = tool_input["file_path"], tool_input.get("content")
    else:
        where = command = tool_input.get("command") or ""
        heredoc = _HEREDOC_RE.search(command)
        if heredoc:
            text = heredoc.group(2)
        else:  # echoed, or written by a script that holds the JSON
            text = (command[command.find("{"):command.rfind("}") + 1]
                    if "candidates" in command else None)
    match = _LENS_FILE_RE.search(where)
    if not match or not text:
        return None
    return match.group(1), text.strip()
