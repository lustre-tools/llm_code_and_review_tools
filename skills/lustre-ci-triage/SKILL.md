---
name: lustre-ci-triage
description: This skill should be used when a Lustre Gerrit change has failing CI and the question is why, or what to do about it - "my patch failed CI", "what failed on this change", "is this failure mine or known", "triage these test failures", "should I retest", "link this to a bug", "why is this patch Verified-1", "check the Janitor results", "get the console log for this build", "is there an LU for this test failure", "has this test been failing elsewhere", "triage this Maloo failure", "run additional tests on this build", "add a testlist run to the current build", "request extra Test-Parameters sessions". Covers the maloo, jenkins and janitor CLIs and the order they are used in.
version: 0.1.0
---

# Lustre CI triage

Three separate CI systems report on a Lustre Gerrit change, and each has
its own CLI:

- **Maloo** (`maloo`) -- the enforced test results at testing.whamcloud.com.
  This is what gates landing.
- **Jenkins** (`jenkins`) -- the builds. A Verified-1 with no test results
  usually means the build failed, not a test.
- **Janitor** (`janitor`) -- a second, independent test infrastructure with
  direct access to console logs, syslog and crash data. No credentials
  needed.

All three print JSON to stdout. Add `--envelope` for `{ok, data, meta}`.
Do not use `--pretty`. Run `<tool> --help` (and `jenkins describe` for
its machine-readable API) for the full surface; this skill covers the
order to use them in and the judgment that goes with it.

## Cheapest evidence first

Settle each failure from what is already known before downloading
anything. Climb to the next rung only when the one below leaves the
failure genuinely open:

1. **Metadata.** The subtest name and its error message (`maloo
   failures`), the links already on it (`maloo bugs`), a JIRA search,
   `maloo test-history` on the branch and on other reviews, `maloo
   top-failures`, the Janitor's annotation on the subtest (`janitor
   results`), and whether the patch touches the failing code or test
   (`git show --stat HEAD`). None of it downloads a log, and it settles
   most failures.
2. **Logs, targeted.** `maloo logs <test_set_id> --grep <pattern>`,
   `janitor crash`, `janitor fetch ... --grep`, `jenkins console
   --grep`. Grep for the subtest or the error; do not read whole console
   logs end to end.
3. **Reproduction in VMs** (the `ltvm` skill). Only for a failure that
   is plausibly the patch's and that the logs cannot decide: run the
   subtest with and without the patch. Guests are also where a fix is
   tested. They are never the first step: a reproduction costs tens of
   minutes, a `test-history` query seconds.

Failures that share a cause are one question: settle the cause, not
each subtest.

## Start at the change, not at the test

Always begin with the Gerrit-level summary, which separates enforced from
optional results and names the sessions:

```bash
gerrit maloo <change-url-or-number>        # batch: pass several URLs
gerrit maloo 64086 --patchset 3            # a specific patchset
```

Then drill into a failing session:

```bash
maloo failures <session_url>     # failing subtests, with test set IDs
maloo session <session_url>      # session overview (URL or bare UUID)
maloo subtests <test_set_id>     # FAIL only by default; --all, --status PASS
maloo logs <test_set_id> --grep test_81a   # extract suite logs
```

`maloo failures` is the workhorse: it yields both the failing subtest names
and the test set UUIDs that every other command takes.

A failed `test_cleanup` is the one subtest whose `status`, `duration` and
`error` say nothing about the failure: cleanup did not finish, so Autotest
ended the run and reported its own 90-minute budget as `TIMEOUT` /
`"Autotest time out"` / `5400`. It is not a hang. The real error is a
single line in the suite log after `start cleanup`. `maloo failures` and
`maloo subtests` flag this in a `note` on the subtest. It is the one
failure the metadata cannot settle, so go straight to the log:
`maloo failures <session> --cleanup-error` downloads it and puts the
FAIL line, and the error before it (`rm: cannot remove ...: Directory
not empty`), in the row as `cleanup_error`. By hand, it is
`maloo logs <test_set_id>`, then
`grep -A5 'start cleanup' <suite>.suite_log.*`.

When Autotest ends a session ("Auster exited unexpectedly" and a suite
FAIL with no failed subtest), read the session logs:
`maloo logs --session <session_id> --name 'autotest_*' --grep 'completed with rc\|Finished at\|exited unexpectedly'`.
Auster can end normally before the monitor reports its exit (LU-20973).
Then `autotest_auster.log` ends with "auster: completed with rc 0". The
"Finished at" line above it gives the time. That time is before the
"Auster exited unexpectedly" line of `autotest_execution.log`.

`maloo logs` extracts what Maloo kept, and Maloo does not always keep every
node's console log. A missing log arrives as a stub of about 66 bytes:
"The requested log file ... was not found". The command still exits 0.
A stub is normal, not a tool failure. But a grep over a stub finds nothing,
and that looks like a clean log. Before you trust a no-hit, look for
`"stub": true` in `files`. Treat the console log of those nodes as
unavailable. `grep_searched` gives the number of files that `--grep`
searched.

## Decide whether the failure is yours

Do this before touching a retest. These four steps are the metadata
rung: they need nothing but the subtest name and its error message, both
of which `maloo failures` gives. Go to the logs only when they leave it
open.

**1. Start from the test, its message and any link already on it.**

```bash
maloo bugs <test_set_id>          # links already made, by hand or by signature
```

A link is a lead, not an answer. Check that the ticket describes this test
failing this way (`jira get`) before you rely on it; see mislinks below.

**2. Search JIRA for the full test name, then for the message.**

```bash
jira search 'project = LU AND text ~ "\"sanity test_39b\"" ORDER BY updated DESC' \
	--fields key,summary,status,updated
jira search 'project = LU AND text ~ "\"<distinctive words of the error>\""' \
	--fields key,summary,status,updated
```

Tickets are titled `<suite> test_<n>: <what failed>`, so search on the
full `<suite> test_<n>` phrase. A bare `test_39b` also matches every other
suite's 39b. Strip node names, FIDs, paths and counts from the message
before you search on it. A ticket for the same test with a different
failure mode is a different bug. A closed ticket still counts: the fix may
not be on this branch, or the bug may have come back.

**3. Search Maloo for the subtest: is it failing elsewhere, and on what?**

```bash
maloo test-history test_39b --suite sanity --days 30        # lustre-master
maloo test-history test_39b --suite sanity --days 14 \
	--branch lustre-reviews --limit 30                      # other patches
maloo test-history test_39b --suite sanity --branch all     # every job
```

With `--suite`, `test-history` lists each failure of the whole range, with
its `job`, its `review` and its `bugs`. `all_jobs` says how rare the failure
is, such as 2 failures in about 6000 runs of the suite. `--branch` takes the
name of a test job, not a Git branch. The command counts no pass. Add `--all`
for the passes of the newest sessions only.

A failure on `lustre-master` (the default) is pre-existing. A failure on
`lustre-reviews` comes from other changes' review testing: the same error
on several unrelated changes is not this patch's. Each entry's `review`
names the Gerrit change and patchset it came from, so you can see which
changes the failure hit (it is null for a branch run). Compare the `error`
field, not just the status, because a test that fails often can fail for
several reasons. Run `maloo bugs <test_set_id>` on the matching failures
to see what others linked them to. That often turns up the ticket step 2
missed. If the test is clean across a busy window and fails only here,
the patch is the likely cause.

**4. Was the test added or changed recently?**

```bash
git log --oneline -s -L '/^test_39b()/,/^}/:lustre/tests/sanity.sh'
git show HEAD --stat -- lustre/tests/        # does this patch touch it?
```

A test added or rewritten in the last few weeks may be failing for its own
reasons. The commit that changed it names an LU ticket, and that ticket is
where to look first. A patch that changes the failing test owns the
failure.

Then check whether the branch itself is failing broadly:

```bash
maloo top-failures lustre-master --days 14
```

A failure in code the patch touches is the patch's, however flaky the test
is elsewhere. Each failure ends up in one of four places: the patch's own,
covered by an existing LU, pre-existing with no ticket (raise one), or
unsettled. For an unsettled failure, say what would settle it: the logs,
or a reproduction with and without the patch.

When a known bug covers the failure, link it instead of a retest. A
linked failure stops blocking the landing.

**Link the failed subtest, not the test set.**
A ticket describes why a test failed. Thus the link goes on the subtest
that failed. `maloo failures` gives the subtest `id` beside its name.
Link the test set only when the cause is outside the test, and the
subtest is a victim:

- A previous subtest left bad state, and this subtest failed on it.
  Signs: an earlier subtest in the same set failed first, or the error
  names a file, mount or device that this subtest did not create.
- An infrastructure fault hit the run: a node crash, a lost node, a
  provisioning failure. Signs: several unrelated subtests fail at the
  same time, or the console logs show the fault before the subtest
  starts.

Settle which case it is before you link. When you link a victim, link
the ticket for the real cause, not a ticket for the subtest's message.

```bash
maloo link-bug <subtest_id> LU-12345      # the usual case
maloo link-bug <test_set_id> LU-12345     # the cause is outside the test
```

`link-bug`, `raise-bug` and `reject-bug` work out from the id whether it
is a subtest or a test set. Do not give `--type`. A `--type` that does
not match the id fails with `INVALID_INPUT`.

`link-bug` reads the link back and reports the state Maloo stored. When
the target already carries a pending link to that ticket -- one Maloo
auto-linked by signature -- Maloo's API leaves it pending, so `link-bug`
accepts it the way the web UI's Accept does and reports
`"previous_state": "pending"`. That accept is your judgment that the
failure is the ticket's, so check the logs fit before running it, and
give it the id the pending link is on: `maloo bugs` names that
subtest. `LINK_ACCEPT_FAILED` means the link is still pending. A rejected link is someone's decision and is left alone
(`LINK_STATE_MISMATCH`); say so rather than reporting the failure
covered. A `warning` with a null `state` means the read-back failed;
check with `maloo bugs`.

A link you made by mistake is taken back with `maloo reject-bug <id>
LU-12345` (`--reset` makes it pending instead). Maloo cannot delete a link; a rejected one no longer covers the failure. Use it
only on a link you made wrongly in this run. Another's link, or Maloo's
own auto-link, is not yours to reject: say what you think is wrong with
it instead.

`maloo bugs` on a test set includes the links on its subtests, where most
of them are, and says which subtest each is on; `maloo subtests
<test_set_id>` gives the subtest ids. It takes a test set or subtest id,
not a session id.

Whether a link counts is its `state` (accepted, pending, rejected). The
`status` and `summary` beside it are both Maloo's own copy of the ticket,
taken when the link was made and never refreshed: an Open LU ticket can
read Abandoned there, and a renamed one still shows its old title. Ask
`jira get` for either before acting on it.

Maloo also auto-links by signature, and those mislink. A pending link to
a ticket with nothing to do with the test is ordinary -- read the ticket,
disregard it if it does not fit, and move on. Neither the mislink nor the
stale copy is worth reporting as a tool defect: the API returns only the
ticket, its cached summary and status, and the link state, so there is no
field saying where a link came from and nothing for the CLI to fix.

Raise a new ticket only when two conditions are true:

- The evidence shows that the failure is not the patch's. The evidence
  is the same failure on the branch or on other changes in `maloo
  test-history`, or a reproduction without the patch.
- `maloo bugs` and `jira search` on the test name and the message find
  no ticket that covers it.

`maloo raise-bug` files the ticket and links it in one step. Give it the
same id that you would give `link-bug`: the failed subtest in the usual
case.

```bash
maloo raise-bug <subtest_id> \
	--summary 'sanity test_81a: wrong size 4096 != 8192' \
	--description '<triage details>'
```

You must give `--summary` and `--description`:

- **`--summary`** goes into the ticket as you give it. For a real test
  failure, it is `<suite> test_<n>: <FAIL message>`. The FAIL message is the text after
  `@@@@@@ FAIL:` in the suite log. `maloo failures` gives the same text
  as the subtest's `error`. For a victim, the summary names the real
  cause, not the victim's message.
- **`--description`** holds your triage details only. Maloo writes the
  rest: the test set link, the subtest's error and the session details.
  The tool puts your text at the end of that default description. Give
  the evidence that the failure is not the patch's, such as
  `test-history` results or a run without the patch. Add the log lines
  that show the cause, and any related tickets.

Use the Jira project that matches the branch under test. For some
projects, the Maloo form also needs `--component`.  Always give
`--version`, the Lustre version the failure was hit on: on master the
last release before the build (a 2.17.90 build is `Lustre 2.17.0`), or
the release of a maintenance build.  When the project's form lists no
versions, set it on the new ticket afterwards with `jira
set-affects-version <ticket> "<version>"` (jira-bug-research skill).

`raise-bug` checks every value before it sends anything. A refusal names
each missing or wrong value in one `INVALID_INPUT` error, with the
choices for `--version` and `--component`. Fix all of them, then run it
again. The result gives the new ticket as `ticket` and `url`.

Link the ticket to any other failed subtest with the same cause with
`link-bug`. Raise one ticket for each cause, not one for each subtest.

Infrastructure failures --
node-provisioning, `LJBChefError` -- are tracked in DCO tickets, which Maloo
usually auto-links to the failed subtest itself (`maloo bugs` shows
them). For those, skip the link and retest with the DCO ticket:
`maloo retest <session_url> DCO-11677` is accepted. Such a failure is
covered, so do not raise an LU ticket for it. DCO tickets cannot be read
with the `jira` CLI here; go by the summary `maloo bugs` gives.

## Retest only what deserves it

```bash
maloo retest <session_url> LU-19487              # single session
maloo retest <session_url> LU-19487 --option all
maloo queue --review <change>                    # watch progress
```

Rules that matter:

- Retest **enforced** failures only. An optional-suite failure does not
  block landing and burns CI capacity to re-run.
- A retest needs a JIRA ticket as justification -- that is the argument,
  not a formality.
- Retests take 10-30+ minutes. Do not resubmit until 60+ minutes have
  passed; a second request does not make the first go faster.
- Retest pre-existing failures. A failure caused by the patch will fail
  again.
- `maloo retest` answering "This build does not exist" means the
  patchset's build is gone (Jenkins keeps them only so long), and no
  retest of it can ever run. Give it a new build: if the change is behind
  its branch, rebase onto the tip and upload the new patchset; if it is
  already current, or a rebase would drop unmerged parents in a series
  (an open empty merge, such as a master-next tier merge, counts),
  post exactly `BUILD` as a change comment
  (`gerrit message <change> BUILD`).

## Add test sessions to an existing build

To run more tests on a build without a new patchset -- a suite the
default sessions skip, a configuration a reviewer asked for -- request
them the way a `Test-Parameters:` line in the commit message would:

```bash
jenkins review <change>                          # the build number
maloo request-tests <build> "testgroup=review-dne-selinux-ssk-part-2"
maloo request-tests <build> "testlist=sanity env=ONLY=56"
maloo queue --build <build>                      # a few minutes later
```

- `testgroup=G testlist=S` does not limit group G to script S: it runs
  all of G and then S again, and a script that cannot run twice in one
  session (e.g. sanity-sec) then times out.  Request either the bare
  `testgroup=G` or a `testlist=S`, not both.
- Once Maloo has voted (+1 or -1) on the patchset, requested sessions
  are optional. While its enforced sessions are still running, they are
  enforced too. Only then does `--optional` (`signofftest=false`)
  matter; add it only when someone asked for an optional run.
- `optional`, `trivial`, `forjanitoronly`, `forbuildonly`, `fortestonly`
  and `ignore` cannot be requested this way.
- Each request is real CI time on shared clusters: ask for what the
  question needs (`testlist`, `env=ONLY=`), not whole test groups.

## Abandon sessions nobody needs

A build superseded by a newer patchset, or one known to be broken,
still holds its queued and running sessions.  Abandoning them frees the
test clusters; there is no undo.

```bash
maloo queue --review <change>                    # find the build and idx
maloo abandon <build> --dry-run                  # what the page offers
maloo abandon <build> --idx 41                   # one session
maloo abandon <build>                            # the entire build
```

Abandon only sessions of builds you own or were asked to, and confirm
with the patch owner first: another change's sessions are not yours to
stop.  `--branch` names a job other than `lustre-reviews`.

`maloo abandon` and `maloo prioritize` are access-controlled: Maloo
offers each only to accounts given that permission, and many accounts
have neither (prioritize especially).  Without it the command sends
nothing and fails with `ABANDON_NOT_OFFERED` or
`PRIORITIZE_NOT_OFFERED` on every session; that is the account, not
the build, so do not retry -- ask someone who has the permission.

## Build failures go to Jenkins

A Verified-1 with no Maloo session is a build:

```bash
jenkins review 64086                       # builds for a change
jenkins build lustre-reviews lastFailedBuild
jenkins console lustre-reviews 121880 --grep error --tail 200
jenkins run-console <job> <build> <run>    # one matrix sub-build
```

A build failed on infrastructure when the builder died, lost its agent,
or ran out of disk, with no compile, packaging or test error the patch
could have caused. A lost agent ends the console with `FATAL: command
execution failed`, `java.io.EOFException` and `Backing channel '<node>'
is disconnected`; that alone settles it, so say so in a sentence and
retrigger, without comparing matrix runs or the files the patch touches. A compile error in files the patch does not touch,
on a base weeks behind the branch, is usually kernel compatibility the
branch has since fixed: the repair is a rebase, not a source change.

For a build that failed on infrastructure rather than code,
`jenkins retrigger <job> <build>` re-runs it with the same Gerrit event.
When Jenkins has posted a Verified-1 from a flaky build, the accepted fix
is to post exactly `BUILD` as a change comment, which re-triggers it --
the same `gerrit message <change> BUILD` as for a build that is gone
(above).

## Janitor for crashes and raw logs

Janitor runs its own tests and keeps console logs, syslog and kernel crash
logs that Maloo does not expose. Its results are not enforced: a patch can
land with Janitor failures standing, there is no retest, and no Maloo
session to link a ticket to.

Start with the annotation `janitor results` puts beside each failed
subtest -- `test_1c(810 fails in 30d)` fleet-wide, `Seen in reviews:`
with other changes' numbers, or `NEW unique failure`. A subtest failing
across the fleet or on other reviews is not this patch's unless the patch
touches that code; a new unique failure is the one to look at. Reach for
its logs when a test crashed, hung, or the failure message is too thin to
act on:

```bash
janitor results 64440                          # change number, build number or URL
janitor detail 61009 "sanity2@ldiskfs+DNE"     # per-subtest from results.yml
janitor crash 61009 "sanity3@zfs" -C 5         # LBUG/LASSERT/panic/oops with context
janitor logs 61009 "sanity2@ldiskfs+DNE"       # what files exist
janitor fetch 61009 "sanity3@zfs" console.txt --grep LBUG
janitor fetch 61009 "sanity3@zfs" results.yml --raw > results.yml  # the file as is, no JSON
janitor fetch 61009 "sanity3@zfs" "*console*" --grep LBUG  # a glob: every matching file
```

Build and change numbers overlap; a bare number that could be either is
refused, so pass `--build` or `--change` when it complains.

## What the failure shape tells you

- **LBUG, LASSERT, kernel panic, oops** -- a crash. Get the signature from
  `janitor crash`, then search for it in JIRA (`jira search`) before
  assuming it is new. If a vmcore is involved, switch to the crash triage
  skill.
- **Test timeout or hang** -- look for D-state tasks and stuck RPCs in the
  console log; `janitor fetch ... syslog` usually has more than the suite
  log.
- **One subtest, clean elsewhere** -- check `maloo test-history` first;
  most are known flakes with an LU already.
- **Every suite failing** -- suspect the build or the branch, not the
  patch. Check `jenkins review` and `maloo top-failures`.

## Reporting back

State which failures are enforced, which are pre-existing (with the LU
number), and which are the patch's own. Never describe a patch as "CI
clean" on the strength of optional suites, and never claim a retest was
requested without the command's result confirming it.

`maloo` needs credentials; the tools installer writes them
(`./install.sh --status` shows what is configured, `./install.sh
--configure --only maloo` sets one up). Janitor needs none, and neither
does reading from `jenkins` -- only `jenkins abort` and `jenkins
retrigger` do, and they say so and exit 2 when unconfigured.

Both take `--user <alias-or-username>` when a host holds more than one
account, in any argument position. On `jenkins` that flag names a stored
credential set, not a bare username: `--token` is still the way to pass
a token by hand. Leave `--user` off unless the task names an account --
`./install.sh --status` lists what a host has. A host with no Jenkins
set at all refuses `jenkins --user` even for a read, so leave it off
reads.

`MALOO_TOOL_ENV_FILE` and `JENKINS_TOOL_ENV_FILE`, when set, make each
tool read that one file instead -- a harness uses them to hand an
agent the bot's credentials. `./install.sh --status` does not see such
a file; a refused `--user` lists the sets it does hold.
