"""Lens reviews (--lenses): specialist lenses feed the reviewer.

There are five lenses, one per class of bug (lens.md). After
categorising the change, the reviewer plans them (--lens-plan auto): one
to five lens reviewers, which lenses each carries, and what it should
settle first. --lens-plan all gives every lens its own reviewer and
"one" gives them all to one. Each lens reviewer writes every candidate
it cannot rule out to review-context/LENS-<its lenses>.json; the
reviewer verifies them all in the
protocol's own Task 2/3 and reports as usual. On lreview bench this
found more known bugs in one run than two or three ordinary runs
together, at the same precision (docs/lens-review-evaluation.md).

On claude the lenses run as the custom agent type "lens", defined per
review with --agents, so their model and effort are set here, apart from
the reviewer's; agy loads the same agent from a file in the worktree.
The other agents have no subagent lreview can define, so lreview runs
the lenses itself, as headless runs of the same agent.  On codex and
cursor, which lreview can resume, the reviewer stops after TASK 1C and
writes its list of changed functions and its plan; lreview runs the
lenses with them and then resumes the reviewer, the same order as on
claude. auggie, gemini and opencode cannot be resumed by session, so
their lenses run before the reviewer starts, without a list, planned by
the size of the commit.
"""

import json
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Optional

LENS_PROMPT_PATH = Path(__file__).resolve().parent / "lens.md"
# TASK 1D of --lens-plan all says "five": keep them in step.
LENSES = ("concurrency", "lifecycle", "data", "semantics", "build")
LENS_AGENT = "lens"
# The agents that start the lenses themselves, as subagents; lreview
# runs them for every other agent (run_lenses in runner.py).
NATIVE_LENS_AGENTS = ("claude", "agy")
# The agents whose reviewer lreview stops after TASK 1C and resumes
# once the lenses have run on its list (RESUME_AFTER_LENSES).
RESUME_LENS_AGENTS = ("codex", "cursor")
# Where that reviewer writes its TASK 1C list and its plan for the lenses.
CHANGES_NAME = "CHANGES.md"
PLAN_NAME = "PLAN.json"
# How many lens reviewers: the reviewer plans them, one carries every
# lens, or each lens has its own.
LENS_PLANS = ("auto", "one", "all")
DEFAULT_LENS_PLAN = "auto"
# Without a usable plan from the reviewer, a commit up to this many
# changed lines gets one lens reviewer and a larger one all five.
SMALL_CHANGE = 100
WAIT_LINE = "WAITING FOR LENSES"
RESUME_AFTER_LENSES = (
    "The lenses have finished.  Continue the review from TASK 1D: "
    "read every ./review-context/LENS-*.json and settle each candidate "
    "as TASK 1D says, then carry on with Task 2 and the rest of the "
    "protocol, and write the output files as the first message asked.")
# What a lens runs with: it reads code and writes its LENS file.
LENS_TOOLS = ("Bash", "Read", "Write", "Grep", "Glob")
# agy custom subagent frontmatter accepts only these four model tiers;
# a specific model slug causes agy to silently ignore the agent file.
AGY_SUBAGENT_MODELS = ("inherit", "flash_lite", "flash", "pro")
AGY_LENS_TOOLS = ("run_command", "read_file", "write_file", "edit_file",
                  "grep_search", "find_by_name")
AGY_LENS_AGENT_REL = Path(".agents") / "agents" / f"{LENS_AGENT}.md"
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
                          lens_effort: Optional[str] = None,
                          lens_plan: str = DEFAULT_LENS_PLAN) -> Optional[str]:
    """Return an error string if a --lenses combination is unsupported,
    else None."""
    if lens_plan not in LENS_PLANS:
        return (f"--lens-plan must be one of {', '.join(LENS_PLANS)}, "
                f"got {lens_plan!r}")
    if mode != "full":
        return "--lenses needs --mode full"
    if agent == "agy":
        if lens_effort:
            return ("--lens-effort does not apply to agy "
                    "(its subagents take the review's effort)")
        if lens_model and lens_model not in AGY_SUBAGENT_MODELS:
            return (f"--lens-model for agy must be one of "
                    f"{', '.join(AGY_SUBAGENT_MODELS)}, got {lens_model!r}")
    return None


@dataclass(frozen=True)
class LensRun:
    """One lens reviewer: the lenses it carries and what to settle first."""
    lenses: tuple
    focus: tuple = ()

    @property
    def name(self) -> str:
        return "-".join(self.lenses)


def runs_by_size(plan: str, diff: Optional[str]) -> list:
    """The lens reviewers when no reviewer has planned them."""
    if plan == "auto":
        changed = sum(1 for line in (diff or "").splitlines()
                      if re.match(r"[+-](?![+-]{2} )", line))
        plan = "one" if 0 < changed <= SMALL_CHANGE else "all"
    if plan == "one":
        return [LensRun(LENSES)]
    return [LensRun((lens,)) for lens in LENSES]


def read_plan(worktree: Path) -> Optional[list]:
    """The lens reviewers of the reviewer's PLAN.json: known lenses only,
    each in one reviewer; None when nothing usable is left."""
    try:
        wanted = json.loads(
            (worktree / LENS_OUTPUT_DIR / PLAN_NAME).read_text())["runs"]
        runs, seen = [], set()
        for run in wanted:
            named = {str(lens).strip().lower() for lens in run["lenses"]}
            lenses = tuple(lens for lens in LENSES
                           if lens in named and lens not in seen)
            if not lenses:
                continue
            seen.update(lenses)
            focus = run.get("focus") or []
            if isinstance(focus, str):
                focus = [focus]
            runs.append(LensRun(lenses, tuple(str(q).strip() for q in focus)))
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        return None
    return runs or None


PLAN_RULES = """\
Choose from your TASK 1B categories how many specialist reviewers this
change needs, one to five, and which lenses each one carries:

- **One**, carrying every lens that applies: what changed sits in one
  place (a function or two, an error path, a test script), so every lens
  would read the same code.  Most small fixes are this, and so are changes
  to tests, messages or documentation, whatever their size.
- **Two or three**: the change has separate concerns, each with its own
  code to read, such as a new lock and a new RPC field.  Keep lenses that
  read the same code together.
- **Four or five**: a new subsystem or a rework across many files, where
  each lens alone has a lot to read.

Judge by how much code has to be read to settle the change, not by its
line count: a ten-line change to a lock or a state machine can need two,
and a long rename needs one.  When this review covers only what changed
since an earlier version, judge that part, not the whole commit.  Never
choose none: small changes hide bugs that a single pass misses.  Leave a
lens out only when nothing in the change is its business (`concurrency`,
`lifecycle` and `data` for a change with no C code), and always carry
`semantics`.  Give each lens to one reviewer only.

Write each reviewer a focus: one to five questions about this change that
its lenses should settle first, naming functions and fields, for example
"does the new early return in foo_get() still drop the reference that
its callers expect?".
"""


def _subagent_prompt(prompts_dir: Path, plan: str) -> str:
    """What TASK 1D has each lens subagent told."""
    which = ("Lens: <lens>" if plan == "all"
             else "Lenses: <its lenses>\n    Focus: <its questions>")
    return f"""\
    Follow the lens instructions in your system prompt (if it has none,
    read {LENS_PROMPT_PATH} and follow that).
    {which}
    Prompt directory: {prompts_dir}
    Commit: HEAD of the repository in <current directory>
    Output directory: <current directory>/{LENS_OUTPUT_DIR}
    Changed functions and CHANGE categories: <your TASK 1C list>
"""


def task_text(prompts_dir: Path, agent: str = "claude",
              plan: str = DEFAULT_LENS_PLAN) -> str:
    """TASK 1D: plan and start the lenses, then settle what they find."""
    names = ", ".join(f"`{lens}`" for lens in LENSES)
    why = ("One reviewer carrying every check through every change misses "
           "bugs that a\nfocused pass finds.")
    if plan == "all":
        why += ("  Do this for every change, however small: the size of\n"
                "a change says little about its bugs.")
        count, each = "five specialist subagents", f"one per\nlens: {names}"
        them = "all five"
    elif plan == "one":
        count, each = "one specialist subagent", f"carrying\nevery lens: {names}"
        them = "it"
    else:
        count, each = "the planned specialist subagents", "one per\nplanned reviewer"
        them = "them"
    planning = ""
    if plan == "auto":
        planning = (f"  The lenses are {names};\n`{LENS_PROMPT_PATH}` says "
                    f"what each looks for.\n\n{PLAN_RULES}")
    told = _subagent_prompt(prompts_dir, plan)
    announce = ("Print the plan, one line per reviewer: `LENS PLAN: "
                "<its lenses>: <why>`.\n" if plan == "auto" else "")
    if agent == "agy":
        head = f"""### TASK 1D: Specialist lenses (mandatory when the invoke_subagent tool is available)

{why}{planning}
{announce}After TASK 1C, launch {count} **in a
single message** (`invoke_subagent` tool calls, so they run in parallel), {each}.
Use `TypeName: "{LENS_AGENT}"` (when that subagent type is
available, else `"self"`), `Workspace: "inherit"`, and a distinct `Role` per
subagent (for example `"Concurrency Lens Reviewer"`).  Each `Prompt` says:

{told}
Give both directories as absolute paths.  After launching {them},
end your turn with no further tool calls (do not call
`schedule`, `manage_subagents`, or poll the directory, and do not start
Task 2 while lenses are still running): the system wakes you
automatically as each subagent finishes.  If woken up before every one
has reported back, end your turn again with no tool calls until they
have.  Then read every
`./{LENS_OUTPUT_DIR}/LENS-*.json`.  A lens candidate is not evidence by
itself and a lens's silence proves nothing; still do your own Task 2
analysis.

"""
        skip_line = "\nIf the invoke_subagent tool is not available, skip this task.\n\n"
    elif agent in RESUME_LENS_AGENTS:
        write_plan = ""
        ran = (f"five specialist reviewers over this\ncommit, one per lens: "
               f"{names}, each given your list," if plan == "all" else
               f"one specialist reviewer over this\ncommit, carrying every "
               f"lens: {names}, given your list,")
        if plan == "auto":
            write_plan = f"""  Write the plan
to `./{LENS_OUTPUT_DIR}/{PLAN_NAME}` as

    {{"runs": [{{"lenses": ["<lens>", ...], "focus": ["<question>", ...],
               "why": "<why these together>"}}, ...]}}

"""
            ran = ("the specialist reviewers you planned over this\n"
                   "commit, each given your list and its focus,")
        head = f"""### TASK 1D: Specialist lenses (lreview runs them while you wait)

{why}{planning}
After TASK 1C, write your TASK 1C
list (the changed functions and their CHANGE categories) to
`./{LENS_OUTPUT_DIR}/{CHANGES_NAME}`.{write_plan or "  "}Then end your turn at once with the
single line `{WAIT_LINE}`.  Do not start Task 2 and write no other
output file yet.  lreview then runs {ran} and resumes this
conversation when they have finished.  Each writes every candidate it
could not rule out to `./{LENS_OUTPUT_DIR}/LENS-<its lenses>.json`.  When you
are resumed, read every `./{LENS_OUTPUT_DIR}/LENS-*.json`.  A lens whose
file is missing or unreadable did not finish: say which in your summary
and go on.  A lens candidate is not evidence by itself and a lens's
silence proves nothing; still do your own Task 2 analysis.

"""
        skip_line = "\n"
    elif agent not in NATIVE_LENS_AGENTS:
        head = f"""### TASK 1D: Specialist lenses (already run)

One reviewer carrying every check through every change misses bugs that a
focused pass finds.  Before this review started, lreview ran
specialist reviewers over this commit that together carry the lenses
{names}.  Each
wrote every candidate it could not rule out to
`./{LENS_OUTPUT_DIR}/LENS-<its lenses>.json`.  After TASK 1C, read every
`./{LENS_OUTPUT_DIR}/LENS-*.json`.  A lens whose file is missing or
unreadable did not finish: say which in your summary and go on.  A lens
candidate is not evidence by itself and a lens's silence proves nothing;
still do your own Task 2 analysis.

"""
        skip_line = "\n"
    else:
        head = f"""### TASK 1D: Specialist lenses (mandatory when the Agent tool is available)

{why}{planning}
{announce}After TASK 1C, launch {count} **in a
single message** (Agent tool calls, so they run in parallel), {each}.
Use
`subagent_type: "{LENS_AGENT}"` when that agent type exists, else the default.  Each
prompt says:

{told}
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


def with_task(protocol: str, prompts_dir: Path, agent: str = "claude",
              plan: str = DEFAULT_LENS_PLAN) -> str:
    """review-core.md with TASK 1D in front of Task 2, where it was
    measured; at the end when that heading has moved."""
    task = task_text(prompts_dir, agent=agent, plan=plan)
    if TASK_2_HEADING in protocol:
        return protocol.replace(TASK_2_HEADING, task + TASK_2_HEADING, 1)
    return protocol.rstrip("\n") + "\n\n" + task


def lens_prompt(commit_diff: Optional[str] = None) -> str:
    """The lens agent's system prompt: lens.md, and the commit's diff
    when it is small enough.  The lenses of a review share it, so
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


def external_lens_prompt(run, prompts_dir: Path, worktree: Path,
                         diff: Optional[str] = None,
                         changes: Optional[str] = None) -> str:
    """The whole prompt of a lens reviewer lreview runs itself: the lens
    agent's instructions, then the task the reviewer gives a lens
    subagent.  run is a LensRun, or the name of one lens.
    changes is the reviewer's TASK 1C list; without one the lens takes
    every function the diff touches."""
    if isinstance(run, str):
        run = LensRun((run,))
    which = ("Lens: " if len(run.lenses) == 1 else "Lenses: ") + (
        ", ".join(run.lenses))
    if run.focus:
        which += "\n    Focus:\n" + "\n".join(f"      - {q}" for q in run.focus)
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

    {which}
    Prompt directory: {prompts_dir}
    Commit: HEAD of the repository in {worktree}
    Output directory: {worktree}/{LENS_OUTPUT_DIR}
    """ + listed)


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


def agy_lens_agent_markdown(model: Optional[str] = None,
                            diff: Optional[str] = None) -> str:
    """<worktree>/.agents/agents/lens.md for an agy --lenses review."""
    tier = model or "inherit"
    if tier not in AGY_SUBAGENT_MODELS:
        raise ValueError(
            f"--lens-model for agy must be one of "
            f"{', '.join(AGY_SUBAGENT_MODELS)}, got {tier!r}")
    tools_yaml = "\n".join(f"  - {tool}" for tool in AGY_LENS_TOOLS)
    frontmatter = (
        "---\n"
        f"name: {LENS_AGENT}\n"
        "description: Specialist lens reviewer for one Lustre commit; "
        "follows the lens instructions in its system prompt\n"
        "subagent: true\n"
        "mainAgent: false\n"
        f"model: {tier}\n"
        "tools:\n"
        f"{tools_yaml}\n"
        "---\n\n"
    )
    return frontmatter + lens_prompt(diff)


def write_agy_lens_agent(worktree: Path, model: Optional[str] = None,
                         diff: Optional[str] = None) -> Path:
    """Write <worktree>/.agents/agents/lens.md for an agy --lenses review."""
    path = worktree / AGY_LENS_AGENT_REL
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.is_symlink():
        path.unlink()
    path.write_text(agy_lens_agent_markdown(model, diff))
    return path


def lens_files(repo_dir: Path) -> list:
    """The lenses' files, and the reviewer's list and plan for them."""
    out = repo_dir / LENS_OUTPUT_DIR
    return sorted(out.glob("LENS-*.json")) + [
        out / name for name in (CHANGES_NAME, PLAN_NAME)
        if (out / name).is_file()]


def lens_runs(repo_dir: Path) -> list:
    """The lens reviewers that left a file: ["data", "semantics-build"]."""
    return [f.stem[len("LENS-"):] for f in
            sorted((repo_dir / LENS_OUTPUT_DIR).glob("LENS-*.json"))]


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
_LENS_FILE_RE = re.compile(
    r"LENS-((?:%(l)s)(?:-(?:%(l)s))*)\.json" % {"l": "|".join(LENSES)})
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
             for lens in sorted(candidates, key=lambda name: LENSES.index(
                 name.split("-")[0]))]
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
