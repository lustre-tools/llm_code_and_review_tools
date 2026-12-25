---
name: lreview-spin-cycle
description: This skill should be used to run AI patch reviews with lreview - "review these commits before I push", "run lreview on this change", "do a local review pass", "review the last two commits", "post the AI review to Gerrit", "review this GitHub PR", "what did the review find". Covers the pre-push spin cycle, triaging findings, when to stop spinning, and the comment-bloat trap that long review cycles create.
version: 0.1.0
---

# The lreview spin cycle

`lreview` runs the review-prompts deep-dive review on commits in parallel,
one headless agent per change, each in its own git worktree. It reviews
local commits (no Gerrit change and no push needed), Gerrit changes, or a
GitHub PR.

The point of a local pass is that human reviewers and bots do not spend a
round trip on findings a local run already catches.

## Running a local pass before pushing

```bash
lreview run --repo <tree> --last 2 -o /tmp/lreview1.txt
```

- `--last N` reviews the newest N commits of `--repo`, each in its own
  worktree pinned to that commit. The working tree is untouched.
- Local results are never posted: `--post` on a `--last`, `--local` or
  HEAD review only prints a note. Posting is for Gerrit change numbers and
  GitHub PRs (below).
- A review whose agent writes nothing for 10 minutes is killed and run
  once more; if it stalls again it ends `stalled`, with an error naming
  what it waited on (the model, or the command or tool call that never
  returned). Do not kill a quiet review by hand; rerun a `stalled` one
  if it matters. Raise `--stall-timeout SECS` only when the review has to
  run something slow, such as a build.
- Per-review timeout defaults to 7200s. Run it in the background with
  output redirected to a file, using the harness's own mechanism: Claude
  Code's `run_in_background`, or whatever the run's instructions specify.
  Where those instructions say how to run or wait on background work (for
  example, no detached `&` jobs), they win over this skill.
- Wait on the run's **pid** or on its output. Never wait on a `pgrep -f`
  pattern naming the command: the waiting shell's own command line
  contains the pattern, so `pgrep` matches the waiter itself and the loop
  never ends -- reporting the run as still going long after it finished.
  The same trap makes `pkill -f <cmd>` kill the shell that runs it, before
  it kills anything else. In a plain shell with no harness rules:

  ```bash
  lreview run --repo <tree> --last 6 -o /tmp/r1.txt > /tmp/r1.console 2>&1 &
  lrpid=$!
  while kill -0 $lrpid 2>/dev/null; do sleep 30; done
  ```
- One log per commit lands in the results directory as
  `kreview-<ref>-<timestamp>.log`; `-o` also writes one plain-text dump of
  the whole batch, including the clean commits.
- `--mode light` is one cheap focused pass instead of the deep dive.
  `--jobs N` controls parallelism (default 5).

## The cycle

1. Run `lreview run --repo <tree> --last <N> -o <out>`.
2. Triage **every** finding: fix it, or decide it is wrong or out of scope
   and be able to say why. Do not silently skip any.
3. Amend the commits. Do not stack fixup commits -- the point is that the
   pushed patch is already clean.
4. Re-run on the amended commits.
5. Repeat until two rounds in a row are clean.

A clean round is one that turns up nothing but wording or style items and
findings you consciously decline. Applying a clean round's wording or
style fixes does not reset the count, so the next round on that amended
commit can be the second clean one; a round that leads to a real code fix
resets the count to zero.

lreview reviews the whole commit, and each round's findings vary from run
to run. When your change is a small part of the commit -- answering review
comments on someone else's patch, adding a man page -- rounds that keep
re-reviewing code you did not touch never converge. `--since REV` limits a
round to what changed since `REV` (the reviewer reports code outside that
only for a real bug), but it is a shortcut for after the whole commit has
been reviewed, not a substitute for reviewing it:

- The first two rounds always review the whole commit, without `--since`.
- Keep reviewing the whole commit while a round finds anything serious: a
  real defect (wrong behaviour, a crash or hang, data loss, a security
  hole, a test that is wrong or does not test the fix) or a requirement
  you missed. Wording, style, naming and optional cleanups are not serious.
- Once a whole-commit round (the second or later) finds nothing serious,
  that commit has been reviewed. Note its hash (`git rev-parse HEAD`)
  *before* you amend in that round's wording and style fixes, and review
  later rounds with `--since <that hash>`:

```bash
lreview run --repo <tree> --last 1 --since <hash> -o /tmp/lreview3.txt
```

- Keep the same `--since` hash on later rounds, so each one sees all that
  you changed since the reviewed commit. It takes one commit, and runs no
  review at all when nothing changed.
- A serious finding in any round, `--since` or not, puts you back to
  whole-commit rounds until one finds nothing serious.

In a `--since` round, judge the round by what it finds in your own change:
fix a finding elsewhere only if it is a real bug, and it does not reset
the count.

## When to stop

Rounds converge on wording, not bugs. Stop after two clean rounds in a
row, not one: runs are not deterministic, and the next pass can find what
a clean one missed. Past that, further rounds cost roughly $1-2 and 3-6
minutes a commit with the lenses, more on a large one (`lreview stats`
shows what yours cost), and mostly churn prose. When your change is small -- a few
lines, with a check that exercises it directly, and no new locking,
interface, or on-disk or wire format -- both whole-commit rounds may be
`--mode light`; a light round that finds anything serious puts you back to
full rounds.

Keep the rounds independent: do not feed one round's findings to the
next.

Reviews run on Sonnet by default; on the benchmark it found as many
known bugs as Opus at under half the cost and time.

Before you spend another round on the same backend, get a second
opinion from a different backend. Run `lreview agents`. It shows
which backends are installed and logged in. Use the first one in this
list that it reports as `ready`:

1. `codex`. On the benchmark it found the most known bugs. Some of
   them, both Claude models missed.
2. `cursor`, which runs the Cursor `agent` CLI. Its models are
   different from the Claude and codex models.
3. The other Claude model (`--agent claude --model opus`), when no
   other backend is ready.

```bash
lreview agents                   # which backends are ready
lreview run --repo <tree> --last 2 --agent codex -o /tmp/lreview-2nd.txt
lreview run --repo <tree> --last 2 --agent cursor -o /tmp/lreview-2nd.txt
```

The second backend can run at the same time as the first, on the
same commits. Give each run its own `-o` file and read that: each run
keeps its results in its own directory, `lreview-results/runs/<run>/`.
The shared files at the top of `lreview-results/` (and what `lreview
post` sends) belong to whichever run finished last.

Use the default model of the backend. `lreview models --agent <name>`
lists the other models:

- claude: sonnet, opus, fable and haiku.
- codex: astra, sol, terra, luna and spark, with an `--effort` level.
- cursor: the slugs from `agent --list-models`. Each slug includes the
  effort.

A second backend often finds real defects that more rounds on the
first backend do not find. Different backends fail in different ways.

Inside a Patch Watcher run, use lreview for reviews. Do not start
`claude`, `codex` or `agent` yourself. A Claude run has no `codex`,
so `lreview agents` decides which second opinion is ready.
Results go to `$LREVIEW_RESULTS_DIR`, which the run sets to its own
tmp.

## Lens reviews (the default)

A full-mode review is a lens review unless you pass `--no-lenses`, on
every agent but cursor. There are five lenses, one per class of bug
(concurrency, lifecycle, data, semantics, build). The reviewer decides
from the change how many lens reviewers carry them, from one with every
lens for a small fix to five for a large change, gives each the questions
to settle first, and verifies everything they find. On the benchmark one
lens review with five of them found more known bugs than three plain
rounds together, at about 2x the cost of a plain round
with the default medium-effort lenses (`--lens-effort high` costs twice
as much again and found no more; `lreview/docs/lens-review-evaluation.md`).

Leave the plan to the reviewer. `--lens-plan all` forces the five and
`--lens-plan one` a single lens reviewer; use them only when the user
asks, or when you can say why the reviewer's plan was wrong.

So every full round of the cycle above, the second opinion included,
is a lens review; do not add `--lenses`. Pass `--no-lenses` only when
the user asks for a plain review. Light rounds (`--mode light`) run
without lenses. On codex and the other backends lreview runs the
lenses itself, as separate sessions that share no cache, so they cost
more there than on claude. Reviews are the easy way to spend a week's
allowance: before making many patches each go through several rounds on
one backend, check its usage and multiply it out. A cursor round is an
ordinary review unless you pass `--lenses`: on the bench, cursor lenses
found no more than a second ordinary run, at 3.5x to 5x the cost.

## The comment-bloat trap

The strong pull during a spin cycle is to answer each finding by adding an
explanatory comment. That is how a 5-line function grows a 16-line header,
and it is the default failure mode of a long cycle.

Fix the code, or reply on the patch and decline. A comment written to
preempt a reviewer is noise to the next human reader.

Before pushing, re-read every comment the patch adds and delete the ones
that exist only because a reviewer asked. Lustre code is sparsely
commented; match it. Never hedge in a comment -- one wrong "belt and
braces" line drew three separate rounds of reviewers proposing to delete
correct code.

## Gerrit and GitHub

```bash
lreview run 64086 64087 --repo lustre-release   # review, do not post
lreview post                                    # post what was collected
lreview run 64086 --post                        # review and post
lreview run --github <pr-url> --repo <path> --post
lreview chat 64086                              # ask about an existing review
lreview render                                  # re-render collected JSON to Markdown
```

Posting is pinned to the reviewed patchset revision and guarded against
double-posting. Posted messages carry a prefix (`--prefix`, default
`[AI review - <model>]`, with `<model>` substituted).

## Setup and health

```bash
lreview check     # agent CLI and its login, review prompts, Gerrit
lreview setup     # guided first-time setup; offers to clone review-prompts
```

`lreview` needs three things: an agent CLI on PATH (`claude` by default,
each with its own login), a review-prompts checkout
(`--prompts-dir` / `$REVIEW_PROMPTS_DIR`, else the `review-prompts`
submodule bundled in this repo, which `install.sh` initializes, else
`~/review-prompts`), and
Gerrit credentials for anything that touches Gerrit -- the same ones
`./install.sh --configure --only gerrit` writes.

Unlike the other tools in this repo, `lreview` is operator-facing: it
prints human-readable coloured output, not JSON, and has no `--envelope`.

## Reviewing a backport

`lreview` detects a port from its `Lustre-change:` trailer and tags each
finding `BACKPORT`, `UPSTREAM` or `UPSTREAM-BLOCKER`. See "Backport reviews"
in `lreview/README.md`.

- Fix `BACKPORT` findings in the port.
- An `UPSTREAM` finding does not make a round unclean. Check it. If it is
  real, report it against master. The fix lands on master and gets its own
  port. Do not fix it in this port.
- An `UPSTREAM-BLOCKER` stops the port until master has the fix. Tell the
  user at once.

The user may override the `UPSTREAM` and `UPSTREAM-BLOCKER` directives by
asking you to fix upstream defects in the port.

## Reporting findings back

Say what was found and what was done with each item: fixed, or declined
and why. Say plainly whether the round was clean and how many clean rounds
in a row that makes -- the second one is the signal to stop.
