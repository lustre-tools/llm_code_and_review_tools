# Maloo Tool

A thin, LLM-agent-focused CLI for the Maloo Lustre CI test results system
(`https://testing.whamcloud.com`).

## Installation

```bash
pip install -e .
```

## Configuration

Set environment variables:

```bash
export MALOO_USER="your-username"
export MALOO_PASS="your-password"
```

The server URL defaults to `https://testing.whamcloud.com`. Override it
with the `MALOO_URL` environment variable. Variables may also be placed
in a `.env` file; the first existing of `~/.config/maloo-tool/.env`,
`/shared/support_files/.env`, `./.env` is loaded (values do not override
variables already set in the environment).

API reads wait 10s to connect and 60s for a reply; `MALOO_TIMEOUT`
overrides that, as `READ` or `CONNECT,READ` seconds (`120`, `10,120`).
A dropped connection, a timeout or a 502/503/504 is retried, four
attempts in all, before the command fails with `CONNECTION_ERROR` or
`TIMEOUT` (exit 5).

Suite and subtest names are cached in
`$XDG_CACHE_HOME/maloo-tool/script-names.json` (default
`~/.cache/maloo-tool/`), per server: a script's name never changes, and
looking names up is most of the requests `top-failures` and
`test-history` make. Deleting the file is always safe.

## ID Types

Maloo uses two distinct UUID types:

- **Session UUID** — identifies a full test session (used with `session`, `failures`, `retest`; a full Maloo session URL is also accepted)
- **Test set UUID** — identifies a suite run within a session (used with `subtests`, `bugs`, `logs`; `bugs` also accepts a subtest UUID)

Both can be found in the output of `session` and `failures`.

The two kinds are easy to mix up. `session` and `failures` given a test set
UUID show the session that holds the test set, and add `resolved_from`
(`id_kind`, `test_set_id`, `session_id`) to say so. An id that is neither
kind is `NOT_FOUND`. `subtests`, `logs`, `bugs`, `link-bug`, `reject-bug`
and `raise-bug` given a session UUID fail with `INVALID_INPUT` (exit 4),
and the message names `maloo session <id>`, which lists the session's test
sets. `link-bug` and `raise-bug` check before they send anything.

## Quick Start

```bash
# Session overview: suites with pass/fail counts
maloo session <session-UUID>
maloo session <session-UUID> --status FAIL

# Drill into failures: failed subtests with error messages
maloo failures <session-UUID>

# All subtests for a suite (default: FAIL only; use --all for everything)
maloo subtests <test_set-UUID>
maloo subtests <test_set-UUID> --status PASS

# Bug links for a test set (use --related to include links from child subtests)
maloo bugs <test_set-UUID>

# Find test sessions for a Gerrit review (current/latest patchset only by default)
maloo review 54225
maloo review 54225 --patch 3         # a specific patchset
maloo review 54225 --all-patchsets   # every patchset ever uploaded (slow)
maloo review 54225 --commit <sha>    # skip auto-resolution, query an exact revision

# List recent sessions
maloo sessions --branch lustre-master
maloo sessions --branch lustre-master --failed --days 14
maloo sessions --host onyx-53vm1 --days 3

# Most common failures on a branch
maloo top-failures lustre-master --days 7 --limit 10

# Each failure of one test over the whole range, newest first, with its
# job, change and bug links, and how rare it is among the suite's runs
# (--branch takes a test job name, or "all")
maloo test-history test_39b --suite sanity --days 30
maloo test-history test_39b --suite sanity --branch lustre-reviews --days 7
maloo test-history test_39b --suite sanity --branch all

# Pass entries and pass/fail counts of the newest sessions only
maloo test-history test_39b --suite sanity --all
maloo test-history test_1b --branch lustre-reviews    # no --suite: same walk

# Queue status
maloo queue --branch lustre-master
maloo queue --review 54225

# Prioritize a build's waiting sessions (check first with --dry-run;
# needs Maloo's prioritize permission, which many accounts lack)
maloo prioritize 134303 --dry-run
maloo prioritize 134303 --idx 41

# Abandon a build's queued or running sessions (no undo; needs
# Maloo's abandon permission)
maloo abandon 134303 --dry-run
maloo abandon 134303 --idx 41

# Request additional test sessions for an existing build (what Maloo's
# "Test-Parameter request" form does; optional once Maloo has voted)
maloo request-tests 134964 "testgroup=review-dne-selinux-ssk-part-2 testlist=sanity-sec"
maloo request-tests 134964 "testlist=sanity env=ONLY=56"

# Download test logs (optionally grep inside)
maloo logs <test_set-UUID>
maloo logs <test_set-UUID> --grep "test_81a"
# Add the per-test debug_log (lctl dk), dmesg and test_log files
maloo logs <test_set-UUID> --test-logs
# The session logs of a test session (Autotest, console and syslog
# logs); --name limits the download to the files that match a glob
maloo logs --session <session-UUID> --name 'autotest_*'
```

## Output Format

All commands print the JSON data payload by default (on failure, the
error object is printed and the exit code is non-zero). Add `--pretty`
for human-readable formatting:

```bash
maloo session <uuid> --pretty
maloo failures <uuid> --pretty
```

Pass the global `--envelope` flag (before the subcommand) to wrap
output in the full response envelope:

```bash
maloo --envelope session <uuid>
```

```json
{
  "ok": true,
  "data": { ... },
  "meta": {
    "tool": "maloo",
    "command": "session",
    "timestamp": "2024-01-15T10:30:00Z"
  }
}
```

(The envelope may also include a `next_actions` list of suggested
follow-up commands.)

## Commands

### Session and Failures

| Command | Description |
|---------|-------------|
| `maloo session <session-UUID>` | Session overview: suites, pass/fail totals (filter suites by `--status`) |
| `maloo failures <session-UUID>` | Failed subtests with error messages for each failed suite, each with its `id` (the subtest id to give `link-bug` and `raise-bug`). A failed `test_cleanup` carries a `note`: its status is Autotest's timeout, not the error. `--cleanup-error` downloads that suite's logs to a temporary directory and adds the error from the suite log as `cleanup_error` |
| `maloo subtests <test_set-UUID>` | All subtests for a suite, each with its `id` (filter by `--status`); a failed `test_cleanup` carries the same `note` |

### Bugs and Retesting

| Command | Description |
|---------|-------------|
| `maloo bugs <test_set-or-subtest-UUID>` | JIRA bug links for a test set or subtest, including those on its child subtests (`--direct-only` for its own); each gives `ticket`, `state` (accepted/pending/rejected) and the `subtest` it is attached to |
| `maloo link-bug <UUID> <TICKET>` | Associate a Jira bug with a failed subtest, or with a test set when the cause is outside the test. The tool works out the type from the id; a `--type` that does not match it fails with `INVALID_INPUT`. Reads the link back and reports the `state` Maloo stored. An existing pending link (Maloo's auto-link by signature) is accepted the way the web UI's Accept does it, and reported with `previous_state: pending` (`LINK_ACCEPT_FAILED` if that fails); a link in any other state fails with `LINK_STATE_MISMATCH` |
| `maloo reject-bug <UUID> <TICKET>` | Reject a bug link on a subtest or test set, or set it back to pending with `--reset`, as the web UI's Reject and Reset do: Maloo cannot delete a link. Reads the link back; `LINK_NOT_STORED` if there is no such link, `LINK_REVIEW_FAILED` if the change failed or did not stick |
| `maloo raise-bug <UUID>` | Raise a new Jira bug via Maloo and link it to a failed subtest (or a test set). `--summary` and `--description` are required; the description goes at the end of Maloo's default one. A project whose form lists versions and components also needs `--version` and `--component`. Every missing or bad value is named in one `INVALID_INPUT` error, with the choices, before anything is sent. The result's `ticket` is the bug link that is new after the submit |
| `maloo retest <session-URL> <TICKET>` | Request a retest (requires JIRA justification) |

### Searching and History

| Command | Description |
|---------|-------------|
| `maloo sessions` | List recent sessions (filter by `--branch`, `--host`, `--failed`) |
| `maloo review <change>` | Test sessions for a Gerrit change number (current patchset by default; `--patch N`, `--all-patchsets`, or `--commit <sha>` to change scope) |
| `maloo top-failures <branch>` | Most common failing tests on a branch |
| `maloo test-history <test>` | With `--suite` (the default path), each failure (`FAIL`, `TIMEOUT`, `CRASH`) of the test over the whole `--days` range (default 14), newest first, with `job`, `review` (null for none) and `bugs` (`ticket`, `state`); `--branch` is a test job name (default `lustre-master`), `all` for every job; `--limit` cuts `history` after `occurrences` and `summary.fail` are counted. It counts no pass: `pass`, `skip`, `fail_rate_pct` and the session counts are null. `all_jobs` says how rare the failure is: `failures` on every job, `suite_runs` (runs of the suite in the range, on every job, read from at most 3 pages of test sets; an estimate when `suite_runs_exact` is false) and `fail_rate_pct`. This count is best effort: when Maloo is slow it is null and a `warning` says so. Cost: 2 reads to find the suite and the test, one for each script ID and status, with a job one for each distinct session of a failure, at most 3 for the suite count, and up to 3 for each entry shown. A test unknown in the suite is `NOT_FOUND` (exit 3). `--all`, or no `--suite`, walks the newest `--sessions` sessions instead and gives pass entries, pass counts and the rate, from a window that can be one day |
| `maloo queue` | Test queue status; requires at least one filter: `--review`, `--build`, `--branch`, or `--status` |
| `maloo prioritize <build>` | Prioritize a build's sessions in the test queue, as the queue page's Prioritize does: `--idx N` for one session ("This session"), otherwise the whole build ("Entire build"); `--branch` for a job other than `lustre-reviews`. **Access-controlled:** Maloo offers Prioritize only to accounts given that permission, and many accounts do not have it; where it does, in practice on sessions still Waiting. The page is read first and nothing is sent unless it offers Prioritize there, so without the permission every session gives `PRIORITIZE_NOT_OFFERED`. `QUEUE_ENTRY_NOT_FOUND` (exit 3) when the build or session is not queued. `--dry-run` shows the request without sending it |
| `maloo abandon <build>` | Abandon a build's sessions in the test queue, as the queue page's Abandon does, with the same `--idx`, `--branch` and `--dry-run`. **Access-controlled:** Maloo offers Abandon only to accounts given that permission, and by the session's state. Nothing is sent unless the page offers Abandon there (`ABANDON_NOT_OFFERED`); there is no undo |
| `maloo request-tests <build> <line>...` | Request additional test sessions for an existing build, as the "Test-Parameter request" on Maloo's related sessions page does. Each argument is one `Test-Parameters:` line in commit message syntax (the prefix may be left out). Once Maloo has voted on the patchset the sessions are optional; while its enforced sessions are still running they are enforced too, unless `--optional` (`signofftest=false`) is given, for a run asked for as optional. `forjanitoronly`, `forbuildonly`, `fortestonly`, `ignore`, `optional` and `trivial` are refused (`INVALID_INPUT`, exit 4). Maloo's own refusal, e.g. a build not in Jenkins, is `TEST_REQUEST_FAILED` with its reason. `--branch` for a job other than `lustre-reviews`, `--dry-run` shows the request without sending it; the sessions show up in `maloo queue --build` a few minutes later |

### Logs

| Command | Description |
|---------|-------------|
| `maloo logs <test_set-UUID>` | Download and extract test logs (optionally `--grep PATTERN`). The pattern is a Python regular expression, matched without regard to case, as `grep -Eai` does; `\|` also means or. The output gives `grep_searched`, the number of files searched, and `grep_errors` for a file it could not read. A file row with `"stub": true` is a log that Maloo did not keep. `--test-logs` also fetches the per-test `debug_log`, `dmesg` and `test_log` files, which the archive omits. `--session <session-UUID>` fetches the session logs of a test session instead: `autotest_execution.log`, `autotest_auster.log` and the console and syslog log of each node. `--name GLOB` (repeatable) fetches only the logs that match |

## LLM Context Awareness

- `sessions` defaults to last 7 days and 20 results; use `--days` and `--limit` to adjust
- `subtests` defaults to `--status FAIL`; use `--all` to see every subtest
- `test-history` with `--suite` lists each failure over the whole
  `--days` range (default 14) and counts no pass; use `--all` for pass
  entries and the rate, which cover only the newest `--sessions`
  sessions. `all_jobs.suite_runs` counts runs of the suite, so it is too
  high for a test that some configurations skip
- `top-failures` scans up to 50 sessions by default; adjust with `--sessions N`
- `logs` extracts to `$TMPDIR/maloo_logs/<test_set_id>` by default, one
  directory per test set because every archive holds the same
  `console.*.log` names; use `--output-dir` to change

## License

MIT
