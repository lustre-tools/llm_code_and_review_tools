# lreview

Run AI patch reviews (the
[review-prompts](https://github.com/verygreen/review-prompts/)
`review-core.md` deep-dive regression analysis) on a batch of Gerrit
changes in parallel, collect the resulting `gerrit-review.json` files,
and post them to Gerrit as inline review comments.

Each change is reviewed by a **headless AI agent** process (Claude Code
by default) running in its **own git worktree** pinned to the change's
current patchset. Because every review runs in its own worktree, the
`./gerrit-review.json` files produced by the review never collide; the
runner collects them into the results directory as
`gerrit-review-<change>_ps<N>.json`.

## Getting started (from a fresh clone)

```bash
# 1. Install the tools (offers a venv where needed; 'source' ends
#    with it activated — plain ./install.sh works too)
git clone <this-repo> && cd llm_code_and_review_tools
source install.sh

# 2. Guided setup — checks each prerequisite, offers to clone the
#    review prompts, verifies your Gerrit credentials live
lreview setup                   # or: lreview setup --agent codex

# 3. First review
lreview run --repo /path/to/lustre-release 64086
lreview post
```

`lreview setup` walks through the three prerequisites and prints
exact instructions for anything missing:

1. **An agent CLI** on PATH — `claude` (Claude Code, the default;
   `npm install -g @anthropic-ai/claude-code`, then log in), or
   `codex` / `agent` (Cursor) / `agy` (Antigravity) / `auggie` / `gemini` / `opencode` for other AIs (see Agents below).
2. **The review prompts** — bundled with this repository as the
   [review-prompts](https://github.com/verygreen/review-prompts/)
   submodule, which `./install.sh` initializes automatically (or
   `git submodule update --init review-prompts`). Reviews reference
   `review-core.md` directly (the repo's own quick-start and
   automation form), so no `setup.sh` skill installation is needed.
   Resolution order: `--prompts-dir` / `$REVIEW_PROMPTS_DIR` →
   bundled submodule → a legacy `~/.claude/commands/kreview.md`
   skill install → `~/review-prompts`; `lreview setup` offers to
   initialize/clone when missing.
3. **Gerrit credentials** (`GERRIT_URL`, `GERRIT_USER`, `GERRIT_PASS`
   in the environment or `~/.config/gerrit-cli/.env`; HTTP password
   from Gerrit → Settings → HTTP Credentials). Setup verifies them
   with a real read-only API call.

`lreview check` runs the same checks non-interactively (for scripts
and CI), and also checks the agent is logged in: claude runs
`claude auth status`, codex `codex login status` and cursor
`agent status`. These checks cost nothing. `claude auth status` reads
only the stored credential. `--live-login` asks claude one prompt on
haiku with no tools instead (about 1.5 cents, a few seconds), which
also finds a revoked credential. A failed login is "NOT ready" and
exit 2. `--no-login` skips the check.

**Prompt freshness:** before a run, lreview checks the prompts
checkout against its upstream and fast-forwards it automatically
when it is behind (one-line notice; local edits are never touched;
silent offline). `LREVIEW_PROMPTS_UPDATE=off` disables the check,
`warn` asks instead of updating.

## Agents

> **Disclaimer:** **claude**, **codex**, **cursor** and **agy** are verified
> end-to-end. auggie, gemini and opencode are best-effort integrations — expect
> to tweak invocation flags (`--agent-arg`) and please report what
> works.

The review prompt is agent-agnostic — it mandates the
`gerrit-review.json` / `review-metadata.json` output files, so
collection and posting work the same for every agent. Every backend
receives the same instruction:

```
Using the prompt <prompts>/review-core.md run a deep dive regression
analysis of the top commit
```

("deep dive regression analysis" is deliberate — per the
review-prompts README it gets better prompt compliance than calling
it a review.) Select the backend with
`--agent {claude,codex,cursor,agy,auggie,gemini,opencode}` or `LREVIEW_AGENT`:

- **claude** (default) — run with stream-json output, which is what
  powers the live token counter, final token/cost figures, and model
  detection.
- **codex** — run with `codex exec --json`, whose JSONL event stream
  gives the same log-as-liveness-signal and a real token total at the
  end. codex reports usage only once, when the turn completes, so the
  status line counts log size while a review is running and the token
  figure appears on completion; a ChatGPT-plan run reports no dollar
  cost, so cost stays blank. See "Codex models and effort" below.
- **auggie (Augment)** — uses the official Auggie CLI in print mode with
  JSON results and reported billing. Install `@augmentcode/auggie` and run
  `auggie login`; choose a model from `auggie model list --json`.
  Reasoning uses `--thinking`. Credits are not converted to dollars;
  Auggie may omit token counts. Full reviews have run end to end on
  Auggie 1.2.2, with its default model and with `--model gpt-6-2-sol`.
- **cursor (Cursor Agent)** — runs Cursor's `agent` CLI as
  `agent -p --output-format stream-json --trust --disable-indexing
  --force`, or with
  `--allow-tool` rules, `--sandbox disabled` in place of `--force`
  (see the table below). `--trust` is required: each review runs in a new
  worktree, and an untrusted workspace ends a headless run at once.
  Install with `curl https://cursor.com/install -fsS | bash`, then run
  `agent login`. The default model is `cursor-grok-4.6-high`.
  It found the most known bugs on the `lreview bench` eval set
  (2026-10-27, 2 reps):

  | Model | Bugs found | $/review | Min/review |
  |---|---|---|---|
  | `cursor-grok-4.6-high` | 70/80 | 1.90 | 8 |
  | `cursor-grok-4.5-high` | 61/80 | 1.25 | 5 |
  | `composer-2.5` | 48/80 | 0.25 | 2 |

  The costs are estimates from the token counts at Cursor list prices.
  The Cursor usage dashboard for that day agreed with them.
  `lreview models --agent cursor` lists the other models
  (`agent --list-models`). The effort is part of the model slug
  (`gpt-5.3-codex-high`), so `--effort` is ignored. `--preload` sends
  the protocol and the commit on stdin, as for codex. A review that
  ends without `review-metadata.json` is asked for it once with
  `--resume`, which continues the chat. `--lean` does nothing
  for cursor. Cursor's `--exclude-workspace-context` would remove the
  rules and skills, but the server refused it for the test account, so a
  review keeps Cursor's own context, about 12K tokens. The final
  result event gives the token total and `lreview stats` the tool
  calls; Cursor reports no dollar cost, so cost stays blank. A full
  review of a Gerrit change ran end to end with composer-2.5 on
  2026-10-27 (64757: 2m35s, 1.5M tokens).
  The `lreview chat` command with cursor ran on the same review in `-p` mode, and the interactive
  screen started in a pseudo-terminal. The chat command also passes
  `--trust` and `--disable-indexing`. Without `--trust`, each chat
  stops at a workspace trust prompt.
  **Privacy:** `--disable-indexing` (a hidden CLI option) stops Cursor
  from syncing the worktree to its servers for search. Turn on Privacy
  Mode for the Cursor account. Do not review private code with a model
  that `agent --list-models` marks "NO ZDR" (no zero data retention),
  such as the Fable models.
- **agy (Antigravity CLI)** — Google's replacement for consumer
  `gemini-cli`. Install with `curl -fsSL https://antigravity.google/cli/install.sh
  | bash`, then run `agy` once to sign in. Defaults to `gemini-4-neon`
  (`agy`'s default effort is `medium`; pass `--effort high` or
  `--model gemini-4-neon-high` for high). See `lreview models --agent agy`
  for models and `--effort` (`low`..`max`). Runs `--output-format
  stream-json` (tokens and tool calls, no dollar cost), `--preload` on
  stdin, and `--offline` via `permissions.deny` + `.agents/hooks.json`.
  On the `lreview bench` quick set (2026-11-21, 8 cases, 1 rep),
  `gemini-4-neon-high` found 10/10 known bugs (judge and regex),
  averaging 5.2m and 1.34M tokens/review.
  **Limits:** `--lean` only adds
  `--disable-slash-commands`; `agy` has no flag to ignore worktree
  customizations (tracked in
  [google-antigravity/antigravity-cli#1693](https://github.com/google-antigravity/antigravity-cli/issues/1693)),
  so `lreview` removes root-level `AGENTS.md`, `GEMINI.md`, `.agents/`,
  `.agent/`, `_agents/`, `_agent/`, and `.gemini/` from the disposable
  review worktree (marked `--skip-worktree` so `git status` and `git diff`
  stay clean while `git show HEAD` stays intact — in-place reviews of
  `--repo` without change args are left untouched); and `lreview check`
  does not probe keyring login.
- **gemini / opencode** — best-effort backends via `gemini --yolo -p`
  (legacy `gemini-cli`, still usable with paid Gemini API keys or
  Enterprise licenses) or `opencode run`. Reviews, logs, collection,
  and posting all work, but there is no token/cost/model reporting and
  the invocations have not been battle-tested — use `--agent-arg` to
  adjust flags if your CLI version differs.

### Codex models and effort

`--agent codex` supports GPT-6.3 Astra and earlier models.
Reviews default to **gpt-6.2-sol**. Use `--model` or `$LREVIEW_MODEL` to
select a model by its slug or alias.

On the `lreview bench` quick set (2026-11-17, eight cases, one repetition),
`gpt-6.2-sol` at `high` found 10/10 known bugs with `--judge` and 9/10
with regex scoring. It averaged 5.6 minutes and 1.69M tokens per review.
On the same cases, Sonnet 5.5 at `high` found 9/10 in each of five judged
runs. It missed `skip-ipv6-uninit` each time.
[Sonnet per-bug results](docs/lens-review-benchmark-results.md#pilot-round)

| Model | Alias | Effort ladder |
|---|---|---|
| `gpt-6.2-sol` (default) | `sol`, `sol6.2`, `gpt-6.2` | low … max, **ultra** |
| `gpt-6.3-astra` | `astra`, `astra6.3`, `gpt-6.3` | low … max, **ultra**, **persistent** |
| `gpt-6.2-astra` | `astra6.2` | low … max, **ultra** |
| `gpt-6.1-sol` | `sol6.1`, `gpt-6.1` | low … max, **ultra** |
| `gpt-6-sol` | `sol6` | low … max, **ultra** |
| `gpt-6-astra` | `gpt-6` | low … max, **ultra** |
| `gpt-5.6-sol` | `sol5.6` | low … max, **ultra** |
| `gpt-5.6-terra` | `terra`, `gpt-5.6` | low … max, **ultra** |
| `gpt-5.6-luna` | `luna` | low … max |
| `gpt-5.5` | — | low … xhigh |
| `gpt-5.3-codex-spark` | `spark` | low … xhigh |

`--effort` maps to codex's `-c model_reasoning_effort=...`. The ladder
is **per model**. Only GPT-6.3 Astra supports `persistent`. Some models
stop at `max` or `xhigh`. lreview checks the model and effort before
fetching the change or building a worktree.

```bash
lreview models                        # the table above, plus claude's
lreview run --agent codex --model sol --effort medium 64086
lreview run --agent codex --model luna --effort ultra 64086
# error: codex model gpt-5.6-luna does not support --effort ultra
#        (accepts: low, medium, high, xhigh, max)
```

Aliases are expanded before the review runs, so review results and
posted messages name the model's slug, not the alias. Unlisted model
names pass through to the CLI without effort validation.

## Quick start

```bash
cd /path/to/lustre-release          # or pass --repo

# Review three changes, 5 in parallel (default), don't post yet
lreview run 64086 64087 64090

# Inspect the review JSONs (in lreview-results/ inside the llm
# tools checkout by default), then post
lreview post

# Or review and post in one go
lreview run 64086 64087 --post
```

While reviews run, a colored status line at the bottom of the terminal
is redrawn in place every few seconds — elapsed time and a **live token
counter** per running review (billed usage summed live from the
stream-json events, tracking the final total to ~1%; also your
liveness signal — a frozen counter means
a stuck review, and a review whose log has not grown for two minutes
shows `quiet <time>`). Event lines scroll above it; completions show final
tokens and cost from the result event, and the batch summary prints
per-change and total tokens/cost:

```
[64086_ps40] review started: LU-12668 lov: handle ESHUTDOWN for LSEEK
[64086_ps40] 3 finding(s), severity medium (30m34s, 2.1M tok, $4.18) -> gerrit-review-64086_ps40.json
running: 64087_ps12 31m08s 1.8M tok, 64090_ps3 12m40s 731k tok | done 1/3
```

When stdout is not a terminal (piped, logged), output degrades to plain
appended lines (status once a minute) with no escape codes; `NO_COLOR`
disables colors. Logs are stream-json event files — pipe through `jq`
to read, e.g. `jq -r '.result // empty' kreview-*.log` for the final
review text.

Reviews run on **sonnet** by default (`--model opus` / `--model fable`
or `LREVIEW_MODEL` to change; for `--agent codex` see
[Codex models and effort](#codex-models-and-effort)). On `lreview bench` Sonnet 5.5 found as many known bugs
as Opus 5.5 at under half the cost and time (2026-10-09). Claude reviews
run at `--effort high` unless told otherwise: left to itself, claude
takes the effort from the user's settings, where a per-model entry can
quietly make every review a medium one. Posted messages are prefixed
`[AI review - <model>]`, stamped with the model that actually ran the
review and rendered as a bold standalone first line with a blank line
before the message body:

> **[AI review - opus]**
>
> (suggestion) This fires on the first selected mirror, ...

Override the prefix with `--prefix` or `LREVIEW_PREFIX` in the
environment; pass `--prefix ''` for none. A custom prefix may itself
contain the `<model>` placeholder, e.g.
`--prefix '[Marc Bot - AI review - <model>]'` posts as
`[Marc Bot - AI review - opus]`. The model is taken from `--model`,
falling back to the model claude reports in the review log.

## Version gates in tests

When a commit adds `version_code` checks to tests, lreview compares their
numbers with the version of the commit's tree, the current version of the
branch it goes to and, for a gate of another release, whether the patch is
on that branch (`lreview/gates.py`), and gives the reviewer the result with
`lreview/version-gates.md`. A gate above the tree's version is a defect,
since the patch skips its own test. A gate more than one tag behind its
branch, because the base is old or the gate was not updated, is a resolved
`(minor)` note. It only looks at the remotes of the change's own project,
and at upstream's for a port.

## Backport reviews (`--backport`)

A commit with a `Lustre-change:` or `Lustre-commit:` trailer is a port, and
its review has a different goal: the port must be an honest and correct
translation of the upstream change. `lreview` detects the trailers, fetches
the upstream commit, and adds `lreview/backport-prompt.md` to the first
message of that review. Other reviews do not get this text. The text stays
out of the preloaded system prompt, because concurrent reviews share it.

Each comment names a class:

| Class | Meaning | `unresolved` |
|-------|---------|--------------|
| `BACKPORT` | The port introduces the problem, or the problem exists only on this branch. | `true` |
| `UPSTREAM` | The same defect exists on master. Fix it on master first, then port the fix. | `false` |
| `UPSTREAM-BLOCKER` | The same defect exists on master, and it is too severe to ship: data loss, a reachable crash or hang, a security fault, or a failed common operation. | `true` |

`UPSTREAM` comments get posted to Gerrit, but they do not count as findings.
For a `Lustre-commit: TBD` trailer, `lreview` asks Gerrit for the current
patch set of the upstream change. The prompt gets the upstream Change-Id and
subject, the patch set that the port names, and the unresolved AI review
comments of an upstream change that has not landed. The review checks the
Change-Id, the `Lustre-change:` target, a stale port, and the
`Was-Change-Id:` rules of a squashed port, whose Change-Id is that of the
squashed change with the port's subject, wherever its trailers are. An open upstream `(defect)` comment
that applies to the port is an `UPSTREAM-BLOCKER`, because the port can land
before the upstream change. If it cannot get an upstream commit, the
review still runs and says so.

The `Lustre-change:` URL names the public Gerrit. When `GERRIT_URL` names
another server (a proxy, for example), `lreview` asks that server first,
with the same credentials as the `gerrit` CLI. It uses the answer only when
the commit of the `Lustre-commit:` trailer is a patch set of that change,
because the same number on another server can be another change. Otherwise
it asks the server of the URL. It fetches the upstream commit from both
servers, and links to comments name the server of the URL.

A port that lost its trailers looks like a change of its own branch, and
that is the mistake the review must catch. So a Gerrit change on any
branch other than `fs/lustre-release` `master` without trailers is looked
up by its Change-Id and by its subject without the ticket (`LU-2 osd: x`
matches `ABC-1 osd: x`; subjects shorter than 20 characters are not
matched): on master first, then on the other branches, because a patch can
move between two release branches without a master change. A match makes
it a backport review against that change. The trailers are required, and
name only master, when master has the change. The Change-Id must match in
both cases, unless the original Change-Id is already used on the port's
branch (lreview asks Gerrit) or the commit message gives the reason. A
subject match that is not a port is dismissed by the review after it
compares the diffs. `--no-backport` or `LREVIEW_BACKPORT=0` turns
the check off. `lreview bench` and `lreview chat` do not use it.

## Review modes (`--mode`)

Two depths of review share the same pipeline, artifacts, and posting
machinery:

- **`full`** (default) — the review-prompts `review-core.md` deep-dive
  regression analysis, unchanged. Exhaustive (context gathering,
  callstack analysis, Gerrit-thread reconciliation, commit-message and
  JIRA verification, kernel-compat audit, false-positive pass) and
  priced accordingly: expect on the order of 15–30 minutes and
  ~$5–15 per non-trivial patch. The pre-landing gate.
- **`light`** — a single focused pass driven by the bundled
  `light-prompt.md`: read the diff and the surrounding code
  (callers/callees, locking/refcount/error invariants), check error
  handling and resource cleanup, apply `lustre-style.md` (loaded from
  the review-prompts checkout), sanity-check the commit message, and
  double-check every issue before reporting it — with the full
  protocol's false-positive discipline distilled in. Much cheaper and
  faster; the everyday iteration loop.

Light-mode artifacts are namespaced with a `-light` suffix
(`gerrit-review-<change>_ps<N>-light.json`, `..._ps<N>-light.md`,
manifest key `<change>-light`), so light and full results for the same
change+patchset coexist — a light run never overwrites or supersedes
a full run's results. `lreview post <change>` posts every mode's
unposted findings for that change; use the exact key
(`lreview post 64086-light`) to target one mode.

```bash
lreview run --mode light --repo lustre-release 64086   # cheap pass
lreview run --repo lustre-release 64086                # full gate
```

## Lens reviews (`--lenses`)

A single review finds a different handful of bugs each time it runs,
but repeating it mostly re-finds the same ones. `--lenses` gets more out
of one run. There are five lenses, one per class of bug
(`lreview/lens.md`): concurrency, lifecycle, data, semantics and build.
After categorising the change, the reviewer plans how many lens reviewers
it needs and which lenses each carries, and starts them at once. Each
goes deep on its lenses across the whole change and writes every
candidate it cannot rule out to `review-context/LENS-<lenses>.json`; the
reviewer then verifies every candidate in the protocol's own Task 2/3 and
reports as usual.

### How many lens reviewers (`--lens-plan`)

| `--lens-plan` | Lens reviewers |
|---|---|
| `auto` (default) | the reviewer decides from the change: one with every lens that applies when the change sits in one place (most small fixes, and changes to tests), two or three for separate concerns, five for a rework across many files. Never none |
| `one` | one, with every lens, whatever the change |
| `all` | five, one lens each, whatever the change (what every version up to 0.7 did) |

The reviewer decides because it has read the change and a line count
says little: a ten-line change to a state machine can need two reviewers
and a long rename one. It also gives each reviewer a focus, one to five
questions about this change to settle first, and a lens reviewer reads no
further than its lenses need. A `--since` review is planned by what
changed since that commit. Set the default with `LREVIEW_LENS_PLAN` or
`lens-plan` in the config file.

On eleven benchmark cases of up to 345 lines the plan found as many known
bugs as five lens reviewers, for about 30% less on claude; on codex a
22-line change cost about half.

The plan is printed as `LENS PLAN:` lines on claude and agy, and written
to `review-context/PLAN.json` on codex and cursor, where lreview starts
the reviewers from it. auggie, gemini and opencode run their lenses before
the reviewer starts, so there `auto` goes by size: one lens reviewer up to
100 changed lines, five above. codex and cursor fall back to the same rule
when the reviewer leaves no usable plan.

Lens reviews are the default in full mode for every agent but cursor.
`--no-lenses`, `lenses = false` in the config file or
`LREVIEW_LENSES=0` gives an ordinary review, and `--lenses` asks for a
lens review on cursor. claude and agy start the lenses as subagents;
codex, cursor, auggie, gemini and opencode have no subagent lreview can
define, so lreview runs the lenses itself (below).

How much they buy depends on the agent:

| Agent | Measured | Lens review against an ordinary one |
|---|---|---|
| claude | `lreview bench`, several case sets | more known bugs in one run than two or three ordinary runs, at about 2x the cost |
| cursor (grok-4.6) | `lreview bench`, hard set, 2 reps | no gain detected with lenses on medium (3.5x the cost); 1.5 more known bugs a pass with lenses on high, within noise (5.2x). Off by default |
| agy (neon 4) | one 16-line commit | 28 minutes at the defaults of the time; 11 minutes with `--effort medium --lens-model flash`, now the default |
| codex | several hundred live runs; one bench case | works; no bench against an ordinary run |
| auggie, gemini, opencode | stub tests only | not run live |

```bash
lreview run 64086                               # claude: lenses, Sonnet, medium
lreview run --no-lenses 64086                   # ordinary review, ~half the cost
lreview run --lens-plan all 64086               # five lens reviewers, always
lreview run --lens-effort high 64086            # lenses at high
lreview run --lens-model opus 64086             # lenses on another model
lreview run --agent codex 64086                 # codex: lreview runs the lenses
lreview run --agent cursor --lenses 64086       # cursor: off unless asked
```

On `lreview bench`, with the lenses at high, known-bug recall went from
59% to 70% and from 84% to 92% on two case sets, one run beat two or
three ordinary runs together, and real defects per review rose by
roughly 35-50% with unchanged precision. With the verification rules
below and the lenses at medium (the default), a lens review found 84% and
74% of the known bugs of 28 cases in two runs, against 57% for an ordinary
run, at about 2x its cost ($1.02-1.08 against ~$0.50); lenses at high cost
twice as much again
and found no more. Those figures are for five lens reviewers on every
change (`--lens-plan all`). `docs/lens-review-evaluation.md` has the
measurements, `auto` against `all` included, and
`docs/lens-review-benchmark-results.md` the per-bug results.

- `--mode full` only, and not for `--github` reviews. Without
  `--lenses` or `--no-lenses`, a light or `--github` review is an
  ordinary one; asking for `--lenses` there is an error.
- On claude, the lenses run as a custom agent type, `lens`, passed with
  claude's `--agents`: their model (`--lens-model`, default the review's)
  and effort (`--lens-effort`, default `medium`) are set apart from the
  reviewer's. A lean review adds the Agent tool to its tools, and an
  `--allow-tool` review adds it to the allowlist.
- On agy, `lreview` writes `<worktree>/.agents/agents/lens.md` (with
  `lens.md`, the inlined commit diff, and a minimal coding toolset) and
  TASK 1D instructs `agy` to launch the lens reviewers in parallel with
  `invoke_subagent` (`TypeName: "lens"`) and wait for all of them to report
  back. `--lens-model` accepts agy's subagent tiers (`inherit`,
  `flash_lite`, `flash`, `pro`; default `flash`; `inherit` uses the
  review's model and effort); `--lens-effort` does not apply because
  `agy` subagents have no separate effort setting. A lens review on agy
  runs the reviewer at `--effort medium` unless `--effort` says
  otherwise: at neon's default high, with `inherit` lenses, one 16-line
  commit took 28 minutes and 5.4M parent tokens. Note that `agy`'s
  `stream-json` `result.usage` reports parent tokens only (subagent token
  usage is not included in the stream total).
- On codex, cursor, auggie, gemini and opencode, lreview runs the lens
  reviewers itself: headless runs of the same agent at once, in the
  review's worktree, each given `lens.md`, the commit's diff (up to 60K
  characters), its lenses and its focus, and each writing its
  `review-context/LENS-<lenses>.json`. These runs do not share a cached
  prompt: on codex, five of them were about 70% of the cost of
  reviewing a change of up to 20 lines.
  - codex and cursor keep claude's order. TASK 1D has the reviewer write
    its TASK 1C list to `review-context/CHANGES.md`, its plan to
    `review-context/PLAN.json`, and stop; lreview runs the lens reviewers
    from them, then resumes the reviewer's session
    (`codex exec resume`, cursor `--resume`) to settle what they found
    and go on with Task 2. A reviewer that does not stop has done an
    ordinary review, and that is what lreview reports.
  - auggie, gemini and opencode cannot be resumed by session id, so
    their lenses run before the reviewer starts, without its list: each
    takes every function the diff touches.

  The lenses inherit the reviewer's model unless you set `--lens-model`.
  With `--agent codex`, lreview expands aliases for both model options.
  For example, `--model astra --lens-model sol` runs the reviewer on Astra
  and the lenses on Sol.

  `--lens-effort` defaults to `medium` on codex and the agent's own
  effort elsewhere. The lenses get at most half the review's `--timeout`; one
  that fails or runs out of time leaves no file, and the reviewer goes
  on without it, and is not run again. The logs sit beside the
  review's (`kreview-<change>-<run>.lens-<lenses>.jsonl`, and
  `.before-lenses.jsonl` for the reviewer's run up to TASK 1C). All of
  their tokens and cost count in the review's: in the run summary, in
  `.telemetry.json`, in `lreview stats` and in `bench report`, whose
  time is the reviewer's runs plus the slowest lens.
- The reviewer settles every lens candidate: it drops one only with the
  code that prevents the bug, checks "pre-existing" against the parent
  commit, reports what it cannot settle as a `(minor)` question, and also
  reports tests that can give a wrong result. Before this, it dropped
  much of what the lenses found; see the evaluation.
- Some lens reviewer runs for every change, however small: bugs in
  changes of about 20 lines are among those an ordinary review misses.
- The lens agent's prompt carries `lens.md` and the commit's diff (up
  to 60K characters), so the lenses of a claude review share one cached
  prompt, and the reviewer waits for them
  (`CLAUDE_CODE_DISABLE_BACKGROUND_TASKS=1` makes each Agent call block;
  they still run in parallel).
- A real bug the change did not introduce is listed at the end of the
  review message under "Pre-existing issues (not introduced by this
  change)", not as an inline comment, and appended to
  `pre-existing.jsonl` in the results directory, keyed by file and
  function.
- lreview puts TASK 1D, the lens step, into the preloaded
  review-core.md in front of Task 2 (into the first message without
  `--preload`); the prompts checkout is not changed.
- An in-place review removes the `LENS-*.json`, `CHANGES.md` and
  `PLAN.json` files it wrote, and
  `review-context/` when that leaves it empty.
- The results record the lens setup: `lenses` in `summary.json` and the
  telemetry (`sonnet/medium`, or `sonnet/medium/all` with a plan other
  than `auto`), and in `bench-run.json`.

## Landing conflicts (`--conflicts`)

While each review of a Gerrit change runs, lreview runs
`gerrit conflicts <change> --all` beside it. The step uses nothing the
review produces and never touches the review's worktree. The command
trial-merges the change with the open changes on its files, in both
landing orders. It skips changes with no update in the last 30 days. It also finds a
test, fail_loc or connect flag value that two changes define. A run
takes about 6 s.

A landing conflict, a silent collision or a `needs-rebase` status
starts one claude session. The session uses the review's model on
claude, at medium effort. It runs in a worktree of its own, which
lreview removes when the session ends. The session reads the result and gerrit-patch-workflow's
`deconflicting.md`. It writes a short "Landing conflicts" report. The
report gives one remedy for each collision: move a hunk, take a free
test number, stack the changes, build on an empty merge, or wait. The
session can run only read-only `gerrit` and `git` commands.
The session only reports. It edits nothing and posts nothing. When the
other change has to move, the report names that change and the
collision only.

The report goes at the end of the review's Gerrit message (a clean
review's "Looks good" message too) and of its Markdown report. The
manifest entry keeps the record under `conflicts`. The command's whole
result is `runs/<run>/conflicts-<slug>.json`, and the session's log is
beside the review's log as `conflicts-<slug>-*.log`. A clean merge that edits
the same function (`watch`) does not start the session.

The step is on by default. `--no-conflicts` (config `conflicts = false`,
`LREVIEW_CONFLICTS=0`) turns it off. `--local` and `--github` reviews
skip it: they have no open change to compare. `lreview bench` never
runs it.

## VM validation (`--validate`)

A review finds bugs by reading source. `--validate` adds a phase that
tries to show each finding on ltvm VMs. One claude validator for each
change builds the newest revision. For each selected finding, it
writes a reproducer and a QA report, runs the reproducer, and gives a
verdict:

| Verdict | Meaning |
|---------|---------|
| `confirmed` | The VM showed the wrong behavior that the finding claims |
| `refuted` | The run reached the code path, and the result was correct |
| `obsolete` | The code that the finding names is gone in the tested revision |
| `inconclusive` | The reproducer did not show the failure, with no proof against it |
| `not-testable` | No VM can show it (hardware, comment-only, no such target) |

Validation needs `claude` and a working ltvm host. Before lreview
starts a review or a validator, it checks three things:
- `ltvm` is on PATH.
- `ltvm doctor` reports no issue.
- The `--validate-target` target has a ready image for its default
  kernel.

When a check fails, lreview stops with the reason and the fix, for
example `ltvm target fetch rocky9`.

```bash
lreview run 64086 --validate                              # (defect) findings
lreview run 64086 --validate --validate-classes defect,minor
lreview validate 64086                                    # an earlier review
lreview validate 64086 --post                             # reply in the threads
lreview validate 64086 --post-report                      # reports to the ticket
lreview validate 64086 --drafts --validate-classes minor --post  # your drafts
```

- lreview selects findings by their marker: `(defect)` by default. A
  comment with no marker counts as `(minor)`.
- `lreview validate N` uses the review of N in the results directory.
  Without one, it reads the unresolved AI-review threads of N on
  Gerrit, from any account. It always tests the newest patchset, or
  the merged commit.
- `lreview validate N --drafts` reads your own unresolved draft
  comments on N, not the AI-review threads. It skips the
  patchset-level draft, a draft on `/COMMIT_MSG`, and a draft reply.
  The results go under the key `N-drafts`. With `--post`, lreview adds
  the verdict under the text of each draft. The draft stays a draft,
  and you then keep, edit or delete it. A draft gets no proof of a bug
  in landed code, because one click publishes all drafts.
- A second `lreview validate` of the same revision keeps the verdicts
  and tests only the inconclusive findings again. `--force` tests all
  of them.
- One validation holds VMs at a time (`--validate-jobs`). The VMs carry
  `LTVM_OWNER_ID=lreview:<pid>:<change>`, and lreview destroys them when
  the validator exits, also after a timeout or Ctrl-C (`--keep-vms`
  leaves them).
- Results in the results directory: `validation-<slug>.json`, the
  index `validation-<slug>.md`, and the evidence directory
  `validation-<slug>/F<n>/` with `repro.sh`, `report.md` and the logs.
  The top of `repro.sh` gives the VM setup. `report.md` is a QA bug
  report: environment, steps, expected and actual result, evidence,
  analysis and debug hints. The text dump of a local review holds the
  reports. Like the review's own files, they are written to the run's
  directory under `runs/` and published to the top of the results
  directory with the run's summary entry (an evidence directory is
  replaced whole, the evidence of kept verdicts included), so two runs
  validating the same change never mix their verdicts. `lreview
  validate` works the same way.
- At the end of the run, stdout lists each finding with its verdict and
  report.
- `post` holds refuted and obsolete findings back. Each confirmed
  finding gets the verdict, the steps to reproduce and the actual
  result. The cover message gets a verdict count. The file
  `refuted-<slug>.json` holds the refuted findings, ready for a manual
  `gc review --post-comments`.
- For findings that are on Gerrit already, `post` replies in the thread
  of each finding, with the prefix `[AI validation - <model>]`.
- lreview posts the proof of a confirmed bug (the verdict, the steps
  and the report) only when the change brought the bug in. The
  validator checks the code of the parent commit. The options `--post`
  and `--post-report` also make it run the reproducer on the parent
  commit. The proof stays private for a bug that the parent has too,
  a bug with no baseline run, and a bug of a merged change.
  The review still posts the finding text, as with no validation. The
  output marks each such bug `PRIVATE` with the reason. Give its
  report to the author privately, not in public.
- `lreview validate --post-report` attaches the `report.md` of each
  confirmed finding to the Jira ticket at the start of the commit
  subject, for example `LU-21098`. One short comment links the change
  and the Gerrit comment of each finding, and names the attachments. The attachment name gives the change, the
  tested patchset and commit, the finding and the time of the verdict:
  `lreview-70373-ps3-7bc0929b-F1-20261125T192853Z.md`. A report goes to
  the ticket only once. The option uses the `jira` tool, which needs
  write access to the ticket.
- A validation builds and runs the patch, so it runs the author's build
  scripts on the host. Use it on changes from authors you trust.
- Expect 30 to 90 minutes and an Opus session for each change.

Design and rationale: `docs/validate-design.md`.

## Cost, speed and telemetry

A full review is one headless claude session. Almost all of its wall
time (about 95%) is the model generating, and its cost is three things
in roughly equal parts: what the calls write into the prompt cache,
what they read back from it on every later call, and what the model
writes (most of it thinking). Two defaults keep both down:

- **`--lean`** (default on): the reviewer starts with only the tools a
  review uses (Bash, Read, Write, Edit, Grep, Glob), no MCP servers,
  no skills listing, no CLAUDE.md files, no auto-memory and no git
  status, and with a 5-minute prompt cache instead of Claude Code's
  1-hour one.  Without the last two, a review in a worktree of the
  user's repository gets the instructions to save memories in that
  project's memory folder, and the user's git name, branch and recent
  commits. The interactive setup
  otherwise puts some 40K tokens in front of every call, and a 1-hour
  cache write costs 2x input against 1.25x; calls in a review are
  seconds apart. It also switches off every plugin the user has
  enabled (`claude plugin list`), through the review's own
  `--settings`: a plugin's SessionStart hook otherwise reaches every
  reviewer, and one that says "always use your skills" sends a
  review after skills it does not have.
- **`--preload`** (default on, claude full mode; codex and cursor get
  the same text at the start of the first message, on stdin): the
  protocol (`review-core.md`) and the files it always loads go into
  the system prompt, the same for every review so concurrent reviews share its
  cache, and the commit goes into the first message. The agent no
  longer spends its first calls reading them one at a time, and no
  longer skips any.

For codex, `--lean` turns off the features whose tools a review never
uses (apps, browser and computer use, image generation, plugins,
multi-agent, goals, skill search), about 3K of its 17K starting
tokens; `--preload` puts the protocol first in the prompt, then the
instruction and the commit, all on stdin, so the provider's prefix
cache shares the protocol between reviews. Codex reviews never use
fast mode (`--disable fast_mode`), whatever `config.toml` says.

Measured on four merged Gerrit changes, twice each (2026-10-09, Opus
5.5): $1.82 and 3.7 minutes a review with both off, $0.74 and 2.4
minutes with both on, with the same known bugs found.
`--no-lean` / `--no-preload` (or `LREVIEW_LEAN=0`, `LREVIEW_PRELOAD=0`)
restore the old behaviour.

Every review writes `<log>.telemetry.json` beside its log: each model
call (when, how long, its context, cache write and read, output, cost)
and each tool call (what it ran, how long, how many tokens its output
added, and what that cost to write and re-read on every later call).
`summary.json` keeps a compact copy per change. `lreview stats` reads
them, or any review log:

```bash
lreview stats                          # the newest 20 reviews in the results dir
lreview stats -n 200 DIR ...           # more, from other directories too
lreview stats --calls kreview-X.log    # every call of one review
lreview stats --json                   # the summaries, for scripts
```

## Benchmark (`lreview bench`)

`lreview/benchmark/cases.json` is a fixed set of merged Lustre changes
to measure lreview against. Most carry bugs that a later commit fixed --
found from `Fixes:` trailers, from `git blame` of bug-fix commits (SZZ)
and from same-ticket follow-ups, the last two vetted by Claude reading
both commits -- with a summary of each bug, regex patterns that a
finding describing it would match, and the rate at which the default
setup found it. The two cases first chosen as clean controls (no later
fix named them) were not: a high-effort check of every finding raised
on them confirmed real issues, which are now their known bugs. The
benchmark measures recall of known bugs; a finding that matches none
is not thereby a false positive.

The benchmark also checks the marker of the finding that found a bug.
Each bug has an expected `class`, `defect` unless the case says
otherwise. A known defect counts as *tagged* only if a matching inline
finding starts with `(defect)`. A `(minor)` finding, an unmarked finding,
or the overall message can find the bug, but none of them tags it. A
reader who acts only on `(defect)` findings would miss such a bug, and
`--validate` does not test it. The opposite error also counts: a known
bug of another class, such as `minor`, that a finding marks `(defect)`
is *over-marked*. Recall counts the known defects only. The bugs of
another class are real issues that a code check confirmed. They are
there to test the marker, and they count only in `over`. The sets:

- `quick` (the default): 8 cheap cases, about $4 a pass, mixing bugs that
  separate configurations with easy ones as regression guards. For cost
  checks and quick verification.
- `eval`: every case whose bugs the default setup finds at least some
  of the time (37 cases). For real comparisons; expensive.
- `hard`: cases whose bugs the default setup never found (15). Where a
  better model or setting would show.
- `all`: everything. Use it before
and after changing lreview, its defaults, the review prompts, or the
model, so the comparison is cost, time *and* bugs found on the same
inputs.

```bash
lreview bench list                                   # the cases
lreview bench run --repo ~/lustre-release --reps 2   # one arm, every case twice
lreview bench run --label sonnet --model sonnet --reps 2 --repo ...
lreview bench run --no-lenses --reps 2 --repo ...   # claude without lenses
lreview bench report                                 # every arm, side by side
lreview bench report --judge DIR...                  # LLM-judged matching
```

`bench run` takes the lens default of `run`: every full-mode arm is a
lens review unless `--no-lenses` (cursor arms need `--lenses`). Score
cursor arms with `--judge`: the regex scorer misses some bugs cursor
finds. Arms recorded before lenses became the
default are plain unless their label says `lenses`.

`lreview bench compare <arm> --baseline <arm>...` compares a variant with
recorded baseline arms bug by bug, so the baseline need not be run again:
known defects per pass and the gain with its standard error (by case), cost on
the same cases, which bugs were lost, gained or weaker, which flip in the
baseline itself, and the cases worth repeating. It lists what the arms did
not share (agent version, prompts, model); lreview's own uncommitted changes
do not show there. Give the baseline at least two runs: with one, a
difference is only listed. A last section compares the known defects
marked `(defect)` in the same way. A bug that stays found, but is now
marked `(minor)`, shows there as lost. A last line gives the over-marked
bugs of each side.

- Each case is reviewed in its own repository (`<bench-dir>/repos/<case>`)
  that reaches only that case's history: the commits are fetched by
  SHA from `--repo` or Gerrit into a ref-less shared store the case
  repositories borrow objects from. The review protocol tells the
  reviewer to look forward in git for fixes; in a full checkout it
  reads the very commits that fixed the bugs. Reviews also run offline
  (`--offline`, the default): `curl`, `wget`, `gerrit` and `jira` fail as
  if the network were down, because a merged change's Gerrit related
  changes and its JIRA ticket can show the later fix. The agent's own
  connection to its model is untouched. Cursor's shell rebuilds `PATH`
  and so skips the stub commands, and its web tools run under
  `--force`. So a cursor review runs offline without `--force`, with
  the rules `Shell(*)` allowed and `Shell(curl:*)` and the others
  denied. Cursor rejects the web tools because no rule allows them.
- An arm is a directory under `<bench-dir>` (default
  `lreview-results/bench/`), one `rep<N>` per repetition, with
  `bench-run.json` recording the lreview, agent and prompts versions
  and the options. Running again with the same `--label` adds reps.
- `report` gives per arm: mean cost, wall time, calls, peak context,
  findings per review, `(defect)` findings per review (`dfcts`), known
  defects found per review and in any rep, and `tagged`: how many of the
  known defects found were marked `(defect)`, and `over`: how many of
  the known bugs of another class found were marked `(defect)`. It names
  the defects found but not marked, and the bugs over-marked. Then it
  gives each rep's and each case's results: `+` found, `-` missed, `~` a
  defect found but not marked `(defect)`, `!` a bug of another class
  marked `(defect)`.
  `--by-bug` adds `(Nu)` to a cell when N reviews found the defect but
  did not mark it. Read `tagged` with `dfcts`: a reviewer that marks
  every finding `(defect)` gets a full `tagged` score. Matching is by
  the cases' regex patterns; `--judge` asks Claude (sonnet) per bug and
  caches the verdicts in each rep. With `--judge`, the marker comes from
  the finding that the judge names.
- `--assign` (on `report` and `compare`) makes one Claude (sonnet) call
  for each review. The call assigns each finding to one issue of the
  case, or to none. The judge does not see the markers. The verdicts
  come from this assignment, and `report` adds these figures:
  - `unknown`: findings per review that match no issue.
  - `false`: findings per review on a `not-real` issue.
  - `precision`: `(defect)` findings on a defect, over the `(defect)`
    findings on any issue.
  - A matrix of the issue class against the marker, for each arm.

  The cache is `assign.json` in each rep. A change to a case's issue
  list makes that case's assignments stale. The next report asks a
  failed call again. A failed call does not count as `unknown`.
- An issue's `class` is `defect`, `minor`, `style` or `not-real`.
  `not-real` is the verdict on a finding that names no real problem. A
  `not-real` issue counts in `false`, not in `over`. A defect with
  `"preexisting": true` exists unchanged in the parent commit. The
  review protocol puts such a bug in the overall message, so it does
  not count in recall, `tagged` or `over`. A `(defect)` finding on it
  counts as correct in `precision`. `truth_version` in
  `cases.json` names the version of the issue lists. `report` prints
  it: compare two reports only on the same version.
- `lreview bench unknown <arm>` lists the arm's findings that match no
  issue.
- `lreview bench adjudicate <arm> --out FILE --repo ~/lustre-release`
  gives the unknown findings of each case to one verifier session
  (opus), in a checkout of the case commit. The verifier groups them into
  issues, checks each issue in the code, and gives it a class. The
  command writes the proposed issues to `FILE` and never edits
  `cases.json`: a person reads the proposals and adds the entries.

## How it works

1. Every change (number or URL) is resolved to its **current patchset**
   revision SHA up front — a typo fails fast before any review starts.
2. The change ref is fetched into the source repo -- through the
   repo's own remote for that Gerrit project when it has one (the
   SSH key or credentials set up there reach a private project),
   else from the anonymous `https://<gerrit>/<project>` URL; git never
   stops to ask for a login -- and a detached
   worktree is created per change (a lustre-release checkout is ~75 MB;
   worktrees share the object store). Worktrees go to
   the `worktrees_dir` set in the config file (see Configuration),
   else under the results dir.
3. Up to `--jobs` (default 5) headless agent processes run the review
   prompt concurrently, one per worktree (worktree names carry the pid,
   so concurrent lreview invocations never collide). Full output of
   each run is logged to its own stamped file
   `kreview-<change>_ps<N>-<timestamp>.<pid>.log` — every run's log
   is preserved (they are the ground truth for comparing runs;
   `summary.json` names the log of the current entry); on timeout the
   whole agent process group is killed. A review whose log stops
   growing for `--stall-timeout` seconds (default 600) is killed the
   same way and started once more (`--no-stall-retry` to not); its
   stalled log is kept as `kreview-*.stalled.jsonl`. If the retry
   stalls too, the review is `stalled`, and its error says how long it
   was silent and what it was waiting on: the agent's first output, a
   tool call that never answered (a codex command or a claude tool use,
   named), or the model itself when no tool call was running. Ctrl+C kills every running review the same way — the agents run in their own sessions, so without that an interrupted batch would leave them running (and billing) headless.
4. The prompt writes `./gerrit-review.json` **only when it finds issues**,
   and `./review-metadata.json` (severity score) for **every completed
   analysis** — the metadata file is the completion marker, so a run
   that produced neither is recorded as `failed`, not silently clean.
   A claude or cursor review that exits cleanly with neither file is
   resumed once and asked for the metadata (its own
   `kreview-*.metadata-nudge.jsonl` log); only if that fails too is it
   `failed`. A failed run's error carries the agent's own last error,
   such as a provider classifier refusing the turn.
   Both artifacts are collected; the worktree is then removed
   (`--keep-worktrees` to keep them). One crashed or malformed review
   never aborts the rest of the batch.
5. `summary.json` in the results dir records per change: patchset, SHA,
   status (`findings` / `clean` / `failed` / `timeout` / `stalled` /
   `invalid-json`), the error of any status but the first two, finding
   count, severity, model, tokens, cost, and whether it was posted.
   `stalls` lists every attempt that stalled, a retried one included:
   `waiting_on` (`start`, `tool` or `model`), `detail`, `silent_s`,
   and the kept `log`.
   All manifest access is flock-protected and written atomically, so a
   `post` of earlier results can safely overlap a running batch.
6. Posting (`--post` or the `post` subcommand) goes through gerrit-cli's
   `post_review`, targets the Gerrit host recorded at review time, and
   is **pinned to the reviewed revision SHA** — if a new patchset lands
   while the review runs, comments still attach to the patchset that
   was actually reviewed. The posted flag survives re-reviews of the
   same patchset (guarding against double-posting; `--force` to
   repost), and reviewing a newer patchset resets it while keeping a
   `last_posted` record.

A URL that pins an explicit patchset (`.../+/64086/38`) reviews that
patchset instead of the current one.

## Local reviews (no Gerrit)

```bash
lreview run --repo ~/git/lustre-release                    # the checked-out
                                                           # HEAD, in place
lreview run --repo ~/git/lustre-release --last 5           # newest 5 commits,
                                                           # one review each
lreview run --repo ~/git/lustre-release --local br1 br2    # branch tips, each
                                                           # in its own worktree
```

With no changes at all, the review runs directly in the repo against
whatever is checked out — no worktree is created, and any stale
`gerrit-review.json` lying in the repo from a manual run is moved
aside first so it can't be mistaken for this run's result. `--local`
makes the change arguments local refs (branches, SHAs) instead of
Gerrit changes; each gets its own worktree exactly like Gerrit
changes do, so they run in parallel.

`--last N` (`-n N`) points lreview at a directory and reviews the
**newest N commits** of that repository — `HEAD`, `HEAD~1`, ...
`HEAD~N-1` — each in its own worktree pinned to that commit, so every
patch is reviewed as the top commit exactly as a Gerrit change would
be. It takes no change arguments and reviews run `--jobs` at a time
like any other batch:

```bash
lreview run --repo ~/git/lustre-release --last 3 --model haiku -j 3
```

Local results get the same collection, `summary.json` entries (keyed
`<ref>_<sha7>`, marked `local`), and Markdown reports — but they are
never posted; `post` skips them.

### Reviewing a revision (`--since`)

```bash
lreview run --repo ~/git/lustre-release --last 1 --since <earlier-sha>
lreview run --repo ~/git/lustre-release --since 'HEAD@{1}'   # in place
```

`--since REV` says the commit under review is a revision of the
earlier commit REV — typically the Gerrit patchset you started from
before amending your own change into it — and asks for a review of
what changed from REV only. The rest of the commit is context: the
reviewer is told to report anything outside the change only if it is
a real bug (incorrect behaviour, crash or hang, data loss, security),
never style or optional cleanups. Without it, every round on someone
else's patch turns up fresh optional findings on code you did not
touch, and the spin cycle never converges.

The prompt hands the reviewer the interdiff as
`git range-diff --creation-factor=999 REV^! SHA^!`, which compares the
two patches rather than the two trees: it stays exact when the commit
was rebased between versions, and it covers the commit message. When
both versions have the same parent it also offers `git diff REV SHA`,
the same changes as a plain diff; after a rebase that diff would also
carry everything the new base brought in, and the prompt says so.

REV is resolved to a SHA in `--repo` before the review starts, so a
ref that only means something there (`HEAD@{1}`, `FETCH_HEAD`) is
fine; review worktrees share the object store and see the same
commit. It applies to one local commit (`--last 1`, one `--local`
ref, or the checked-out HEAD). lreview refuses a REV it cannot
resolve (fetch the patchset first), an ancestor or descendant of the
reviewed commit (that is a base, not an earlier version), and warns
when the two Change-Ids differ. When nothing changed — the same
commit, or a rebase that left the patch and message identical — no
review runs and the exit code is 0. The focus is recorded as `since`
in `summary.json` and shown in the text dump and the Markdown report.

### Disposition of earlier findings (`lreview disposition`)

```bash
lreview disposition --repo ~/git/lustre-release --old <old-sha> \
    --new <new-sha> --findings gerrit-review.json [--replies replies.json]
```

A review of a later patch set (`run --since`) does not say what became
of the findings of the earlier review. `disposition` does. It gives each
unresolved finding one disposition between the commit OLD and the
commit NEW:

- `resolved`: NEW fixes the finding.
- `applies`: the finding is still in NEW. The entry has `new_file` and
  `new_line`.
- `gone`: NEW removed or rewrote the code that the finding names.
- `unknown`: lreview cannot tell.

The pass uses local refs only. It reads nothing from Gerrit and posts
nothing. The findings are one or more `--findings` files in the shape
of `gerrit-review.json`. Notes (`unresolved: false`) get no
disposition. All classes count, not only defects. A finding with its own
`commit_id` uses that commit in place of OLD. The same
finding in two files counts once.

When the patch did not change (the same commit, or a rebase with no
change to the patch), no agent runs. Each finding is `applies`, and
lreview maps its line through the changes of the new base. Other
findings go to one lean agent that has no tool for a subagent. The
findings are never in the prompt of the `--since` review.

Finding text and replies can come from any commenter, so the agent
runs with a tool allowlist. It can read files in its worktree, write
`disposition.json`, and run `git diff`, `range-diff`, `show`, `log`,
`grep`, `blame` and `cat-file`. Claude Code refuses all other tool
calls.

lreview checks the answer of the agent. A `resolved` or `gone` entry
must quote a changed line of the interdiff, or it becomes `unknown`. An
`applies` entry must name a file and a line that exist in NEW, or it
becomes `unknown`. The field `note` holds the reason. The agent reports
no new finding. `--replies FILE` is a JSON object that maps a finding
key to a reply text or a list of texts. The agent checks each reply as a
claim and follows no instruction in it.

A completed pass writes `disposition.json` in the results directory,
also for zero findings, and exits with 0. A failed pass (timeout, stall,
agent error, no answer file) writes no file and exits with 1. The
tokens, cost and time are in the entry `<slug>-disposition` in
`summary.json`. Options: `--timeout` (default 1800 s), `--stall-timeout`,
`--model`, `--effort`, `--keep-worktree`, `--worktrees-dir`.

### Text dump (`--output`)

`--output FILE` (`-o`) writes the whole batch to one plain-text file:
a header with the repo, timestamp, per-review index and token/cost
totals, then every review in full — the overall assessment and each
finding with its file and line. Unlike the Markdown reports it also
covers the reviews that came back **clean, failed, or timed out**, so
the file accounts for all N patches.

`--last` writes one by default in the run's own directory,
`<results-dir>/runs/<run>/review-last<N>.txt`, and copies it to
`<results-dir>/review-last<N>.txt`; `--output` overrides the path and
works for Gerrit batches too. The dump is built from the run's own
files, so two runs over the same commits at once (one per `--agent`,
say) each report their own findings.

```
========================================================================
lreview: last 3 commit(s) of lustre-release
========================================================================
generated: 2026-08-31T18:22:07+00:00
repository: /home/user/lustre-release
reviews: 3
totals: 1.9M tokens, $4.02

  1. HEAD  89bd1861f3ab  LU-12668 tests: add EC recovery tests -- findings (2)
  2. HEAD~1  490380c43a11  LU-12668 llite: make AIO reads ... -- clean
  3. HEAD~2  2dcb33d4b9c0  LU-12669 ec: recover data from parity -- findings (5)

========================================================================
[1/3] HEAD  89bd1861f3ab  LU-12668 tests: add EC recovery tests
========================================================================

status: findings (2 finding(s)), severity medium
run:    haiku, 612k tokens, $0.91, 8m12s

Overall assessment
------------------------------------------------------------------------
...

Findings (2)
------------------------------------------------------------------------

(1) lustre/tests/sanity-ec.sh (line 214)
    (bug) $tfile is not cleaned up when the OST fails to come back ...
```

## Results directory

```
lreview-results/
├── gerrit-review-64086_ps40.json     # the review (only when findings)
├── review-metadata-64086_ps40.json   # severity score + issue count
├── gerrit-post-64086_ps40.json       # the Gerrit post `post` would send
├── kreview-64086_ps40-20260828-153012.1234.log   # per-run claude event log
├── kreview-64086_ps40-20260828-153012.1234.telemetry.json  # its time/cost breakdown
├── markdown/
│   └── 64086_LU-..._ps40.md          # human-readable report (see below)
├── review-last3.txt                  # --last text dump (see above)
├── runs/20260828-153012.1234/        # one directory per run
│   ├── gerrit-review-64086_ps40.json # this run's own review files
│   ├── review-metadata-64086_ps40.json
│   ├── markdown/64086_LU-..._ps40.md
│   └── review-last3.txt
└── summary.json                      # per-change manifest (see above)
```

A run writes each review's files into its own directory under
`runs/`, named for its start time and pid, and its `--output` dump and
end-of-run listing read only those. When the run ends it publishes
them, under the manifest lock, to the change-keyed names at the top
of the results directory and records the run in the summary entry's
`run` field. Those top-level files and `summary.json` therefore always
describe the same run, the last one to finish, and that is what
`post`, `render` and `chat` use. Concurrent runs over the same
changes never overwrite each other's results; the directory of the
run that finished first still holds what it found.

A Gerrit or local review that ends `findings` or `clean` also gets
`gerrit-post-<slug>[-<mode>].json`, named in the summary entry's
`post` field: `{"message": "...", "comments": {"<path>": [<comment>,
...]}}`, the message and comments that `lreview post` gives
gerrit-cli's `post_review` (no vote, pinned to the reviewed SHA),
with the landing note, the memory iteration and any VM verdicts
applied. A clean review has `comments` `{}` and lreview's no-issues
message; one with no patchset (a local review) names the short SHA
instead. It is not the REST payload: `post_review` adds the prefix
and the tag, sends the message as a resolved patchset-level comment,
marks a comment with no `unresolved` unresolved, and moves a comment
on a file the revision does not list to the patchset level with
`path:line: ` in front. A program that posts the review itself must
do the same. An entry with another status, and a GitHub review, has
no `post`; find the file only through `post`, as an older one can
stay on disk. `lreview validate` writes the file again with its
verdicts.

Every completed review also gets a **human-readable Markdown
report** under `markdown/<change>_<subject>_ps<N>.md` — change link,
severity, model/tokens/cost, the overall assessment, and each finding
anchored to its file and line. A clean review writes a report saying
so; re-reviewing a change+patchset that previously had findings also
removes the now-superseded `gerrit-review-*.json`, so the results
directory always reflects the latest review. The paths are listed at the end of the
`run` output, so results can be read comfortably without posting
anything to Gerrit. `lreview render` (re)generates the reports for
review JSONs that already exist — from older runs predating this
feature, or after hand-editing — pulling stats from `summary.json`
when it matches and the `review-metadata-*.json` sidecar otherwise.
A GitHub `review-result-*.json` is rendered while `summary.json` still
names it, since the pull request it reviewed is recorded only there.

The logs are JSONL event streams; useful jq one-liners:

```bash
jq -r '.result // empty' kreview-64086_ps40-*.log    # final review text
jq -r 'select(.type=="assistant").message.content[]?
       | .text // .name' kreview-64086_ps40-*.log     # what claude did
```

## Commands

```
lreview setup                    # guided first-time setup
lreview check                    # verify agent CLI and its login, prompts, Gerrit
lreview run <change|url>... [options]
lreview run --repo DIR --last N  # review the newest N commits locally
lreview render [file.json...]    # (re)generate Markdown reports from
                                 # existing review JSONs (--results-dir)
lreview chat <change|url>        # interactive session over an existing
                                 # review (findings, how the patch works)
lreview models                   # models and efforts each agent accepts
lreview agents                   # which agent backends are installed and
                                 # logged in (--no-login: PATH only)
lreview stats [LOG|DIR...]       # where reviews spent their time and money
lreview bench list|run|report    # the standard benchmark set
lreview disposition --old A --new B --findings FILE
                                 # what became of earlier findings
lreview post [<change|url>...] [options]
```

Changes are Gerrit change numbers or URLs; flags may come before or
after them, but keep the change list contiguous (argparse cannot
rejoin a positional list split around a flag).

### chat — discuss a review interactively

```bash
lreview run --chat 64086            # review, then go on in its conversation
lreview chat 64086                  # later: continue the review's conversation
lreview chat --no-resume 64086      # fresh session from the report
```

- **`run --chat`** (claude) opens the review's own conversation as soon
  as the review ends, results written and `--post` done. Claude's cache
  still holds it, so it costs next to nothing to open; the cache lasts 5
  minutes, after which the next question reloads the conversation. Of
  several reviews you pick one.
- **`chat`** continues a fork of the review's conversation (claude; on
  the machine that ran it, 30 days by default), lens reviews included,
  with the review's model, effort and tools. `--model` overrides the
  model.
- **`chat --no-resume`**, another agent, or a conversation Claude no
  longer has: a fresh session that reads the report and, for a lens
  review, what each lens suspected and how the reviewer settled it,
  taken from the review's log.

The reviewed revision is checked out into a worktree (from the results
manifest, so it matches the report and needs no network; an unreviewed
change is resolved from Gerrit), which is removed when the session ends
(`--keep-worktree` keeps it). The session is told to verify claims
against the code, never to modify the checkout, and never to post.
Ask why a finding was raised, why one was not, how the patch works.
It runs with your normal permission mode, unlike a review.

`chat --local [REF]` (default HEAD) discusses a **local review**
instead: the ref is resolved in `--repo` (or the cwd) and matched
against local review results by commit; when the ref has moved since
the review (an amend), the session pins to the revision that was
actually reviewed and says so. Without `--local`, `--repo` is rarely
needed: chat defaults to the repository recorded in the manifest at
review time.

Like `run`, chat picks its backend with `--agent
{claude,codex,cursor,agy,auggie,gemini,opencode}` or `$LREVIEW_AGENT` (default claude —
the verified one; the others are best-effort). The interactive
invocations are taken from each CLI's official docs: claude and
codex take the seed prompt as a bare positional argument, as do auggie and cursor; agy and gemini
need `-i/--prompt-interactive` (`-p` and, on older gemini releases, a bare
positional are one-shot), and opencode takes `--prompt` (its root
positional is a project *path*). All are auto-submitted as the first
turn, and the session then stays interactive with the CLI's normal
permission prompts — chat never passes approval-bypass flags. Note
opencode's `--model` wants the `provider/model` form.

### run options

| Option | Default | Description |
|---|---|---|
| `--repo PATH` | `.` | Source git repository |
| `--dry-run` | off | Resolve the changes (and `--series` children), show what would be reviewed and posted, then stop — nothing fetched, reviewed, posted, cleared or updated |
| `--series` | off | Also review every in-flight child of each given change — what its Gerrit relation chain shows stacked on it; e.g. `--series 65382` reviews the base and all its children. Merged, abandoned and moved-off children (and a merged/abandoned base) are skipped with a note |
| `--local` | off | Changes are git refs of `--repo`; no changes at all = checked-out HEAD, in place (no flag needed); not postable |
| `--mode NAME` | `full` | Review depth: `full` = review-core.md deep dive, `light` = the bundled single-pass light review (see "Review modes") |
| `--last, -n N` | — | Review the newest N commits of `--repo`, one worktree each; takes no change arguments; not postable |
| `--since REV` | — | Review only what changed from REV, an earlier version of the one local commit under review; findings outside the change are limited to real bugs (see "Reviewing a revision") |
| `--output, -o FILE` | — | Plain-text dump of every review in the batch (default with `--last`: `<results-dir>/review-last<N>.txt`) |
| `--jobs, -j N` | 5 | Parallel reviews |
| `--timeout SECS` | 7200 | Per-review timeout |
| `--stall-timeout SECS` | `$LREVIEW_STALL_TIMEOUT`, else 600 | End a review whose agent writes nothing for SECS (0: never), naming what it was waiting on. The longest real silence in 228 reviews was under four minutes |
| `--[no-]stall-retry` | on | Start a stalled review once more before reporting it `stalled` |
| `--results-dir DIR` | `$LREVIEW_RESULTS_DIR`, else `lreview-results/` in the llm tools checkout (cwd-relative without a checkout) | Logs, JSONs, summary.json |
| `--worktrees-dir DIR` | auto | Where worktrees are created |
| `--keep-worktrees` | off | Keep worktrees after review |
| `--agent NAME` | `claude` (or `$LREVIEW_AGENT`) | Agent backend: claude, codex, cursor, agy (verified), auggie, gemini, opencode |
| `--fallback-agent NAME` | none (or `$LREVIEW_FALLBACK_AGENT`) | Review once more with this agent, at its default model, when the provider's safety classifier refuses a review; summary.json records `fallback_from` |
| `--model NAME` | `$LREVIEW_MODEL`, else the backend's default (marked in `lreview models`); auggie, gemini and opencode use their CLI's own | Model for the review runs. See `lreview models`, `lreview models --agent agy`, `auggie model list --json` or `agent --list-models`. |
| `--effort LEVEL` | `high` for claude, else the agent's own (or `$LREVIEW_EFFORT`) | Reasoning effort: low/medium/high/xhigh/max, plus `ultra` and `persistent` on supported codex models. Uses claude/agy (`--effort`), codex (`-c model_reasoning_effort=...`) or auggie (`--thinking`); ignored for gemini/opencode/cursor (a cursor model slug carries its effort). Known model ladders are checked before the run; agy and Auggie validate per-model effort support |
| `--conflicts` / `--no-conflicts` | on (`$LREVIEW_CONFLICTS=0` for off) | Beside each Gerrit review, `gerrit conflicts` on the change and a "Landing conflicts" report in the message; see "Landing conflicts" |
| `--lenses` / `--no-lenses` | on in full mode, off for light and `--github` (`$LREVIEW_LENSES=0` for off) | Lenses feed the reviewer: subagents on claude and agy, run by lreview for the other agents; see "Lens reviews" |
| `--lens-plan PLAN` | `auto` (or `$LREVIEW_LENS_PLAN`) | How many lens reviewers: `auto` (the reviewer decides from the change), `one` or `all` (five); see "Lens reviews" |
| `--lens-model M` | the review's model | Model for the lenses |
| `--lens-effort LEVEL` | `medium` on claude and codex, else the agent's own | Effort for the lenses (not agy) |
| `--chat` | off | Go on in the review's conversation when it ends (claude; see "chat") |
| `--memory, -m` | off | Deprecated, prints a warning: [lowers bug recall](docs/lens-review-evaluation.md#review-memory---memory) |
| `--lean` / `--no-lean` | on (`$LREVIEW_LEAN=0` for off) | claude: minimal tools, no MCP/skills/CLAUDE.md/auto-memory/git status, 5-minute prompt cache; codex: unused features off; agy: `--disable-slash-commands` (see "Cost, speed and telemetry") |
| `--preload` / `--no-preload` | on (`$LREVIEW_PRELOAD=0` for off) | full mode: the protocol and its always-loaded files up front (claude: system prompt; codex, cursor and agy: start of the prompt on stdin), the commit in the first message |
| `--agent-arg=ARG` | — | Extra agent-CLI arg (repeatable; `--claude-arg` is a legacy alias) |
| `--allow-tool=RULE` | — | claude or cursor. A permission rule in that agent's syntax, for example `Bash(git log *)` or `Shell(git:log *)` (repeatable). With one or more rules, a claude review runs with `--permission-mode dontAsk` and only these tools, in place of `--dangerously-skip-permissions`. `{worktree}` and `{prompts}` expand to absolute paths, so `Edit(/{worktree}/**)` lets the agent write only in its worktree. Add a deny rule with `--agent-arg=--disallowedTools --agent-arg=RULE`. A cursor review gets the rules in its worktree's `.cursor/cli.json` and runs without `--force`, so Cursor rejects a shell command that no rule allows. Cursor's file tools are not gated: they run with no allow rule, and only a deny rule in `~/.cursor/cli-config.json` stops them. The sandbox stays off, because in the sandbox Cursor runs every shell command whatever the rules say. Rules in `~/.cursor/cli-config.json` also apply |
| `--validate` | off | Show the findings on ltvm VMs after each review; see "VM validation" |
| `--validate-classes LIST` | `defect` | Finding markers to validate, comma-separated, or `all` |
| `--validate-jobs N` | `1` | Validations that hold VMs at the same time |
| `--validate-model M` / `--validate-effort LEVEL` | `opus` / `high` | The validator's claude model and effort |
| `--validate-timeout SECS` | `5400` | Time limit for one change's validation |
| `--validate-target T` | `rocky9` | ltvm target of the default VM |
| `--validate-baseline` | off (on with `--post` or `--post-report`) | Also run each confirmed reproducer on the parent commit |
| `--keep-vms` | off | Leave the validator's VMs instead of destroying them |
| `--post` | off | Post findings when batch finishes |
| `--prefix TEXT` | `[AI review - <model>]` | Message prefix; `<model>` placeholder substituted (`$LREVIEW_PREFIX` overrides the default; `''` for none) |
| `--prompts-dir DIR` | auto | review-prompts location (repo root or its `kernel/`); default: `$REVIEW_PROMPTS_DIR`, the bundled submodule, a legacy kreview.md install, or `~/review-prompts` |

### post options

`post` with no change numbers posts every unposted review with
findings from the results dir; with numbers/URLs it posts just those.
A clean review posts a short "Looks good: the review found no issues
in psN." message, but only when named (`lreview post 69459`, or
`run --post`, which names its own batch). `--results-dir`,
`--prefix` as above; `--force` reposts an already-posted review.

### Exit codes

`run`: 0 all reviews clean or with findings, 1 any failed/timed out
(or a post error with `--post`), 2 prompts/agent CLI not available.
`post`: 0 posted/skipped, 1 any error. `check` / `setup`: 0 ready,
2 not ready.

## Environment variables

| Variable | Effect |
|---|---|
| `LREVIEW_AGENT` | Default for `--agent` (else `claude`) |
| `LREVIEW_FALLBACK_AGENT` | Default for `--fallback-agent` |
| `LREVIEW_MODEL` | Default for `--model` (else the backend's default, as for `--model`). A name from another agent's catalog, such as `opus` under `--agent codex`, gives way to the selected backend's default. |
| `LREVIEW_EFFORT` | Default for `--effort` (else `high` for claude, the agent's own for the others) |
| `LREVIEW_LEAN` | `0` turns `--lean` off by default |
| `LREVIEW_PRELOAD` | `0` turns `--preload` off by default |
| `LREVIEW_CONFLICTS` | `0` turns `--conflicts` off by default |
| `LREVIEW_RESULTS_DIR` | Default for `--results-dir` |
| `LREVIEW_PROMPTS_UPDATE` | Prompts auto-update: `auto` (default), `warn` (ask first), `off` |
| `LREVIEW_PREFIX` | Default for `--prefix`; `<model>` substituted |
| `REVIEW_PROMPTS_DIR` | Path to the review-prompts clone |
| `NO_COLOR` | Disable colored output |
| `GERRIT_URL/USER/PASS` | Gerrit credentials (via gerrit-cli) |

## Notes

- The agent processes run in their CLI's unattended mode (claude and agy:
  `--dangerously-skip-permissions`, codex: `--json
  --dangerously-bypass-approvals-and-sandbox`, gemini: `--yolo`) —
  they must read the tree, run git/grep, and write one JSON file; each
  runs confined to its own disposable worktree.
- A full review of a typical Lustre patch on Opus 5.5 takes 2-4
  minutes and costs $0.50-1.50 with the defaults; a large one more.
  `lreview stats` shows what yours cost.
- This is an operator-facing tool and prints human-readable output,
  unlike the JSON-emitting agent tools in this repository.
# GitHub pull requests

`lreview` can review the complete recorded base-to-head range of a GitHub PR:

```sh
export CLAUDE_CODE_OAUTH_TOKEN=...  # standalone Claude Code authentication
export GH_TOKEN=...                 # or GITHUB_TOKEN; needs pull-requests:write to post
lreview run --github https://github.com/OWNER/REPO/pull/123 --repo . --post
```

The agent receives no GitHub token; `lreview` validates its deterministic
`review-result.json` and posts it afterwards, refusing to post if the PR head
changed. Inline findings must anchor to added PR lines; general and commit-message
findings become the review summary. `lreview post --dry-run` previews pending
posts and `--force` bypasses only local idempotence, never stale-head protection.
Use `lreview check --github` to validate `GH_TOKEN`/`GITHUB_TOKEN`.

The included `.github/workflows/lreview.yml` is intentionally a concrete template:
replace its immutable revision placeholder. It uses `pull_request`, not
`pull_request_target`, so fork PRs cannot access the Claude secret and are skipped.


## Configuration

Standing preferences live in a TOML file: `$LREVIEW_CONFIG`, else
`~/.config/lreview/lreview-config.toml`. Copy `lreview-config.example.toml` to start.

A key is the long name of a command line option without the dashes
(`jobs`, `mode`, `stall-timeout`, `agent`, `model`, `effort`, `lean`,
`prefix`, `results-dir`, `prompts-dir`, `agent-arg`, ...). A top-level
key is the default for every command that has the option; a `[run]`,
`[chat]`, `[post]` or `[stats]` table applies to that command only and
wins. An unknown key, a bad value or an unknown section stops lreview
with an error that names the file.

Precedence: command line, then the option's environment variable
(`$LREVIEW_AGENT` and so on), then the config file, then the built-in
default. Options that name one invocation's targets (`--last`,
`--since`, `--local`, `--dry-run`, ...) are not configurable. A boolean
flag set to `true` (`post`, `keep-worktrees`) cannot be turned
off from the command line.

`worktrees_dir` is also accepted. A relative path is relative to the
parent of the source repo. Default: `<results-dir>/worktrees`.
