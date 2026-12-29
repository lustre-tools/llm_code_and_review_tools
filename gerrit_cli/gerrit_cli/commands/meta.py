"""Meta/documentation commands: search, explain, examples, describe."""

import sys

from ..errors import ErrorCode, ExitCode
from ._helpers import _cli, error_code_for, output_error, output_success


# Command explanations with detailed usage and examples
COMMAND_EXPLANATIONS = {
    "check": {
        "summary": "Check Gerrit configuration and authentication",
        "description": """
Check authentication with a read-only GET /accounts/self request and a
10-second network timeout. The result reports the active configuration file
and a sanitized status; it never returns credentials or publishes comments.
Successful authentication does not establish project publishing permissions.

Use --offline to locate the configuration file without contacting Gerrit.
Exit codes: 0 success, 2 missing or rejected authentication, 4 invalid server
URL, 5 connection failure, and 1 other failures.
""",
        "examples": [
            {"command": "gc check", "description": "Verify Gerrit authentication"},
            {"command": "gc check --offline", "description": "Locate the CLI configuration without network access"},
        ],
        "related": ["info", "review"],
    },
    "comments": {
        "summary": "Get unresolved comments from a Gerrit change",
        "description": """
The 'comments' command extracts comment threads from a Gerrit change URL.
By default, it only shows unresolved comments. Use --all to include resolved ones.

Each comment thread carries its index (0, 1, 2, ...) as "index", which you
can use with other commands like 'reply' or 'stage'. Those commands index the
default listing. With --all, the threads the default listing shows come first,
with the same indices, and the resolved ones follow; 'reply', 'done', 'ack'
and 'stage' refuse an index of one of those. Answer a resolved thread with
'gc reply' or 'gc batch' and its root_comment.id.

Indices shift: once a reply resolves thread 0, the next listing's thread 0
is what was thread 1. For more than one reply, address threads by
root_comment.id ('gc reply <id> ...'), which does not shift.

review_messages holds the change-level messages. A review message that
says nothing beyond its vote and "(N comments)" is left out by default;
--include-system keeps every message, so each vote shows with its
reviewer and patchset, along with uploads, rebases and CI results.
--messages lists only the change messages, oldest first, with date,
patchset, author and text: has anyone asked for a BUILD yet?
""",
        "examples": [
            {
                "command": "gc comments https://review.example.com/c/project/+/12345",
                "description": "Get all unresolved comments (JSON output)",
            },
            {
                "command": "gc comments --pretty https://review.example.com/c/project/+/12345",
                "description": "Get comments with human-readable JSON",
            },
            {
                "command": "gc comments --all https://review.example.com/c/project/+/12345",
                "description": "Include resolved comments",
            },
            {
                "command": "gc comments --no-context https://review.example.com/c/project/+/12345",
                "description": "Skip code context around comments",
            },
            {
                "command": "gc comments --messages 12345",
                "description": "The change messages, oldest first (CI too with --include-ci)",
            },
            {
                "command": "gc comments --all --include-system 12345",
                "description": "Every review message, votes and CI included",
            },
        ],
        "related": ["reply", "stage", "series-comments"],
    },
    "reply": {
        "summary": "Reply to a comment thread",
        "description": """
The 'reply' command posts a reply to a specific comment thread. You identify
the thread by its index from the 'comments' output, or by the id of a comment
in it (root_comment.id in 'comments'). An index of a resolved thread, which
only 'comments --all' lists, is refused; a comment id reaches any thread.

An index is looked up afresh in the unresolved listing each time, so after a
reply that resolves a thread, the indices after it shift down by one: a second
'gc reply 1' then answers what 'gc comments' had shown as 2. When you reply
to more than one thread, use the comment ids, or 'gc batch'.

URL is optional - if you recently ran 'gc comments URL', the URL is remembered
and reused automatically. Use --url to override.

Common patterns:
- Use --done to mark a comment as addressed (adds "Done" and resolves)
- Use --ack to acknowledge without action (adds "Acknowledged" and resolves)
- Use --resolve with a custom message to resolve the thread
""",
        "examples": [
            {
                "command": "gc reply 0 \"Fixed in the latest patchset\"",
                "description": "Reply to thread 0 (uses last URL from 'gc comments')",
            },
            {
                "command": "gc reply 0 --done",
                "description": "Mark thread 0 as done (resolved)",
            },
            {
                "command": "gc reply 2 --ack",
                "description": "Acknowledge thread 2",
            },
            {
                "command": "gc reply 1 \"Will fix\" --resolve",
                "description": "Reply and resolve with custom message",
            },
            {
                "command": "gc reply 0 --done --url URL",
                "description": "Explicit URL (overrides remembered URL)",
            },
            {
                "command": "gc reply fe4b1c39_3f8c9a2e \"Fixed\" --resolve",
                "description": "Reply by the thread's root_comment.id; stable across replies",
            },
        ],
        "related": ["comments", "stage", "batch"],
    },
    "stage": {
        "summary": "Stage a comment reply for later posting",
        "description": """
The 'stage' command queues a reply without immediately posting it. This is
useful when addressing multiple comments - you can stage all replies and
then post them together with 'push'.

If you're in an active session (from review-series), the URL is optional.
""",
        "examples": [
            {
                "command": "gc stage 0 \"Fixed\"",
                "description": "Stage a reply to thread 0 (uses session URL)",
            },
            {
                "command": "gc stage --done 1",
                "description": "Stage thread 1 as done",
            },
            {
                "command": "gc stage --url URL 2 \"Will address later\"",
                "description": "Stage with explicit URL",
            },
        ],
        "related": ["push", "staged", "reply"],
    },
    "push": {
        "summary": "Post all staged comment replies",
        "description": """
The 'push' command posts all staged replies to Gerrit. Use --dry-run to
preview what would be posted without actually sending.

Each reply goes in its thread, on the patchset its parent comment was
made on, and all of them are posted together as one message. Replies
on several patchsets go the way the web UI does it: drafts first, then
one publish. Publishing takes every draft of yours on the change, so
push then refuses while you have other drafts there; publish or delete
them first. If anything fails, nothing is posted and the replies stay
staged. With GERRIT_CLI_MODE=drafts the replies are left as drafts.

It does not push commits. To upload a patchset, use 'upload'.
""",
        "examples": [
            {
                "command": "gc push 12345",
                "description": "Push staged replies for change 12345",
            },
            {
                "command": "gc push --dry-run 12345",
                "description": "Preview what would be pushed",
            },
            {
                "command": "gc push",
                "description": "Push all staged replies for all changes",
            },
        ],
        "related": ["stage", "staged"],
    },
    "upload": {
        "summary": "Upload HEAD (or a series ending at HEAD) to Gerrit",
        "description": """
The 'upload' command pushes HEAD to refs/for/<branch> over HTTPS, as the
account of the credential set --user selects. The password reaches git
through a temporary GIT_ASKPASS script reading it from the environment:
never in the URL, never on a command line. Configured credential helpers
are switched off for the push.

By default it uploads exactly one commit. With CHANGE (number, URL or
Change-Id), it refuses unless HEAD's Change-Id trailer is that change's
-- the guard against uploading a diff as a patchset of some other
change. Without CHANGE, HEAD's Change-Id names the change. A Change-Id
Gerrit does not know is uploaded as a new change, only when --project
and --branch are both given. If more than one commit between the branch
and HEAD is new to Gerrit, it refuses and lists them.

--series uploads all of those commits, each to the change its own
Change-Id names (updating it, or creating it). Every commit needs a
Change-Id, and CHANGE, if given, must be one of them rather than HEAD.

Changes go up public. --private uploads them private, naming Jenkins
(devops@whamcloud.com) and Maloo (maloo@whamcloud.com) as reviewers in
the push so they can build and test the first patchset;
--no-ci-reviewers leaves them out, and CI then neither builds nor tests
the change. Updating a
change that is already private is refused (PRIVATE_CHANGE) unless
--private keeps it private or --public makes it public.

--wip uploads the changes as work in progress (WIP). Gerrit shows them
as WIP and sends no review mail. --ready marks a WIP change ready for review.
Without either option, a change keeps the state it has. The result
field wip is the state that the upload expects for the HEAD change.

Two commits between the branch and HEAD with one Change-Id are refused
(DUPLICATE_CHANGE_ID): Gerrit would reject the push as "same Change-Id
in multiple changes". It usually means a commit was made on top of an
earlier patchset instead of amending it; the message gives the command
that squashes them.

A commit whose committer email is not registered to the account is
rewritten so the committer is the account's name and preferred email --
and so is every commit above it, since its parent changes. Author, tree
and message are untouched, and the result lists every rewrite.
--no-amend refuses instead.

--dry-run does every check and lookup, and prints the exact git push,
password redacted, plus what each commit would update or create, without
pushing or rewriting anything.
""",
        "examples": [
            {
                "command": "gc --user patrickbot upload 12345 --dry-run",
                "description": "Check everything and show the push, as the bot",
            },
            {
                "command": "gc --user patrickbot upload 12345",
                "description": "Upload HEAD as the next patchset of 12345",
            },
            {
                "command": "gc --user patrickbot upload 12345 --series --dry-run",
                "description": "Show what each commit of the series would update or create",
            },
            {
                "command": "gc upload --project fs/lustre-release --branch b2_15",
                "description": "Upload HEAD as a new change on b2_15",
            },
        ],
        "related": ["info", "set-topic", "push"],
    },
    "staged": {
        "summary": "Manage staged comment replies",
        "description": """
The 'staged' command group helps you view and manage queued replies.

Subcommands:
- list: Show all staged operations
- show <change>: Show staged ops for a specific change
- remove <change> <index>: Remove a specific staged reply
- clear [change]: Clear staged replies (all or for one change)
- refresh <change>: Update patchset number after amending
""",
        "examples": [
            {
                "command": "gc staged list",
                "description": "List all staged operations",
            },
            {
                "command": "gc staged show 12345",
                "description": "Show staged ops for change 12345",
            },
            {
                "command": "gc staged remove 12345 0",
                "description": "Remove first staged op for change 12345",
            },
            {
                "command": "gc staged clear",
                "description": "Clear all staged operations",
            },
            {
                "command": "gc staged refresh 12345",
                "description": "Update patchset after amending",
            },
        ],
        "related": ["stage", "push"],
    },
    "review-series": {
        "summary": "Start reviewing a patch series",
        "description": """
The 'review-series' command is the main entry point for AI-assisted patch
series review. It finds all related patches, shows comment counts, and
optionally checks out the first patch with comments.

This command:
1. Finds all patches in the series (following relations)
2. Counts unresolved comments on each patch
3. Checks out the first patch with comments (unless --no-checkout)
4. Starts a session for tracking your progress
5. Returns the workflow as review_prompt (unless --no-prompt)
""",
        "examples": [
            {
                "command": "gc review-series https://review.example.com/c/project/+/12345",
                "description": "Start reviewing - checkout first patch with comments",
            },
            {
                "command": "gc review-series --no-checkout URL",
                "description": "Just show series info without checkout",
            },
            {
                "command": "gc review-series --urls-only URL",
                "description": "List patch URLs only (plain text)",
            },
            {
                "command": "gc review-series --numbers-only URL",
                "description": "List change numbers only",
            },
        ],
        "related": ["work-on-patch", "finish-patch", "status"],
    },
    "work-on-patch": {
        "summary": "Start working on a specific patch",
        "description": """
Checkout a specific patch and show its comments. Accepts a change number
or a full Gerrit URL. When given a change number, the URL is derived from
the GERRIT_URL environment variable. Fetches from Gerrit automatically if
the patch is not already in the local git history.
""",
        "examples": [
            {
                "command": "gc work-on-patch 12345",
                "description": "Checkout change 12345 (derives URL from GERRIT_URL)",
            },
            {
                "command": "gc work-on-patch https://review.whamcloud.com/12345",
                "description": "Checkout change 12345 using full URL",
            },
        ],
        "related": ["review-series", "next-patch", "finish-patch"],
    },
    "finish-patch": {
        "summary": "Finish current patch and rebase the series",
        "description": """
After making changes and staging replies, use 'finish-patch' to:
1. Rebase all dependent patches on your changes
2. Push the series to Gerrit if the commit changed: under --user through
   'upload', as that account; otherwise with git push to the Gerrit remote,
   as whoever its URL logs in as
3. Auto-advance to the next patch with comments (unless --stay)

Always commit your changes before running this command.
""",
        "examples": [
            {
                "command": "gc finish-patch",
                "description": "Finish patch, rebase series, advance to next",
            },
            {
                "command": "gc finish-patch --stay",
                "description": "Finish and rebase, but stay on current patch",
            },
        ],
        "related": ["work-on-patch", "next-patch", "abort"],
    },
    "next-patch": {
        "summary": "Move to the next patch in the series",
        "description": """
Skip to the next patch without rebasing. Use this when you don't have
changes on the current patch or want to review without modifying.
""",
        "examples": [
            {
                "command": "gc next-patch",
                "description": "Move to the next patch",
            },
            {
                "command": "gc next-patch --with-comments",
                "description": "Skip to next patch that has comments",
            },
        ],
        "related": ["work-on-patch", "finish-patch", "status"],
    },
    "status": {
        "summary": "Show current session status",
        "description": """
Display information about the active session: which patch you're on,
remaining patches, staged replies, etc.
""",
        "examples": [
            {
                "command": "gc status",
                "description": "Show current session status",
            },
        ],
        "related": ["review-series", "work-on-patch"],
    },
    "abort": {
        "summary": "End the current session",
        "description": """
End the session and optionally discard changes. By default, this restores
the original git state. Use --keep-changes to preserve your work.
""",
        "examples": [
            {
                "command": "gc abort",
                "description": "End session and discard changes",
            },
            {
                "command": "gc abort --keep-changes",
                "description": "End session but keep git state",
            },
        ],
        "related": ["status", "review-series"],
    },
    "review": {
        "summary": "Get code changes for review",
        "description": """
Get the diff and file changes from a Gerrit change for code review.
Can also post review comments from a JSON file with --post-comments.

The JSON file may contain "message", "vote", "tag", and "comments".
Comments are either a flat list ([{path, line, message, unresolved}])
or the Gerrit REST format ({path: [{line, message, unresolved}]}).
Explicit CLI --message/--vote/--tag flags override the file values.
The message is posted as a resolved patchset-level comment, as the web
UI's reply box does, so it can be replied to; --no-thread posts it as a
bare change message instead.
Use --prefix to prepend text (e.g. a bot name) to the message and
every comment, and --dry-run to preview the payload without posting.
""",
        "examples": [
            {
                "command": "gc review URL",
                "description": "Get changes for review (JSON)",
            },
            {
                "command": "gc review --pretty URL",
                "description": "Get changes with readable JSON",
            },
            {
                "command": "gc review --full-content URL",
                "description": "Include full file contents",
            },
            {
                "command": "gc review --post-comments review.json URL",
                "description": "Post review comments from file",
            },
            {
                "command": "gc review --post-comments review.json --prefix '[Marc Bot]' --dry-run URL",
                "description": "Preview prefixed comments without posting",
            },
        ],
        "related": ["comments", "review-series", "diff"],
    },
    "diff": {
        "summary": "Show what changed between two patchsets",
        "description": """
Compare two patchsets of one change, for re-review after an update.
With no patchsets it compares the newest patchset with the one before
it; with one, that patchset with the newest. A change with only one
patchset is shown against its parent commit, the same diff 'gc review'
gives. Diffs carry 3 lines of context around each change (--unified N).

To read a change itself, use 'gc review'.
""",
        "examples": [
            {
                "command": "gc diff URL",
                "description": "Newest patchset against the one before it",
            },
            {
                "command": "gc diff URL 3",
                "description": "Patchset 3 against the newest",
            },
            {
                "command": "gc diff URL 3 5",
                "description": "Patchset 3 against patchset 5",
            },
        ],
        "related": ["review", "info"],
    },
    "series-comments": {
        "summary": "Get comments from all patches in a series",
        "description": """
Extract comments from every patch in a series in one call. Useful for
getting an overview of all feedback across the entire series.
""",
        "examples": [
            {
                "command": "gc series-comments URL",
                "description": "Get all unresolved comments in series",
            },
            {
                "command": "gc series-comments --all URL",
                "description": "Include resolved comments",
            },
            {
                "command": "gc series-comments --pretty URL",
                "description": "Human-readable output",
            },
        ],
        "related": ["comments", "review-series", "series-status"],
    },
    "series-status": {
        "summary": "Show status dashboard for a patch series",
        "description": """
Display a summary of all patches in a series: their status, comment counts,
review votes, and other metadata.
""",
        "examples": [
            {
                "command": "gc series-status URL",
                "description": "Show series status dashboard",
            },
        ],
        "related": ["review-series", "series-comments"],
    },
    "add-reviewer": {
        "summary": "Add a reviewer to a change",
        "description": """
Add a reviewer or CC to a Gerrit change. Supports fuzzy name matching -
just provide a partial name and it will find matches.

If multiple users match, you'll be shown the options and asked to be
more specific (use email or username for exact match).
""",
        "examples": [
            {
                "command": "gc add-reviewer URL \"John Smith\"",
                "description": "Add John Smith as reviewer (fuzzy match)",
            },
            {
                "command": "gc add-reviewer URL john@example.com",
                "description": "Add by email (exact match)",
            },
            {
                "command": "gc add-reviewer --cc URL jsmith",
                "description": "Add as CC instead of reviewer",
            },
        ],
        "related": ["remove-reviewer", "reviewers", "find-user"],
    },
    "remove-reviewer": {
        "summary": "Remove a reviewer from a change",
        "description": """
Remove a reviewer from a Gerrit change. Matches against current reviewers
by name, email, or username.
""",
        "examples": [
            {
                "command": "gc remove-reviewer URL \"John Smith\"",
                "description": "Remove John Smith from reviewers",
            },
            {
                "command": "gc remove-reviewer URL jsmith",
                "description": "Remove by username",
            },
        ],
        "related": ["add-reviewer", "reviewers"],
    },
    "reviewers": {
        "summary": "List reviewers and CCs on a change, with their activity",
        "description": """
Show everyone on a Gerrit change, reviewers and CCs alike, one entry each.

role is REVIEWER or CC, from Gerrit's own reviewer state; service_user
marks the accounts Gerrit tags as bots. is_bot marks every known bot,
those Gerrit leaves untagged (aireview, the RISC-V builder) included;
human_participant_count counts the entries that are not bots, and
people_besides_owner those that are neither bots nor the owner: the
count a cap on people on the change is checked against. owner marks
the change owner and commit_author the author of the current patchset's
commit (matched by email), who may be someone else, e.g. when a bot
uploads a person's commit. Both are also given at the top level: owner
and commit_author ({name, email}).
added_at and added_by say when and by whom each entered the role they
hold now. days_since_added counts days since added_at, and days_quiet days
since the later of added_at and last_activity, both as of as_of (UTC, the
time of the call): check a quiet rule (14 days, say) against these, not the
prompt's date. approvals is Gerrit's per-label score on the current patchset.

votes holds the non-zero votes standing on the current patchset.
copied_votes names the ones among them last cast on an earlier patchset
and carried forward by Gerrit; voted_on_current_patchset is true when at
least one was cast on the current one. last_vote is the latest message
in which the person set or removed a vote (a removal is a 0), with its
date and patchset.

last_activity is the person's latest change message or inline comment:
kind (message or comment), date, patchset, the text cut to 160
characters, file and line for a comment, and for a message its Gerrit tag
(autogenerated:gerrit:... for uploads, removals and the like, which are
not review). message_count and
comment_count count both. in_attention_set says whether Gerrit expects
an action from them.

removed lists people taken off the change, with removed_at, removed_by
and their last_activity. If the inline comments could not be read,
inline_comments_unavailable is true and last_activity comes from
messages alone. If the change detail cannot be read at all, only the
original fields (account_id, name, email, username, approvals) appear.
""",
        "examples": [
            {
                "command": "gc reviewers URL",
                "description": "List all reviewers and their votes",
            },
            {
                "command": "gc reviewers --pretty URL",
                "description": "Human-readable output",
            },
        ],
        "related": ["add-reviewer", "remove-reviewer"],
    },
    "reviewer-candidates": {
        "summary": "Rank reviewer candidates from the files' git history",
        "description": """
Who reviewed and who wrote the files a change touches, from a local
lustre-release checkout: per file, each person's Reviewed-by trailers and
authored commits (merges left out) over the window, default 12 months by
commit date. The change's files come from Gerrit (anonymous reads work);
--path gives files or directories instead, with or without a change.
History is read from --ref (default HEAD) in --repo (default the current
directory): use upstream/master when HEAD is an old or unrelated branch.

One person under two emails or two spellings of a name is merged, by
email and then by name (case, accents and punctuation ignored); aliases
lists what was merged. score is 2 x reviewed + authored (a commit counts
once however many of the files it touches); ties go to more files, then
the more recent. reviewed and authored count commits; last_reviewed and
last_authored are commit dates; files gives per-file counts, or bare
paths with --brief.
review_share is reviewed over commits_examined: near 1 means the person
is on almost every commit, as the gatekeeper who lands them is (Oleg
Drokin on lustre-release), so that count says little about these files.

The change's owner and its commit author are left out, and so are bots
(the same list as gerrit reviewers' is_bot) and anyone named with
--exclude; excluded lists them with a reason. People already on the
change stay in the ranking with on_change REVIEWER or CC (null if not
on it). Anonymous reads hide emails, so that match is by name.

paths_without_history names files with no commit in the window (new
files, or a repo that is not lustre-release; the change's own commit, by
its Change-Id, does not count): widen --months, or rank the directory
with --path. When no one is eligible, or no one eligible has a Gerrit
account, hint says to retry with --path on the code the change exercises
or on the files' directories, which it names. When the window finds fewer than 3 people not on
the change, it is widened to --widen-to months (36) by itself, and
widened_from names the window it started from. Picking who to add is still yours: check
whether a candidate is active.

maintainers lists who the tree's MAINTAINERS file (at --ref) names for the
files, R: and M: lines of every section whose F: (or N:) patterns match,
as get_maintainer.pl matches them (X: excludes): [{name, email, role,
sections, files, rank, on_change}], plus excluded or hold (from
held_omitted) when they apply; rank is their row among the listed
candidates, null if not listed. maintainers_file names what was read
(null, and maintainers [], when there is none or it cannot be read).
The file is stale, so this is information only: it changes no score,
order, eligible or hold, and adds no one. A listed candidate it names
carries maintainer: [sections] (true in --compact, "maintainer" at the
end of the status in --table, where maintainers is one text row each).

A port of a master change to another branch, such as b2_15, names its
master change in a Lustre-change: trailer. When the change's commit
message has one, the tool reads that master change and finds the
other ports of it on Gerrit, by the trailer and by the master Change-Id
(abandoned ones left out). master_change lists the master change's
author and the people with a Code-Review vote other than 0 on it, but
not its submitter (the gatekeeper who lands it) or a --gatekeeper.
ports lists each other port with its reviewers and their votes (on a
port that is no longer open, only those who voted; never its
submitter). A --gatekeeper gets no master or ports mark. In the
ranking, a reviewer of another port comes first (ports: [numbers]), then
the master change's author or reviewer (master: author or reviewer),
then a fixes author; they are listed also with no history on the files.
port_waiting counts the open ports with no vote of theirs: --load and
--asked take it off their waiting and pending, so the ask on this port
and the ask on the other one count once. Exclusions, --email-domain and
holds still apply to them. With no trailer, or with --path and no
change, Gerrit is not searched and neither field is given.

--load and --asked weigh the listed candidates by the review they already
carry, so the same few experts are not asked every time, and order them by
balanced instead of score (order says which). --load reads Gerrit for each
(account_id; null when no account matches their emails or exact name):
load.waiting is open changes updated in the last 30 days that they review,
do not own and have not voted on; load.reviewed is changes updated in that
window carrying their Code-Review vote. --asked FILE gives the caller's
own earlier asks, {"by", "generated_at", "people": [{account_id, name,
email, asked, answered, pending, asked_14d, last_asked,
median_answer_days}]}, matched by account, email, then name; asked is that
record, or null for someone never asked.

balanced = sqrt(score) x factors: queue (reviewed+1)/(reviewed+1+waiting),
asks 1/(1 + (pending + asked_14d/2)/capacity), answers min(1,
2(answered+1)/(asked+2)). capacity is three days of their votes
(reviewed/10 over 30 days), at least 3: someone who reviews a lot can
carry more asks. hold lists reasons not to ask them now: pending at least
6, or a week of their votes if more; a review_share of 0.8 or more (the
gatekeeper); or, for someone who seldom reviews (no Code-Review vote in the
window, or asked 4 or more times, answered none and under 20 votes), an ask
in the last 14 days. Past those 14 days they still get asked now and then:
their queue and answers factors are set to 0.5 (not left at 1.0 when
nothing waits on them: no votes is no sign they are free). Held candidates
sort last.

--compact prints only what the choice needs, in the same order: per
candidate name, email, account_id, score, reviewed, last_reviewed,
on_change, and with --load or --asked balanced, waiting and votes
(load.waiting and load.reviewed), asked, answered, pending, last_asked and
hold. At the top, the change, owner, commit_author, order and
paths_without_history, and on_change: everyone on the change now but the
owner, [{name, email, role}]. excluded keeps name, email and reason. Files,
aliases, factors and the paths examined are left out.

--summary is the shortest view, a few hundred bytes to about 2 KB, for
choosing at a glance. eligible is one line per person with no hold who is
not on the change, in the tool's order (order: score, or balanced with
--load or --asked), numbered from 1: "RANK name <email> #account_id
score=S rev=R last=DATE [bal=B waiting=W pending=P] marks" (the email is
add_as when the history's is stale; marks: senior, fixes, newcomer,
inactive, maintainer, no_account, master:author or master:reviewer,
port:N,...). On a port, master_change is "NUMBER BRANCH STATUS" and
ports is one line per other port, "NUMBER PROJECT BRANCH STATUS: name(+V),
name", with the vote of each reviewer who voted. held is one line per held person not on
the change, ending in ": " and the hold reasons; held_omitted, those
--limit cut, is {reason: [names]} with the numbers in a reason as N. on_change is "name ROLE", excluded is {reason:
[names]}, and maintainers is "name R|M where", where being eligible:N,
held, on_change:ROLE, excluded:REASON or not_listed. order_rule, files and
factors are left out. It wins over --compact and --table.
""",
        "examples": [
            {
                "command": "gc reviewer-candidates 12345 --repo ~/lustre-release --ref upstream/master",
                "description": "Rank candidates for a change's files",
            },
            {
                "command": "gc reviewer-candidates --path lustre/llite/file.c --months 24",
                "description": "Rank for one file over two years, no change",
            },
            {
                "command": "gc reviewer-candidates 12345 --brief --limit 5",
                "description": "Top five, files as bare paths",
            },
            {
                "command": "gc reviewer-candidates 12345 --limit 15 --load --asked asks.json",
                "description": "Fifteen who know the files, ordered by load",
            },
            {
                "command": "gc reviewer-candidates 12345 --limit 15 --load --asked asks.json --compact",
                "description": "The same, only the fields the choice needs",
            },
            {
                "command": "gc reviewer-candidates 12345 --limit 15 --load --asked asks.json --table",
                "description": "One text row per candidate in ranked order; columns names the fields",
            },
            {
                "command": "gc reviewer-candidates 12345 --limit 30 --load --asked asks.json --summary",
                "description": "Eligible people in order, one line each, then held ones with their reasons",
            },
        ],
        "related": ["reviewers", "add-reviewer", "find-user"],
    },
    "search": {
        "summary": "Search for changes with Gerrit's query syntax",
        "description": """
The query goes to Gerrit as typed: every operator of the web UI search bar
works. One page by default (--limit, --start); --all follows the pages up
to --max. "more_results" is set when Gerrit says there are more, and
"next_start" is where the next page starts.

Operators that find related changes:
  message:"LU-12345"   commit message names it (a ticket, a sha, a word)
  comment:"TEXT"       a review comment mentions it, e.g. a change number
  path:"dir/file.c"    touches that file (exact; ^regex also works)
  file:NAME            touches a file with that path component
  topic:NAME           exact topic; hashtag:NAME (case-insensitive)
  parentof:N, is:open, status:merged, -is:abandoned, -change:N

after:/before: compare with the time a change was last MODIFIED, not
created -- there is no "created after" operator. For "changes since X",
after:X narrows the search on the server; check "created" yourself.
Results come newest-updated first, so a narrow query plus paging beats a
broad query with a small --limit.

Whether tr:/bug: work depends on the server's trackingid configuration,
and footer: only matches trailers written as Key: value it can parse --
if either returns nothing, fall back to message:.
""",
        "examples": [
            {
                "command": "gc search 'message:\"LU-12345\" after:2026-01-01 -is:abandoned'",
                "description": "Changes naming a ticket, touched since January",
            },
            {
                "command": "gc search --all 'path:\"lustre/llite/file.c\" after:2026-06-01 status:open'",
                "description": "Every open change touching a file, all pages",
            },
            {
                "command": "gc search 'comment:12345 -change:12345'",
                "description": "Changes whose reviews mention change 12345",
            },
        ],
        "related": ["related", "info"],
    },
    "find-user": {
        "summary": "Search for users by name",
        "description": """
Search for Gerrit users by name, email, or username. Useful for finding
the exact username before adding as a reviewer. is_bot marks the bot
accounts, by the same list as 'reviewers' (Gerrit leaves some untagged).
""",
        "examples": [
            {
                "command": "gc find-user \"John\"",
                "description": "Search for users named John",
            },
            {
                "command": "gc find-user --limit 20 \"smith\"",
                "description": "Get up to 20 results matching smith",
            },
        ],
        "related": ["add-reviewer", "reviewers"],
    },
    "test-numbers": {
        "summary": "Usable new subtest numbers in a lustre/tests script",
        "description": """
A new subtest's number picks its place in the script: between the test
before it and the test after it. Two open changes adding different numbers
into the same gap still conflict, and the append point (max+1) is where
everyone goes. A number is usable only when
  1. no tip test, open change (on the branch, updated in --days) or except
     list (ALWAYS_EXCEPT, always_except, except/<suite>.ex on master and
     the maintained branches) uses it, and
  2. no open change has a hunk in, or within 3 lines of, its gap: the
     run_test line of the test before it to the first line of the test
     after it (its comment or test_M() line), at the tip.
Each change's hunks are placed on the tip by the nearest test line above
them, so a change on an older base still lands in the right gap. A letter
suffix (--family 56x) goes at the end of its family and is contested when
an open change adds to that family. --suggest K lists usable numbers, one
per gap, gaps inside the range before the append point, and says when the
append point is contested. The .ltsh fragments in <suite>.d/, at the tip
and in open changes, count as used numbers but take no gap. A new subtest
that goes in a fragment needs only check 1: any free number works, in a
taken gap too. A test moved between the script and a fragment is not an
add. Retired numbers are not checked:
git log -S'run_test N ' <branch> -- <file>.
""",
        "examples": [
            {
                "command": "gc test-numbers sanity.sh --suggest 3",
                "description": "Three usable numbers for a new sanity test",
            },
            {
                "command": "gc test-numbers sanity.sh --family 56x",
                "description": "The next 56x letter, and whether its slot is contested",
            },
        ],
        "related": ["conflicts", "search"],
    },
    "batch": {
        "summary": "Reply to multiple comments from a JSON file",
        "description": """
Post multiple replies at once from a JSON file. The file should contain
an array of objects with thread_index, message, and optionally mark_resolved.

The replies go up as one message, as with 'push' (replies on several
patchsets refuse while you have other drafts on the change). It exits 0
only when every entry was posted: 1 when nothing was, 4 when an entry
matched no thread or comment (the others are still posted). Either way the error's
details carry posted, skipped_indices and the per-reply results.
""",
        "examples": [
            {
                "command": "gc batch URL replies.json",
                "description": "Post all replies from replies.json",
            },
        ],
        "related": ["reply", "stage", "push"],
    },
    "continue-reintegration": {
        "summary": "Continue reintegration after resolving conflicts",
        "description": """
After resolving merge conflicts during reintegration, use this command
to continue the cherry-pick process.
""",
        "examples": [
            {
                "command": "gc continue-reintegration",
                "description": "Continue after resolving conflicts",
            },
        ],
        "related": ["skip-reintegration", "finish-patch"],
    },
    "skip-reintegration": {
        "summary": "Skip current change during reintegration",
        "description": """
Skip a conflicting change during reintegration and move to the next one.
""",
        "examples": [
            {
                "command": "gc skip-reintegration",
                "description": "Skip current conflicting change",
            },
        ],
        "related": ["continue-reintegration", "finish-patch"],
    },
    "done": {
        "summary": "Resolve a comment thread with 'Done'",
        "description": """
Reply 'Done' (or your own text) to a thread and resolve it. A shortcut for
'gc reply --done'. The index is the one 'gc comments' printed.
""",
        "examples": [
            {
                "command": "gc done URL 0",
                "description": "Reply 'Done' to thread 0 and resolve it",
            },
            {
                "command": "gc done URL 2 \"Fixed in PS5\"",
                "description": "Resolve thread 2 with your own text",
            },
        ],
        "related": ["ack", "reply", "comments"],
    },
    "ack": {
        "summary": "Resolve a comment thread with 'Acknowledged'",
        "description": """
Reply 'Acknowledged' (or your own text) to a thread and resolve it. A
shortcut for 'gc reply --ack'. The index is the one 'gc comments' printed.
""",
        "examples": [
            {
                "command": "gc ack URL 1",
                "description": "Acknowledge thread 1 and resolve it",
            },
        ],
        "related": ["done", "reply", "comments"],
    },
    "info": {
        "summary": "Patchsets, votes and CI status of a change",
        "description": """
One call for the state of a change: subject, status, every patchset with
its upload date and uploader, each reviewer's votes, the enforced and
optional Maloo results and pending retests for the current patchset, and
the Jenkins build. Bot reviewers are left out unless --show-bots.

Maloo's vote is the verdict (ci.maloo_vote): a failure a retest has since
passed is not counted. A patchset that only changed the commit message is
not built or tested again; its results are the earlier patchset's, named
in ci.results_patchset.

mergeable is false when the current patchset no longer merges into its
branch, what the web UI shows as Merge Conflict: rebase the change and
upload a new patchset. It is true when it merges, and null for a closed
change or when Gerrit cannot say. Gerrit works it out on request, so it
costs one more request per open change.

For the text a reviewer posted with a vote, use
'gc comments URL --all --include-system'.
""",
        "examples": [
            {
                "command": "gc info 64086",
                "description": "Overview of change 64086",
            },
            {
                "command": "gc info --show-bots URL",
                "description": "Include bot reviewers",
            },
        ],
        "related": ["series-info", "maloo", "comments"],
    },
    "series-info": {
        "summary": "'gc info' for every patch in a series",
        "description": """
Find the series from any one of its patches and return 'gc info' for
each patch, root first: patchsets, votes, CI status and Jenkins build.
""",
        "examples": [
            {
                "command": "gc series-info URL",
                "description": "Info for every patch in the series",
            },
        ],
        "related": ["info", "series-status", "related"],
    },
    "maloo": {
        "summary": "Summarize Maloo CI results on a change",
        "description": """
Parse the Maloo messages on a change and summarize enforced and optional
test results, passed and failed, with their links. Several changes may be
given at once. --patchset picks a patchset other than the newest tested
one (single change only).

Maloo's vote is the verdict: once it is +1, earlier enforced failures show
as PASSED_LATER and are not counted. A patchset that only changed the
commit message is not tested again, so the results shown are the earlier
patchset's ("patchset" against "current_patchset").
""",
        "examples": [
            {
                "command": "gc maloo URL",
                "description": "CI results for the newest patchset",
            },
            {
                "command": "gc maloo -r 4 URL",
                "description": "CI results for patchset 4",
            },
            {
                "command": "gc maloo 64086 64087 64088",
                "description": "Several changes in one call",
            },
        ],
        "related": ["info", "watch"],
    },
    "watch": {
        "summary": "Run Maloo triage on a list of watched changes",
        "description": """
Read a JSON file holding an array of objects, each with at least a
'gerrit_url', and run the 'gc maloo' triage on every one.
""",
        "examples": [
            {
                "command": "gc watch ~/patches_to_watch.json",
                "description": "Triage every change in the file",
            },
        ],
        "related": ["maloo", "info"],
    },
    "vote": {
        "summary": "Set a label vote on a change",
        "description": """
Set a review label on the current patchset, such as Code-Review or
Verified, with an optional message. 'label' is an alias.
""",
        "examples": [
            {
                "command": "gc vote URL Code-Review +1",
                "description": "Vote Code-Review +1",
            },
            {
                "command": "gc vote URL Code-Review -1 -m \"See inline comments\"",
                "description": "Vote with a message",
            },
        ],
        "related": ["message", "review"],
    },
    "message": {
        "summary": "Post a change-level message",
        "description": """
Post a top-level message on a change, as the reply box of the Gerrit web
UI does: a patchset-level comment, not attached to a file or line, that
anyone can reply to. It is resolved; --unresolved opens it as a thread
that wants an answer. --no-thread posts a bare change message instead,
a change log entry nobody can reply to (for a notice). To vote at the
same time, use 'gc vote -m'.
""",
        "examples": [
            {
                "command": "gc message URL \"Rebased on the new master\"",
                "description": "Post a message on the change",
            },
            {
                "command": "gc message URL --unresolved \"Can the bot rerun sanity-sec?\"",
                "description": "Ask something that needs an answer",
            },
        ],
        "related": ["vote", "reply"],
    },
    "delete-comment": {
        "summary": "Delete a published comment (Gerrit admins only)",
        "description": """
Delete a published comment. Gerrit keeps it in its thread, replaces the
text with "Comment removed by: <name>; Reason: <reason>" and marks it
resolved; there is no undo. --reason is required, and --dry-run shows
the comment first. Needs Gerrit's Administrate Server capability;
refused in drafts mode.

Published comments cannot be edited -- Gerrit has no such operation --
only deleted. A draft is edited or deleted in the web UI.
""",
        "examples": [
            {
                "command": "gc delete-comment URL 5f25c886_7881c599 --reason \"posted on the wrong change\" --dry-run",
                "description": "Show the comment that would be deleted",
            },
        ],
        "related": ["delete-message", "comments"],
    },
    "delete-message": {
        "summary": "Delete a change message (Gerrit admins only)",
        "description": """
Delete a change message, a change log entry. Gerrit replaces its text
with "Change message removed by: <name>" and the reason; there is no
undo. Take the id from 'gc comments URL --messages' (a unique prefix is
enough) right before deleting: every deletion on a change rewrites its
history, and this message and every later one get new ids. Needs
Gerrit's Administrate Server capability; refused in drafts mode.
""",
        "examples": [
            {
                "command": "gc delete-message URL 6e799299 --reason \"test message\" --dry-run",
                "description": "Show the message that would be deleted",
            },
        ],
        "related": ["delete-comment", "comments"],
    },
    "publish-drafts": {
        "summary": "Publish your draft comments on a change",
        "description": """
Publish every draft comment of the logged-in account on a change, on all
patchsets. Drafts mode exists to stop a publish, so the command refuses
in drafts mode. --dry-run lists the drafts in any mode.
--expect-patchset N refuses when the change is at another patchset.
""",
        "examples": [
            {
                "command": "gc publish-drafts URL --dry-run",
                "description": "List the drafts that a publish would post",
            },
            {
                "command": "gc publish-drafts URL --expect-patchset 3",
                "description": "Publish, only if the change is at patchset 3",
            },
        ],
        "related": ["message", "reply", "review"],
    },
    "abandon": {
        "summary": "Abandon a change",
        "description": """
Abandon a change, with an optional message given as a second argument or
with -m. --dry-run shows what would be abandoned and changes nothing.
""",
        "examples": [
            {
                "command": "gc abandon URL \"Superseded by 64100\"",
                "description": "Abandon with a message",
            },
            {
                "command": "gc abandon --dry-run URL",
                "description": "Show what would be abandoned",
            },
        ],
        "related": ["restore"],
    },
    "restore": {
        "summary": "Restore an abandoned change",
        "description": """
Bring an abandoned change back to open, with an optional message (-m).
""",
        "examples": [
            {
                "command": "gc restore URL -m \"Still needed\"",
                "description": "Restore with a message",
            },
        ],
        "related": ["abandon"],
    },
    "rebase": {
        "summary": "Rebase a change on the server",
        "description": """
Ask Gerrit to rebase a change onto its parent's newest patchset, or onto
the branch tip, without checking anything out. Gerrit refuses a rebase
that conflicts or has nothing to do.
""",
        "examples": [
            {
                "command": "gc rebase URL",
                "description": "Rebase the change on the server",
            },
        ],
        "related": ["related", "checkout", "upload", "conflicts"],
    },
    "lock": {
        "summary": "Lock a change against new patch sets",
        "description": """
Turn a change's patch lock on. The lock is a label whose function is
PatchSetLock (default name Patch-Lock, else --label or $GERRIT_LOCK_LABEL);
the project's admin adds it to project.config. While a change is locked,
Gerrit refuses new patch sets, rebase, abandon, move and edits -- a push
fails with "cannot add patch set to N." -- while reviews, CI votes and
submit go on. Gerrit keeps one lock vote per person; lock treats them as
one switch and adds no vote when the change is already locked by anyone.
A lock does not carry over to a new patch set. gc upload locks every merge
commit it pushes; an action a lock is in the way of (upload, rebase,
abandon) is refused with the list of locked changes, and
--override-locks, given on the user's word, lifts the locks for it and
sets them again after.
""",
        "examples": [
            {
                "command": "gc lock 12345 -m \"testing for landing\"",
                "description": "Lock a change, saying why",
            },
        ],
        "related": ["unlock", "lock-status", "upload"],
    },
    "unlock": {
        "summary": "Unlock a change: remove every lock on it",
        "description": """
Turn a change's patch lock off: remove every lock vote on it, whoever set
it. Removing someone else's lock needs the project to grant Remove Label
on the lock label (or ownership of the change, or admin); a lock that
cannot be removed makes the command fail and names who holds it.
""",
        "examples": [
            {
                "command": "gc unlock 12345",
                "description": "Unlock the change",
            },
        ],
        "related": ["lock", "lock-status"],
    },
    "lock-status": {
        "summary": "Whether a change is locked, and by whom",
        "description": """
Report whether a change is locked and who holds the locks. "configured"
is false when the change's project has no such label. Works without
credentials. Gerrit's search finds locked changes: gc search
"label:Patch-Lock=+1 status:open".
""",
        "examples": [
            {
                "command": "gc lock-status 12345",
                "description": "Is the change locked?",
            },
        ],
        "related": ["lock", "unlock", "search"],
    },
    "set-topic": {
        "summary": "Set a change's topic",
        "description": """
Set or replace the topic of a change. Changes sharing a topic are grouped
together, and 'gc graph' follows them.
""",
        "examples": [
            {
                "command": "gc set-topic URL pcc-ro",
                "description": "Set the topic to pcc-ro",
            },
        ],
        "related": ["hashtag", "graph"],
    },
    "hashtag": {
        "summary": "List, add or remove a change's hashtags",
        "description": """
With no option, list the hashtags on a change. --add and --remove may be
repeated. Hashtags are free-form and can coexist with the topic.
""",
        "examples": [
            {
                "command": "gc hashtag URL",
                "description": "List the hashtags",
            },
            {
                "command": "gc hashtag URL --add ec --remove wip",
                "description": "Add one hashtag and remove another",
            },
        ],
        "related": ["set-topic", "graph"],
    },
    "related": {
        "summary": "The git relation chain of a change",
        "description": """
List every change in the relation chain of a change, root ancestor to tip,
in order: subject, status, Change-Id, the related patchset's commit and,
once merged, the commit that landed (merged_commit).
""",
        "examples": [
            {
                "command": "gc related URL",
                "description": "List the chain the change belongs to",
            },
        ],
        "related": ["series-info", "series-status", "graph"],
    },
    "checkout": {
        "summary": "Fetch a change and check it out",
        "description": """
Fetch a change's ref into the current git repository and check it out.
HEAD is detached unless --branch names a branch to create. --patchset
picks a patchset other than the newest. 'co' is an alias.
""",
        "examples": [
            {
                "command": "gc checkout URL",
                "description": "Check out the newest patchset, detached",
            },
            {
                "command": "gc checkout -r 3 -b review-64086 URL",
                "description": "Patchset 3 on a new branch",
            },
        ],
        "related": ["work-on-patch", "review"],
    },
    "graph": {
        "summary": "Interactive graph of every change related to a series",
        "description": """
Build an HTML graph of all the changes related to a series: branches,
abandoned forks and stale patchsets, plus the series sharing its topic
or hashtags. The argument may be a change or a JIRA ticket (LU-18222),
which picks the anchor change itself. Opens it in a browser unless
--no-open; -o saves it. --conflicts REPO trial-merges the in-flight
changes in a local clone. Unlike 'series-status', which follows one
linear chain, this shows the whole topology. A merge change (two
parents, built only so a change can stand on two series) is not drawn:
the change on it gets an edge from each merge parent's change and an
on_merge note; an octopus merge is dropped with its edges. A batch
merge (an octopus building the next -next batch, listed as for
'conflicts', 72334 "master-next-next" by default) is not drawn either:
its members are labelled with its name (batch), a change on it gets
on_batch, and --conflicts also lands each change on it (conflicts.
batches).
""",
        "examples": [
            {
                "command": "gc graph URL",
                "description": "Graph the series and open it",
            },
            {
                "command": "gc graph LU-18222 --no-open -o /tmp/lu18222.html",
                "description": "Graph a ticket's changes into a file",
            },
        ],
        "related": ["series-status", "related", "set-topic", "hashtag", "conflicts"],
    },
    "conflicts": {
        "summary": "Which open changes a change collides with, and who moves",
        "description": """
Trial-merge one change against the open changes on its branch that touch
its files and are likely to land soon. --repo is a local clone of the
project (default: the current directory); only fetched objects are added
to it. --commit SHA tests a local commit, and the local commits below it,
instead of the uploaded patchset: verify a rearrangement before uploading.
--worktree tests the uncommitted edits of tracked files in the checkout,
whose HEAD must be the change (else invalid input): a throwaway commit
of HEAD's tree with those edits, on HEAD's parent with HEAD's message,
built in a temporary index and tested as --commit tests a commit; the
index, HEAD and branches are left alone. Compare --commit HEAD with
--worktree to verify an edit.

Candidates are skipped (listed in skipped, with the reason) when they need
a new patchset anyway: a Code-Review -1/-2 from a human other than the
owner, a Jenkins -1, or an in-flight change below them with either. The
rest are tiered:
  frozen       queued in <branch>-next (only when -next is not stale)
  batch        in a batch merge (see below; batch names it)
  lands-first  ready (Jenkins +1, Maloo +1, 2 non-owner CR +1, 1 for a
               backport) or a release blocker/priority hashtag
  same-effort  shares a hashtag (not an ignored or release one), the
               topic or a ticket key named in the subject (LU-12345,
               LU-23456: [A-Z][A-Z0-9]+-digits; not an ignored one)
               with the change
  other        the rest; listed in not_tried unless --all
same-effort and other are limited to --max-age days (default 30); --with
CN checks a change whatever the filters say. These hashtags are fnmatch
globs (case-sensitive), each list replaced by its environment variable
(comma-separated, also read from gerrit-cli's .env) when set and not
blank: GERRIT_CONFLICTS_BLOCKER_TAGS (default *_review_blocker),
GERRIT_CONFLICTS_PRIORITY_TAGS (default *_review_priority),
GERRIT_CONFLICTS_IGNORE_TAGS (default pw_*,fortestonly,forbuildonly),
GERRIT_CONFLICTS_IGNORE_TICKETS (ticket keys that never make the same
effort: umbrella tickets; default LU-6142,LU-17000). A
*_review_blocker or *_review_priority tag never counts as shared, even
with other release globs configured. --blocker-tag GLOB and
--priority-tag GLOB (repeatable or comma-separated) replace the first two
for one run; ranks {blocker, priority, ignore, ignore_tickets} echoes
those in effect.

Two changes collide only when they do not land together: each checked
pair is tried in both orders as cherry-pick submit lands it (landing:
target_first, candidate_first), one change's stack picked onto the
branch tip and the other's stack part above what both share picked on
top. Where a change sits (its old base) does not matter; one that only
conflicts when picked onto the other's uploaded commit is clean. A pair
is in conflicts if a landing order conflicts. via names the candidate's
ancestor the conflict is at, own_via the target's in-flight parent it is
at (the colliding lines are that parent's, not the change's own); only a
conflicting pick names one. Pairs that land cleanly but still collide
are in silent_only, check: duplicate-test (a
test defined twice), duplicate-value (an OBD_FAIL value, or an
OBD_CONNECT / OBD_CONNECT2 flag value, used twice), duplicate-exception
(both add the same test to ALWAYS_EXCEPT); only what both sides added
counts, not what the base already had twice. same_function [{file,
functions}] names the functions both sides' own diffs edit (the function
a hunk sits in, found by git's cpp funcname rule in the old text whatever
the user's diff settings, and the definitions and prototypes a hunk adds
or removes; keywords and upper-case macro names are not functions); a
pair that merges cleanly and shares one is in watch instead of clean
("clean merge, same function edited: build the combination"). --hunks
adds the conflict-marker regions with their kind: insert-insert,
edit-edit, adjacent, context; a region's line is where it starts in the
merged file as written with its markers (diff3 style, as text shows),
not a line number of either side; --hunks-for CN (repeatable) only for the
pairs with those changes. --hunks is large on a busy file: run without it
first, then --hunks-for the collisions you will act on (a change that was
not tried is named in notes).

fix_side says which change should move, whoever runs the command:
  target \\ candidate  frozen      batch       lands-first  same-effort  other
  frozen              coordinate  candidate   candidate    candidate    candidate
  batch               target      coordinate  candidate    candidate    candidate
  lands-first         target      target      coordinate   candidate    candidate
  pending             target      target      target       coordinate   candidate
Within lands-first a release blocker outranks priority, which outranks
plain ready. A collision at via is that change's: its tier and hashtags
take the candidate's place. One at own_via is that parent's: its tier
(as in base.parents) and hashtags take the target's, and "target" means
that parent moves. via_change and own_via_change {cn, owner, tier,
readiness, release_hashtags} say who that is (compact: cn, owner, tier).
mine says whose move it is: true when the change's owner is the account
in use (me, a username; owner is the display name, owner_username in
--full the owner's username), null when no account is configured; the
target, each pair and via_change / own_via_change carry it.

When the change does not apply on the branch tip, status is
"needs-rebase", conflicts is null and no pair is tried (counts.tried is
0): where it collides is only known once it lands. Rebase it locally and
rerun with --commit or --worktree. rebase_cause is "parent" when it, or
the stack member it is blocked by, conflicts with the newer patchset of
its own parent and lands on the tip with the older one it sits on
(rebase_onto {cn, ps, for}: rebase onto that; for names the blocking
member), "branch" otherwise, "merge" when the series under a merge
change it stands on each land alone but not on each other
(merge_conflict {merge, series, at, files, for}: at is the change that
does not apply on the series before it). Only an open change can be
checked. outdated_parent {cn, ps, current, status,
files} is set when the change sits on an older patchset of its parent,
status read from the landing on the tip: clean (it lands on its parents'
current patchsets), conflict with files (the parent's new patchset is
the cause, as for rebase_cause parent) or unknown (it does not land for
another reason); own_stack entries
sitting on an older patchset of the change below carry on_old_patchset
{of, ps, current}, and a child conflicting with the current one parent
{cn, files}. With --commit, a local commit below the change that is an
older patchset of its change is replaced by the current patchset; a
local edit is tested as it is. base says whether rebasing is an option
(rebase: "would move ready/queued parents" when a parent is frozen or
lands-first); on_branch and on_next are the change against the branch
and <branch>-next (on_next: clean, conflict with the queued change in
with, blocked, error, queued when it is in the queue itself, not-tried
when it does not apply on the branch tip so there is nothing to put on
-next, stale or no-next); errors [{cn, reason}] the candidates that
could not be tried: a commit that could not be fetched, or a trial merge
git failed ("trial merge failed"); own_stack how its parents and
children fare (each entry's status, and files when it does not apply;
the parents in both, bottom first, are every in-flight
change the stack is tried with, including those below a parent's current
patchset); already_conflicting the candidates that do not apply on the
tip by themselves. counts: candidates = the open changes the file:
queries found (they leave out changes older than --max-age that are not
ready, queued or release-tagged, so those show up nowhere), minus the
own stack, plus open --with changes; after_filters = those the filters
kept (handed to the trial merges, plus not_tried); tried = pairs
trial-merged; conflicting = entries in conflicts and silent_only;
watch = entries in watch. Gerrit's mergeable flag and conflicts: search
are not used. It models Gerrit's cherry-pick submit (outdated_parent:
clean means the change lands as it is only there); the silent checks,
the readiness
voters (jenkins, Maloo, the Code-Review count) and the ignored-ticket
defaults are Lustre's. Read-only towards Gerrit; needs git 2.40 or
newer.

A merge change (an open change whose commit has two parents, uploaded
only so a change can be built on two in-flight series) never lands. A
change on one (the target, a candidate or a child) lands the way its
series do: the in-flight changes under each merge parent, the first
parent's series then the second's, then its own diff based on the merge
commit; parents already landed drop out, one neither landed nor in
flight is its base. own_stack.parents and base.parents list every
series' members and then the merge, {cn, merge: true, parents}. A merge
change is never a candidate (skipped: "merge: never lands"); an octopus
merge (3+ parents, a test build) is ignored. Checking a merge change is
invalid input naming the open changes on it. With --commit, a local
merge commit is no change's: the commits under each of its parents
come below it, and its Change-Id, if any, names the merge.

A batch merge is an octopus merge change that builds the next
<branch>-next batch, for changes to stack on and test against (72334
"master-next-next"). The list (change -> name) is BATCH_MERGES in
gerrit_cli/conflicts.py, default {72334: "master-next-next"};
GERRIT_CONFLICTS_BATCH_MERGES replaces it ("72334=master-next-next,
72400=foo"; empty: none), echoed as batch_merges. One not open on the
change's branch is skipped (batches_skipped, --full only). Its members
are the in-flight series under its parents (Gerrit's related changes,
through every parent; landed ones are skipped). A batch lands as it
would: on <branch>-next (the branch when there is none or it is stale),
its members not in -next (by Change-Id) on top, series by series, then
the change's stack bar the members; the batch commit itself, built on
an older branch, is not used. batches {name: {cn, ps, status, files,
with, by, member_ps, at}}, status clean, conflict (with [{cn, files}]:
the members it conflicts with, each tried with only the members it and
the change stand on), blocked (with: those of its blocking parent),
error, queued (in <branch>-next already, not a member), member (in it already; member_ps when it has an older patchset),
batch-does-not-apply (a member does not
apply itself, at {cn, files}; no verdict on the change), not-tried or
skipped. Members are candidates in tier batch,
never skipped as old or vetoed; one also queued in <branch>-next stays
frozen. The batch merge is never a candidate, and checking it is
invalid input. A change on it is tried on the branch with its own diff
alone and after the members with that diff; own_stack.parents starts
with {cn, batch}.

The default output is compact; --full prints every field. Compact: per
pair cn, subject (cut at 70 characters), owner, mine, tier, readiness,
fix_side, files, release_hashtags (only the release ones), landing as
one string in the order given by orders ("conflict/clean":
target_first/candidate_first), and only when set: via, own_via,
via_change / own_via_change (cn, owner, mine, tier), silent, forced,
hunks, and same_function only in watch and
silent_only. clean, already_conflicting and not_tried are counts;
commit, tested_commit (unless --commit tested another commit), project
and tip are left out. --full adds those, each pair's commit and ps (the
candidate's current patchset, to fetch it), every hashtag, the per-order
results as objects and the change lists behind the counts. Hunks appear
only with --hunks or --hunks-for, in either form.

--human prints a coloured report for a person instead of JSON, from the
same compact result: collisions grouped under the change whose lines
conflict (pairs that collide only through it, via, listed under it),
tier, landing order and fix_side in words, then silent, watch and the
counts. Colour only on a terminal without NO_COLOR. Not with --pretty,
--full or --envelope; errors go to stderr as one line. Agents keep the
JSON.
""",
        "examples": [
            {
                "command": "gc conflicts 12345 --repo ~/lustre-release",
                "description": "Collisions of the uploaded patchset",
            },
            {
                "command": "gc conflicts 12345 --repo ~/lustre-release --hunks-for 23456",
                "description": "Conflict regions of the collision with 23456 only",
            },
            {
                "command": "gc conflicts 12345 --repo ~/lustre-release --human",
                "description": "Readable report for a person, grouped by the conflicting change",
            },
            {
                "command": "gc conflicts 12345 --repo ~/lustre-release --worktree",
                "description": "Check the uncommitted edits of the change checked out",
            },
            {
                "command": "gc conflicts 12345 --repo ~/lustre-release --commit HEAD",
                "description": "Check a local rearrangement before uploading",
            },
            {
                "command": "gc conflicts 12345 --with 23456 --all",
                "description": "Also check one given change and the 'other' tier",
            },
            {
                "command": "gc conflicts 12345 --repo ~/lustre-release --full",
                "description": "Every field, with the changes behind the counts",
            },
        ],
        "related": ["graph", "rebase", "related", "info"],
    },
    "describe": {
        "summary": "Machine-readable description of the commands",
        "description": """
Print JSON describing the commands, their arguments, output fields and
suggested next actions. --command limits it to one command.
""",
        "examples": [
            {
                "command": "gc describe",
                "description": "Describe every command",
            },
            {
                "command": "gc describe --command comments",
                "description": "Describe one command",
            },
        ],
        "related": ["explain", "examples"],
    },
    "examples": {
        "summary": "Workflow cheatsheets",
        "description": """
Print example command sequences for a workflow: quick (the default),
staging, series, reviewers, or all.
""",
        "examples": [
            {
                "command": "gc examples staging",
                "description": "The staged-reply workflow",
            },
        ],
        "related": ["explain", "describe"],
    },
    "explain": {
        "summary": "Detailed usage and examples for one command",
        "description": """
Describe one command with examples and related commands. Aliases are
accepted. 'gc <command> --help' lists every argument.
""",
        "examples": [
            {
                "command": "gc explain comments",
                "description": "Explain the comments command",
            },
        ],
        "related": ["examples", "describe"],
    },
}

# Aliases for command lookup
COMMAND_ALIASES = {
    "extract": "comments",
    "co": "checkout",
    "s": "search",
    "label": "vote",
}


# Workflow examples for the 'examples' command
WORKFLOW_EXAMPLES = {
    "quick": {
        "title": "Quick Start - Single Change Review",
        "description": "The fastest way to review and reply to comments on a single change.",
        "examples": [
            ("gc comments URL", "Get unresolved comments (remembers URL)"),
            ("gc reply 0 --done", "Mark comment 0 as done (uses remembered URL)"),
            ("gc reply 1 \"Fixed in latest PS\"", "Reply to comment 1"),
        ],
    },
    "staging": {
        "title": "Staging Workflow - Batch Multiple Replies",
        "description": "Stage multiple replies locally, review them, then push all at once.",
        "examples": [
            ("gc comments URL", "Get comments to address"),
            ("gc stage --done 0", "Stage 'Done' for thread 0"),
            ("gc stage 1 \"Will fix in follow-up\"", "Stage reply for thread 1"),
            ("gc stage --ack 2", "Stage acknowledgment for thread 2"),
            ("gc upload CHANGE_ID", "Upload the amended commit as a new patchset"),
            ("gc staged list", "Review all staged replies"),
            ("gc push --dry-run CHANGE_ID", "Preview what will be posted"),
            ("gc push CHANGE_ID", "Post all staged replies"),
        ],
    },
    "series": {
        "title": "Series Workflow - Multi-Patch Review Session",
        "description": "Review a series of related patches interactively with rebase support.",
        "examples": [
            ("gc review-series URL", "Start session for a patch series"),
            ("gc status", "Check current session state"),
            ("gc comments", "Get comments for current patch"),
            ("gc stage --done 0", "Stage reply"),
            ("gc finish-patch", "Complete current patch, move to next"),
            ("gc push CHANGE_ID", "Push staged replies for a change"),
            ("gc abort", "Exit session without finishing"),
        ],
    },
    "reviewers": {
        "title": "Reviewer Management",
        "description": "Add, remove, and find reviewers on changes.",
        "examples": [
            ("gc reviewers URL", "Reviewers and CCs, with role, votes and last activity"),
            ("gc find-user john", "Search for users by name"),
            ("gc add-reviewer URL username", "Add a reviewer"),
            ("gc add-reviewer --cc URL username", "Add as CC only"),
            ("gc remove-reviewer URL username", "Remove a reviewer"),
        ],
    },
}


def cmd_search(args):
    """Search Gerrit for changes matching a query."""
    cli = _cli()
    command = "search"
    pretty = getattr(args, 'pretty', False)

    try:
        client = cli.GerritCommentsClient()
        if getattr(args, 'all', False):
            results = client.search_all(args.query, max_results=args.max)
        else:
            results = client.search_changes(
                query=args.query,
                limit=args.limit,
                start=args.start,
            )

        changes = []
        for change in results:
            owner = change.get("owner", {})
            entry = {
                "number": change.get("_number"),
                "subject": change.get("subject", ""),
                "project": change.get("project", ""),
                "branch": change.get("branch", ""),
                "status": change.get("status", ""),
                "owner": owner.get("name", owner.get("email", "")),
                "updated": change.get("updated", ""),
                "url": client.format_change_url(change.get("project", ""), change.get("_number")),
            }
            if change.get("created"):
                entry["created"] = change["created"]
            if change.get("submitted"):
                entry["submitted"] = change["submitted"]
            if change.get("topic"):
                entry["topic"] = change["topic"]
            if change.get("hashtags"):
                entry["hashtags"] = change["hashtags"]
            insertions = change.get("insertions", 0)
            deletions = change.get("deletions", 0)
            if insertions or deletions:
                entry["size"] = f"+{insertions}/-{deletions}"
            changes.append(entry)

        data = {
            "query": args.query,
            "count": len(changes),
            "changes": changes,
        }
        # Gerrit flags the last change of a page when there are more; a
        # full page alone does not mean that.
        if results and results[-1].get("_more_changes"):
            data["more_results"] = True
            start = 0 if getattr(args, 'all', False) else args.start
            data["next_start"] = start + len(results)

        output_success(data, command, pretty)
        sys.exit(ExitCode.SUCCESS)

    except Exception as e:
        sys.exit(output_error(error_code_for(e), str(e), command, pretty))


def cmd_explain(args):
    """Show detailed usage for a specific command."""
    command_name = args.command_name.lower().replace("_", "-")

    # Resolve aliases
    command_name = COMMAND_ALIASES.get(command_name, command_name)

    if command_name not in COMMAND_EXPLANATIONS:
        available = sorted(COMMAND_EXPLANATIONS.keys())
        print(f"Unknown command: {command_name}", file=sys.stderr)
        print(f"\nAvailable commands:", file=sys.stderr)
        for cmd in available:
            info = COMMAND_EXPLANATIONS[cmd]
            print(f"  {cmd:20} {info['summary']}", file=sys.stderr)
        sys.exit(1)

    info = COMMAND_EXPLANATIONS[command_name]

    # Format output
    output = []
    output.append(f"gc {command_name} - {info['summary']}")
    output.append("=" * 60)
    output.append("")
    output.append("DESCRIPTION:")
    output.append(info['description'].strip())
    output.append("")
    output.append("EXAMPLES:")
    for ex in info['examples']:
        output.append(f"  $ {ex['command']}")
        output.append(f"    {ex['description']}")
        output.append("")

    if info.get('related'):
        output.append("RELATED COMMANDS:")
        output.append(f"  {', '.join(info['related'])}")
        output.append("")

    output.append(f"For full argument list, use: gc {command_name} --help")

    print("\n".join(output))


def cmd_examples(args):
    """Show common usage examples and workflows."""
    workflow = getattr(args, 'workflow', 'quick') or 'quick'

    if workflow == "all":
        # Show all workflows
        workflows_to_show = ["quick", "staging", "series", "reviewers"]
    else:
        workflows_to_show = [workflow]

    output = []
    output.append("=" * 60)
    output.append("GERRIT-COMMENTS EXAMPLES")
    output.append("=" * 60)
    output.append("")

    for wf_name in workflows_to_show:
        wf = WORKFLOW_EXAMPLES[wf_name]
        output.append(f"## {wf['title']}")
        output.append("")
        output.append(wf['description'])
        output.append("")

        for cmd, desc in wf['examples']:
            output.append(f"  $ {cmd}")
            output.append(f"    # {desc}")
        output.append("")

    output.append("-" * 60)
    output.append("Tips:")
    output.append("  - Use 'gc explain <command>' for detailed help on any command")
    output.append("  - URL can be a full Gerrit URL or just a change number")
    output.append("  - Most commands support --pretty for readable JSON output")
    output.append("")
    output.append("Workflows: quick, staging, series, reviewers, all")
    output.append("  $ gc examples staging    # Show staging workflow")
    output.append("  $ gc examples all        # Show all workflows")

    print("\n".join(output))


def cmd_describe(args):
    """Show machine-readable API description."""
    from ..cli import build_parser
    from ..describe import complete_description, get_tool_description

    pretty = getattr(args, 'pretty', False)
    command_name = getattr(args, 'command_name', None)
    tool_desc = complete_description(get_tool_description(), build_parser())

    if command_name:
        normalized = command_name.replace(".", " ")
        normalized = COMMAND_ALIASES.get(normalized, normalized)
        matching = [c for c in tool_desc.commands if c.name == normalized]
        if not matching:
            sys.exit(output_error(
                ErrorCode.INVALID_INPUT,
                f"Unknown command: {command_name}",
                "describe",
                pretty,
            ))
        data = matching[0].to_dict()
    else:
        data = tool_desc.to_dict()

    output_success(data, "describe", pretty)
    sys.exit(ExitCode.SUCCESS)
