"""Argparse parser definitions for gerrit CLI.

This module contains all the argparse subparser definitions, keeping
the main cli.py focused on command implementations.
"""

import argparse


def thread_index(value: str) -> int:
    """A thread index as 'comments' numbers them: 0, 1, 2, ...

    type=int would take -1, which Python indexing turns into the last
    thread.
    """
    try:
        index = int(value)
    except ValueError:
        raise argparse.ArgumentTypeError(
            f"invalid thread index: {value!r}") from None
    if index < 0:
        raise argparse.ArgumentTypeError(
            f"thread index {index} is negative; 'comments' numbers "
            "threads from 0")
    return index


def thread_index_or_comment_id(value: str) -> int | str:
    """A thread index as 'comments' numbers them, or a comment id.

    Digits alone are an index; anything else is a Gerrit comment id
    ("fe4b1c39_3f8c9a2e", or a UUID), which never is digits alone.  An
    index names a place in the unresolved listing, which shifts as
    threads are resolved; a comment id names the thread for good.
    """
    text = value.strip()
    if text.isdigit():
        return thread_index(text)
    if not text or text.startswith("-") or any(c.isspace() for c in text):
        raise argparse.ArgumentTypeError(
            f"invalid thread index or comment id: {value!r}")
    return text


def add_extract_parser(subparsers):
    """Add the 'comments' subcommand parser (with 'extract' as alias)."""
    parser = subparsers.add_parser(
        "comments",
        aliases=["extract"],
        help="Get comments from a Gerrit change",
        description="Get unresolved comments from a Gerrit change URL",
    )
    parser.add_argument("url", help="Gerrit change URL, number or Change-Id")
    parser.add_argument(
        "--all", "-a",
        action="store_true",
        help="Include resolved comments (default: unresolved only)",
    )
    parser.add_argument(
        "--no-context",
        action="store_true",
        help="Don't include code context around comments",
    )
    parser.add_argument(
        "--context-lines", "-c",
        type=int,
        default=3,
        help="Lines of code context (default: 3)",
    )
    parser.add_argument(
        "--pretty", "-p",
        action="store_true",
        help="Pretty-print JSON output (default: compact JSON)",
    )
    parser.add_argument(
        "--summary", "-s",
        nargs="?",
        const=10,
        type=int,
        metavar="LINES",
        help="Truncate code context to N lines (default: 10). Shows hint to use without --summary for full content.",
    )
    parser.add_argument(
        "--fields",
        type=str,
        default=None,
        help="Comma-separated fields to include per thread. "
             "Available: index,id,file,line,message,author,resolved,patch_set,code_context. "
             "Example: --fields=index,file,message",
    )
    parser.add_argument(
        "--include-system",
        action="store_true",
        help="Include system and CI bot messages (patchset uploads, rebases, "
             "Maloo results, Jenkins builds, Autotest retests) and review "
             "messages that carry only a vote and a comment count",
    )
    parser.add_argument(
        "--include-ci",
        action="store_true",
        help="Include CI/build bot messages only (Maloo, Jenkins, Autotest, "
             "Janitor). Also enabled by --include-system.",
    )
    parser.add_argument(
        "--include-lint",
        action="store_true",
        help="Include lint/style checker messages (wc-checkpatch, "
             "Misc Code Checks Robot).",
    )
    view = parser.add_mutually_exclusive_group()
    view.add_argument(
        "--timeline",
        action="store_true",
        help="Every comment, root or reply, oldest first, one entry each: when, "
             "patchset, author, file/line, thread index, whether the thread is "
             "resolved, and the message. Who said what when, and was it answered. "
             "Inline and patchset-level comments only; --messages lists the "
             "change messages.",
    )
    view.add_argument(
        "--messages",
        action="store_true",
        help="Only the change messages (top-level messages such as a bare "
             "'BUILD' or a review's summary), oldest first: date, patchset, "
             "author, text. CI bot messages need --include-ci; uploads, "
             "rebases and vote-only messages need --include-system.",
    )
    parser.add_argument(
        "--thread",
        metavar="COMMENT_ID",
        default=None,
        help="Only the thread holding this comment id (its root or any reply), "
             "resolved or not; reply to it by that id, since a thread index "
             "here is not the one 'gc reply' takes",
    )
    parser.add_argument(
        "--since",
        metavar="TIME",
        default=None,
        help="Only comments (with --timeline), change messages (with --messages) "
             "or threads with something said at or after TIME (otherwise; the "
             "default listing also drops older review_messages, and threads "
             "keep their index), UTC as Gerrit gives it, e.g. 2026-10-01 or "
             "'2026-10-01 17:30', or an age back from now: 90m, 2h, 1d, 1w",
    )
    return parser


def add_reply_parser(subparsers):
    """Add the 'reply' subcommand parser."""
    parser = subparsers.add_parser(
        "reply",
        help="Reply to a comment",
        description=(
            "Reply to a comment thread. URL is optional if you recently ran "
            "'gc comments'. The thread is its index in the 'comments' "
            "listing, or the id of a comment in it (root_comment.id). "
            "Indices shift as threads are resolved, so for more than one "
            "reply use comment ids, or 'gc batch'. In the output, "
            "comment_id is the comment replied to and reply_id the new "
            "reply's id (null if it could not be read back)."
        ),
    )
    parser.add_argument(
        "thread_index",
        metavar="thread",
        type=thread_index_or_comment_id,
        help="Thread index from 'comments' output, or a comment id in the "
             "thread (root_comment.id); the id does not shift as threads "
             "are resolved",
    )
    parser.add_argument(
        "message",
        nargs="?",
        help="Reply message (required unless --done or --ack)",
    )
    parser.add_argument(
        "--url", "-u",
        help="Gerrit change URL (uses last-used URL from 'gc comments' if omitted)",
    )
    parser.add_argument(
        "--done", "-d",
        action="store_true",
        help="Mark as done (adds 'Done' message and resolves)",
    )
    parser.add_argument(
        "--ack", "-a",
        action="store_true",
        help="Acknowledge (adds 'Acknowledged' message and resolves)",
    )
    parser.add_argument(
        "--resolve", "-r",
        action="store_true",
        help="Mark thread as resolved after reply",
    )
    parser.add_argument(
        "--dry-run", "-n",
        action="store_true",
        help="Show what would be posted without actually posting",
    )
    parser.add_argument(
        "--pretty", "-p",
        action="store_true",
        help="Pretty-print JSON output (default: compact JSON)",
    )
    return parser


def add_batch_parser(subparsers):
    """Add the 'batch' subcommand parser."""
    parser = subparsers.add_parser(
        "batch",
        help="Reply to multiple comments from JSON file",
        description="Post multiple replies from a JSON file",
    )
    parser.add_argument("url", help="Gerrit change URL, number or Change-Id")
    parser.add_argument(
        "file",
        help="JSON file with replies [{comment_id | thread_index | file [+ line], message, mark_resolved}]; '-' reads the JSON from stdin",
    )
    parser.add_argument(
        "--dry-run", "-n",
        action="store_true",
        help="Show what would be posted without actually posting",
    )
    parser.add_argument(
        "--pretty", "-p",
        action="store_true",
        help="Pretty-print JSON output (default: compact JSON)",
    )
    return parser


def add_review_parser(subparsers):
    """Add the 'review' subcommand parser."""
    parser = subparsers.add_parser(
        "review",
        help="Get code changes for review",
        description="Get diffs and changes from a Gerrit change for code review. "
                    "By default returns a compact diff with 3 lines of context per hunk "
                    "(equivalent to 'git diff -U3'). Use --full-context for the full file, "
                    "or --changes-only for just the changed lines.",
    )
    parser.add_argument("url", help="Gerrit change URL, number or Change-Id")
    parser.add_argument(
        "--pretty", "-p",
        action="store_true",
        help="Pretty-print JSON output (default: compact JSON)",
    )
    parser.add_argument(
        "--changes-only", "-c",
        action="store_true",
        dest="changes_only",
        help="Show only changed lines, no surrounding context",
    )
    parser.add_argument(
        "--full-context",
        action="store_true",
        dest="full_context",
        help="Include the full file as context around each change (very verbose; "
             "use for in-depth review of small files)",
    )
    parser.add_argument(
        "--full-content", "-f",
        action="store_true",
        dest="full_content",
        help="Fetch and include the complete new file content alongside the diff",
    )
    parser.add_argument(
        "--unified", "-u",
        type=int,
        default=3,
        metavar="N",
        help="Lines of context around each changed hunk (default: 3). "
             "Ignored if --full-context or --changes-only is given.",
    )
    parser.add_argument(
        "--base", "-b",
        type=int,
        default=None,
        help="Base patchset for comparison (default: parent commit)",
    )
    parser.add_argument(
        "--post-comments",
        metavar="FILE",
        help="Post review comments from JSON file",
    )
    parser.add_argument(
        "--vote",
        type=int,
        choices=[-2, -1, 0, 1, 2],
        help="Code-Review vote (-2 to +2)",
    )
    parser.add_argument(
        "--message", "-m",
        help="Review message",
    )
    parser.add_argument(
        "--no-thread",
        dest="thread",
        action="store_false",
        help="Post the message as a bare change message, a change log "
             "entry nobody can reply to, instead of a patchset-level comment",
    )
    parser.add_argument(
        "--prefix",
        metavar="TEXT",
        help="Prefix prepended to the review message and every comment, "
             "e.g. '[Marc Bot]' (with --post-comments)",
    )
    parser.add_argument(
        "--tag",
        metavar="TAG",
        help="Gerrit review tag, e.g. 'autogenerated:ai-review'; "
             "overrides the 'tag' field in the JSON file (with --post-comments)",
    )
    parser.add_argument(
        "--dry-run", "-n",
        action="store_true",
        help="Show what would be posted without actually posting (with --post-comments)",
    )
    parser.add_argument(
        "--summary", "-s",
        nargs="?",
        const=10,
        type=int,
        metavar="LINES",
        help="Truncate diffs to N lines per hunk (default: 10). Shows hint to use without --summary for full content.",
    )
    return parser


def add_series_comments_parser(subparsers):
    """Add the 'series-comments' subcommand parser."""
    parser = subparsers.add_parser(
        "series-comments",
        help="Get comments for all patches in a series",
        description="Extract comments from all patches in a Gerrit series",
    )
    parser.add_argument(
        "url",
        help="Gerrit change URL, number or Change-Id (any patch in "
             "the series)",
    )
    parser.add_argument(
        "--pretty", "-p",
        action="store_true",
        help="Pretty-print JSON output (default: compact JSON)",
    )
    parser.add_argument(
        "--all", "-a",
        action="store_true",
        help="Include resolved comments",
    )
    parser.add_argument(
        "--no-context",
        action="store_true",
        help="Don't include code context around comments",
    )
    parser.add_argument(
        "--context-lines", "-c",
        type=int,
        default=3,
        help="Lines of code context (default: 3)",
    )
    parser.add_argument(
        "--summary", "-s",
        nargs="?",
        const=10,
        type=int,
        metavar="LINES",
        help="Truncate code context to N lines (default: 10). Shows hint to use without --summary for full content.",
    )
    parser.add_argument(
        "--fields",
        type=str,
        default=None,
        help="Comma-separated fields to include per thread. "
             "Available: index,id,file,line,message,author,resolved,patch_set,code_context. "
             "Example: --fields=index,file,message",
    )
    parser.add_argument(
        "--include-system",
        action="store_true",
        help="Include system and CI bot messages (patchset uploads, rebases, "
             "Maloo results, Jenkins builds, Autotest retests) and review "
             "messages that carry only a vote and a comment count",
    )
    parser.add_argument(
        "--include-ci",
        action="store_true",
        help="Include CI/build bot messages only (Maloo, Jenkins, Autotest, "
             "Janitor). Also enabled by --include-system.",
    )
    parser.add_argument(
        "--include-lint",
        action="store_true",
        help="Include lint/style checker messages (wc-checkpatch, "
             "Misc Code Checks Robot).",
    )
    return parser


def add_review_series_parser(subparsers):
    """Add the 'review-series' subcommand parser."""
    parser = subparsers.add_parser(
        "review-series",
        help="Start reviewing a patch series - shows patches and AI prompt",
        description="List all patches in a series and show the AI review prompt. "
                    "This is the main entry point for AI-assisted patch series review.",
    )
    parser.add_argument(
        "url",
        help="Gerrit change URL, number or Change-Id (any patch in "
             "the series)",
    )
    parser.add_argument(
        "--pretty", "-p",
        action="store_true",
        help="Pretty-print JSON output (default: compact JSON)",
    )
    parser.add_argument(
        "--urls-only", "-u",
        action="store_true",
        help="Output only URLs (one per line)",
    )
    parser.add_argument(
        "--numbers-only", "-n",
        action="store_true",
        help="Output only change numbers (one per line)",
    )
    parser.add_argument(
        "--include-abandoned", "-a",
        action="store_true",
        help="Include abandoned patches in the series",
    )
    parser.add_argument(
        "--no-prompt",
        action="store_true",
        help="Leave the AI review prompt (review_prompt) out of the output",
    )
    checkout = parser.add_mutually_exclusive_group()
    checkout.add_argument(
        "--checkout", "-c",
        action="store_true",
        help="Checkout the first patch with comments and start a session "
             "(the default)",
    )
    checkout.add_argument(
        "--no-checkout",
        action="store_true",
        help="Only list the series: no git state check, no checkout, "
             "no session",
    )
    return parser


def add_series_status_parser(subparsers):
    """Add the 'series-status' subcommand parser."""
    parser = subparsers.add_parser(
        "series-status",
        help="Show status of all patches in a series",
        description="Display status, comments, and review state for each patch",
    )
    parser.add_argument("url", help="Gerrit change URL, number or Change-Id (any patch in series)")
    parser.add_argument(
        "--pretty", "-p",
        action="store_true",
        help="Pretty-print JSON output (default: compact JSON)",
    )
    return parser


def add_work_on_patch_parser(subparsers):
    """Add the 'work-on-patch' subcommand parser."""
    parser = subparsers.add_parser(
        "work-on-patch",
        help="Start working on a patch (checkout and show comments)",
        description=(
            "Checkout a specific patch and show its comments. "
            "Accepts a change number (e.g. 64142) or a full Gerrit URL. "
            "When given a change number, the URL is derived from the GERRIT_URL "
            "environment variable."
        ),
    )
    parser.add_argument(
        "target",
        help="Change number or Gerrit URL",
    )
    return parser


def add_next_patch_parser(subparsers):
    """Add the 'next-patch' subcommand parser."""
    parser = subparsers.add_parser(
        "next-patch",
        help="Move to the next patch in the series",
        description="Checkout the next patch in the current series session.",
    )
    parser.add_argument(
        "--with-comments",
        action="store_true",
        help="Skip to next patch with unresolved comments",
    )
    return parser


def add_finish_patch_parser(subparsers):
    """Add the 'finish-patch' subcommand parser."""
    parser = subparsers.add_parser(
        "finish-patch",
        help="Finish current patch and rebase the series",
        description="Rebase remaining patches on top of changes.",
    )
    parser.add_argument(
        "--stay",
        action="store_true",
        help="Stay on current patch (don't auto-advance)",
    )
    return parser


def add_abort_session_parser(subparsers):
    """Add the 'abort' subcommand parser."""
    parser = subparsers.add_parser(
        "abort",
        help="End session (default: discard changes)",
        description="End the current session. By default, returns to the "
                    "original git state. Use --keep-changes to preserve "
                    "the current git state.",
    )
    parser.add_argument(
        "--keep-changes", "-k",
        action="store_true",
        help="Keep current git state (don't restore original)",
    )
    return parser


def add_rebase_status_parser(subparsers):
    """Add the 'status' subcommand parser."""
    parser = subparsers.add_parser(
        "status",
        help="Show current session status",
        description="Display the current rebase session status.",
    )
    return parser


def add_stage_reply_parser(subparsers):
    """Add the 'stage' subcommand parser."""
    parser = subparsers.add_parser(
        "stage",
        help="Stage a comment reply (without posting)",
        description="Stage a reply to be posted later with 'push'.",
    )
    parser.add_argument(
        "thread_index",
        type=thread_index,
        help="Thread index from 'extract' output",
    )
    parser.add_argument(
        "message",
        nargs="?",
        help="Reply message (required unless --done or --ack)",
    )
    parser.add_argument(
        "--done", "-d",
        action="store_true",
        help="Mark as done",
    )
    parser.add_argument(
        "--ack", "-a",
        action="store_true",
        help="Acknowledge",
    )
    parser.add_argument(
        "--resolve", "-r",
        action="store_true",
        help="Mark as resolved",
    )
    parser.add_argument(
        "--url",
        help="Gerrit change URL (optional if session active)",
    )
    return parser


def add_push_parser(subparsers):
    """Add the 'push' subcommand parser."""
    parser = subparsers.add_parser(
        "push",
        help="Post all staged comment replies (commits: see 'upload')",
        description="Post all staged comment replies to Gerrit. This "
                    "does not push commits; 'upload' does.",
    )
    parser.add_argument(
        "change_number",
        type=int,
        nargs="?",
        help="Change number (optional, pushes all if not specified)",
    )
    parser.add_argument(
        "--dry-run", "-n",
        action="store_true",
        help="Show what would be pushed without posting",
    )
    return parser


def add_upload_parser(subparsers):
    """Add the 'upload' subcommand parser."""
    parser = subparsers.add_parser(
        "upload",
        help="Upload HEAD to Gerrit as a new patchset (git push, over HTTPS)",
        description="Push HEAD to refs/for/<branch> over HTTPS as the "
                    "account of the selected credential set (--user). "
                    "With CHANGE, refuses unless HEAD's Change-Id trailer "
                    "is that change's. Without it, HEAD's Change-Id finds "
                    "the change; one Gerrit does not know is uploaded as "
                    "a new change when --project and --branch are given. "
                    "One commit by default; --series uploads every new "
                    "commit up to HEAD, each to its own change. A "
                    "committer email not registered to the account is "
                    "rewritten to the account's own. --expect-patchset "
                    "refuses when the change has moved on since HEAD was "
                    "written. With GERRIT_UPLOAD_AUTHOR set, that "
                    "person's commits are pushed as the account and "
                    "edited back to their author on Gerrit (notify none), "
                    "so they are not added as a reviewer; "
                    "--no-author-edit pushes them as they are. "
                    "Unlike 'push', which posts staged comment "
                    "replies.",
    )
    parser.add_argument(
        "change",
        nargs="?",
        default=None,
        help="Change number, URL or Change-Id HEAD must belong to "
             "(with --series: one of the uploaded commits must) "
             "(default: the change HEAD's Change-Id names)",
    )
    parser.add_argument(
        "--branch", "-b",
        default=None,
        help="Target branch (default: the change's; required for a new "
             "change)",
    )
    parser.add_argument(
        "--base",
        default=None,
        metavar="BRANCH",
        help="Another server branch HEAD is built on, such as master-next "
             "when a reviewer asked for a rebase onto it: its commits are "
             "not counted, and the push still goes to --branch",
    )
    parser.add_argument(
        "--project",
        default=None,
        help="Gerrit project (default: the change's; required for a new "
             "change)",
    )
    parser.add_argument(
        "--topic", "-t",
        default=None,
        help="Set this topic on the upload",
    )
    parser.add_argument(
        "--repo", "-C",
        default=".",
        help="Git repository to upload from (default: current directory)",
    )
    parser.add_argument(
        "--series",
        action="store_true",
        help="Upload every commit between the branch and HEAD that Gerrit "
             "does not have, each to the change its own Change-Id names. "
             "Without it, more than one such commit is refused",
    )
    parser.add_argument(
        "--no-amend",
        action="store_true",
        help="Refuse, rather than rewrite, when a committer email is "
             "not registered to the account",
    )
    parser.add_argument(
        "--no-author-edit",
        action="store_true",
        help="With GERRIT_UPLOAD_AUTHOR set, push that person's commits "
             "as they are instead of as the account with the author "
             "edited back afterwards. Gerrit then adds the person as a "
             "reviewer of their own change; give a reason to use it",
    )
    visibility = parser.add_mutually_exclusive_group()
    visibility.add_argument(
        "--private",
        dest="private",
        action="store_const",
        const=True,
        default=None,
        help="Upload as private changes, with Jenkins (devops@whamcloud.com) "
             "and Maloo (maloo@whamcloud.com) as reviewers so they can "
             "build and test them. Only when a private change was asked "
             "for; without it a change is public, and updating a private "
             "one is refused",
    )
    visibility.add_argument(
        "--public",
        dest="private",
        action="store_const",
        const=False,
        help="Make a private change public with this upload",
    )
    parser.add_argument(
        "--no-ci-reviewers",
        action="store_true",
        help="With --private, leave out Jenkins and Maloo: CI neither "
             "builds nor tests the change. Only when asked for. Reviewers "
             "the change already has stay",
    )
    readiness = parser.add_mutually_exclusive_group()
    readiness.add_argument(
        "--wip",
        dest="wip",
        action="store_const",
        const=True,
        default=None,
        help="Upload as work in progress: the change shows as WIP and "
             "Gerrit sends no review mail until it is marked ready. "
             "Without --wip or --ready a change keeps its state",
    )
    readiness.add_argument(
        "--ready",
        dest="wip",
        action="store_const",
        const=False,
        help="Mark a work-in-progress change ready for review with this "
             "upload",
    )
    parser.add_argument(
        "--max-commits",
        type=int,
        default=None,
        metavar="N",
        help="Allow up to N commits between the branch and HEAD (default "
             "50). The limit catches a HEAD built on the wrong branch; "
             "raise it only for a series that really is that long and "
             "that the user asked to upload",
    )
    parser.add_argument(
        "--override-locks",
        action="store_true",
        help="Update locked changes anyway: their patch locks are lifted "
             "for the upload and set again after it. Without it an upload "
             "that would update a locked change is refused with the list "
             "(one locked merge commit you update is lifted without it). "
             "Pass it only when the user said so",
    )
    parser.add_argument(
        "--expect-patchset",
        type=int,
        default=None,
        metavar="N",
        help="Refuse unless the change is still at patchset N, the one "
             "HEAD was written to replace. Catches another uploader "
             "getting there first, whose patchset this would silently "
             "replace. Not for --series",
    )
    parser.add_argument(
        "--dry-run", "-n",
        action="store_true",
        help="Run every check and print the push, password redacted, "
             "and what each commit would update or create, without pushing "
             "or rewriting anything",
    )
    return parser


def add_staged_parser(subparsers, handlers):
    """Add the 'staged' command with subcommands for managing staged replies."""
    parser = subparsers.add_parser(
        "staged",
        help="Manage staged comment replies",
        description="View and manage staged comment replies.",
    )
    staged_sub = parser.add_subparsers(dest="staged_command")

    # staged list (default when no subcommand)
    list_parser = staged_sub.add_parser(
        "list",
        help="List all staged operations (default)",
        description="Show all staged comment replies.",
    )
    list_parser.add_argument(
        "--pretty", "-p",
        action="store_true",
        help="Pretty-print JSON output (default: compact JSON)",
    )
    list_parser.set_defaults(func=handlers['staged_list'])

    # staged show <change>
    show_parser = staged_sub.add_parser(
        "show",
        help="Show staged operations for a change",
        description="Show staged operations for a specific change.",
    )
    show_parser.add_argument("change_number", type=int, help="Change number")
    show_parser.add_argument(
        "--pretty", "-p",
        action="store_true",
        help="Pretty-print JSON output (default: compact JSON)",
    )
    show_parser.set_defaults(func=handlers['staged_show'])

    # staged remove <change> <index>
    remove_parser = staged_sub.add_parser(
        "remove",
        help="Remove a staged operation",
        description="Remove a staged operation by index.",
    )
    remove_parser.add_argument("change_number", type=int, help="Change number")
    remove_parser.add_argument("operation_index", type=int, help="Operation index")
    remove_parser.set_defaults(func=handlers['staged_remove'])

    # staged clear <change>
    clear_parser = staged_sub.add_parser(
        "clear",
        help="Clear staged operations for a change",
        description="Remove all staged operations for a change.",
    )
    clear_parser.add_argument(
        "change_number",
        type=int,
        nargs="?",
        help="Change number (omit to clear all)",
    )
    clear_parser.set_defaults(func=handlers['staged_clear'])

    # staged refresh <change>
    refresh_parser = staged_sub.add_parser(
        "refresh",
        help="Refresh staged operations for new patchset",
        description="Update staged operations after new patchset.",
    )
    refresh_parser.add_argument("change_number", type=int, help="Change number")
    refresh_parser.set_defaults(func=handlers['staged_refresh'])

    # Set default to list when no subcommand given
    parser.set_defaults(func=handlers['staged_list'], staged_command='list')

    return parser


def add_continue_reintegration_parser(subparsers):
    """Add the 'continue-reintegration' subcommand parser."""
    parser = subparsers.add_parser(
        "continue-reintegration",
        help="Continue reintegration after resolving conflicts",
        description="Continue cherry-picking after conflict resolution.",
    )
    return parser


def add_skip_reintegration_parser(subparsers):
    """Add the 'skip-reintegration' subcommand parser."""
    parser = subparsers.add_parser(
        "skip-reintegration",
        help="Skip current change during reintegration",
        description="Skip the current conflicting change.",
    )
    return parser


def add_reviewers_parser(subparsers):
    """Add the 'reviewers' subcommand parser."""
    parser = subparsers.add_parser(
        "reviewers",
        help="List reviewers and CCs on a change, with role and activity",
        description="Show everyone on a Gerrit change, reviewers and CCs: "
                    "role, when added, standing votes, whether they voted "
                    "on the current patchset, and their last message or "
                    "inline comment. 'gc explain reviewers' describes "
                    "each field.",
    )
    parser.add_argument("url", help="Gerrit change URL, number or Change-Id")
    parser.add_argument(
        "--pretty", "-p",
        action="store_true",
        help="Pretty-print JSON output",
    )
    return parser


def add_reviewer_candidates_parser(subparsers):
    """Add the 'reviewer-candidates' subcommand parser."""
    parser = subparsers.add_parser(
        "reviewer-candidates",
        help="Rank who reviewed and wrote a change's files lately (git history)",
        description="For each file a change touches, count each person's "
                    "Reviewed-by trailers and authored commits over the "
                    "window in a local lustre-release checkout, merge "
                    "identities, and rank (score = 2 x reviewed + authored). "
                    "Leaves out the owner, the commit author and bots; "
                    "marks people already on the change (on_change). "
                    "Lists who the tree's MAINTAINERS names for the files "
                    "under maintainers, beside the ranking (the file is "
                    "stale; it ranks or adds no one). "
                    "'gc explain reviewer-candidates' describes each field.",
    )
    parser.add_argument("url", nargs="?", default=None,
                        help="Gerrit change URL, number or Change-Id "
                             "(optional with --path)")
    parser.add_argument("--path", dest="paths", action="append", metavar="PATH",
                        help="A file or directory to rank for, instead of "
                             "the change's files (repeatable)")
    parser.add_argument("--repo", "-C", default=".",
                        help="lustre-release checkout whose history to read "
                             "(default: the current directory)")
    parser.add_argument("--ref", default="HEAD",
                        help="History to read, e.g. upstream/master "
                             "(default: HEAD)")
    parser.add_argument("--months", type=int, default=12,
                        help="Window in months (default: 12)")
    parser.add_argument("--widen-to", type=int, default=36, metavar="MONTHS",
                        help="When the window finds fewer than 3 people not "
                             "on the change, or --load/--asked holds everyone "
                             "it finds, read this many months instead "
                             "and say so in widened_from (default: 36, 0 "
                             "never widens)")
    parser.add_argument("--limit", "-n", type=int, default=10,
                        help="Candidates to list, 0 for all (default: 10)")
    parser.add_argument("--exclude", action="append", metavar="NAME_OR_EMAIL",
                        help="Leave this person out too (repeatable)")
    parser.add_argument("--gatekeeper", action="append", metavar="NAME_OR_EMAIL",
                        help="Hold this person as the gatekeeper who lands "
                             "the commits, in every window (repeatable). "
                             "Any use turns off the guess that holds whoever "
                             "has a Reviewed-by on 80%% of the commits")
    parser.add_argument("--email-domain", action="append", metavar="DOMAIN",
                        help="Keep only people whose Gerrit account's "
                             "preferred email is in DOMAIN (exact, case "
                             "ignored, no subdomains; repeatable). Others go "
                             "to excluded as no_account or domain. Reads "
                             "accounts in rank order until the list is full; "
                             "a failed lookup is an error")
    parser.add_argument("--fixes", action="store_true",
                        help="Put the author of each commit in the change's "
                             "Fixes: lines first, marked fixes (author read "
                             "from --repo); the domain filter, exclusions "
                             "and holds still apply to them")
    parser.add_argument("--person", action="append", metavar="NAME_OR_EMAIL",
                        help="Report this person (repeatable) in a people "
                             "list: listed with rank, cut by --limit, "
                             "excluded, or no history on these files, and "
                             "their hold (needs --load or --asked), even "
                             "when the files' history never names them")
    parser.add_argument("--brief", action="store_true",
                        help="Files as bare paths, without per-file counts")
    parser.add_argument("--compact", action="store_true",
                        help="Only what choosing needs: per candidate name, "
                             "email, account, score, reviewed, balanced, "
                             "load, asks and hold; plus who is on the change")
    parser.add_argument("--table", action="store_true",
                        help="Like --compact, but one text row per candidate "
                             "in ranked order (rank, name, email, eligible/"
                             "hold/on_change, senior, Reviewed-by on the "
                             "files, last review, tree-wide reviews in 12 "
                             "months, load and asks); see columns")
    parser.add_argument("--summary", action="store_true",
                        help="Shortest view, a few hundred bytes to ~2 KB: "
                             "the eligible people in the tool's order (order "
                             "says score or balanced), one line each with "
                             "name, email, #account_id, score, Reviewed-by "
                             "on the files, last review, balanced, waiting, "
                             "pending asks and marks; held people with their "
                             "reasons; who is on the change; excluded names "
                             "by reason; MAINTAINERS people. Wins over "
                             "--compact and --table")
    parser.add_argument("--load", action="store_true",
                        help="Read each listed candidate's review load from "
                             "Gerrit and order by balanced (two queries a "
                             "person)")
    parser.add_argument("--asked", metavar="FILE",
                        help="JSON of the caller's earlier reviewer asks per "
                             "person, to weigh and hold by; orders by balanced")
    parser.add_argument("--pretty", "-p", action="store_true",
                        help="Pretty-print JSON output")
    return parser


def add_add_reviewer_parser(subparsers):
    """Add the 'add-reviewer' subcommand parser."""
    parser = subparsers.add_parser(
        "add-reviewer",
        help="Add reviewers to a change (supports fuzzy name matching)",
        description="Add one or more reviewers to a Gerrit change. Supports "
                    "fuzzy matching on names. Every name is matched before "
                    "anyone is added, so an ambiguous one adds nobody. Each "
                    "entry of 'added' is Gerrit's own answer (added_reviewer, "
                    "added_cc, already_on_change or error): no need to run "
                    "'reviewers' afterwards to check.",
    )
    parser.add_argument("url", help="Gerrit change URL, number or Change-Id")
    parser.add_argument(
        "names", nargs="+", metavar="NAME",
        help="Reviewer names, emails, or usernames (fuzzy matching supported)",
    )
    parser.add_argument(
        "--cc",
        action="store_true",
        help="Add as CC instead of reviewer",
    )
    parser.add_argument(
        "--dry-run", "-n",
        action="store_true",
        help="Show who would be added without actually adding",
    )
    parser.add_argument(
        "--pretty", "-p",
        action="store_true",
        help="Pretty-print JSON output",
    )
    return parser


def add_remove_reviewer_parser(subparsers):
    """Add the 'remove-reviewer' subcommand parser."""
    parser = subparsers.add_parser(
        "remove-reviewer",
        help="Remove a reviewer from a change",
        description="Remove a reviewer from a Gerrit change.",
    )
    parser.add_argument("url", help="Gerrit change URL, number or Change-Id")
    parser.add_argument(
        "name",
        help="Reviewer name, email, or username",
    )
    parser.add_argument(
        "--dry-run", "-n",
        action="store_true",
        help="Show who would be removed without actually removing",
    )
    parser.add_argument(
        "--pretty", "-p",
        action="store_true",
        help="Pretty-print JSON output",
    )
    return parser


def add_abandon_parser(subparsers):
    """Add the 'abandon' subcommand parser."""
    parser = subparsers.add_parser(
        "abandon",
        help="Abandon a Gerrit change",
        description="Abandon a Gerrit change with an optional message.",
    )
    parser.add_argument("url", help="Gerrit change URL, number or Change-Id")
    parser.add_argument(
        "message",
        nargs="?",
        default="",
        help="Optional message explaining why (default: none)",
    )
    parser.add_argument(
        "--message", "-m",
        dest="message_flag",
        default=None,
        help="Optional message explaining why (alternative to positional)",
    )
    parser.add_argument(
        "--dry-run", "-n",
        action="store_true",
        help="Show what would be abandoned without actually doing it",
    )
    parser.add_argument(
        "--pretty", "-p",
        action="store_true",
        help="Pretty-print JSON output",
    )
    parser.add_argument(
        "--override-locks",
        action="store_true",
        help="If the change is locked (patch lock), lift the locks for "
             "this and leave them lifted (an abandoned change takes no votes). Pass it only when the user said so",
    )
    return parser


def add_info_parser(subparsers):
    """Add the 'info' subcommand parser."""
    parser = subparsers.add_parser(
        "info",
        help="Quick overview of a change (patchsets, reviews, CI)",
        description="Show patchset upload dates, review scores, "
                    "and CI status in one shot.",
    )
    parser.add_argument("url", help="Gerrit change URL, number or Change-Id")
    parser.add_argument(
        "--show-bots",
        action="store_true",
        help="Include bot accounts in reviewer list (filtered by default)",
    )
    parser.add_argument(
        "--pretty", "-p",
        action="store_true",
        help="Pretty-print JSON output",
    )
    return parser


def add_series_info_parser(subparsers):
    """Add the 'series-info' subcommand parser."""
    parser = subparsers.add_parser(
        "series-info",
        help="Show info for all patches in a series (patchsets, reviews, CI)",
        description="Discover a series from any patch URL and return full info "
                    "(patchset history, reviewers, CI status, Jenkins build) "
                    "for every patch in the series. Combines series discovery "
                    "with per-patch info in a single call.",
    )
    parser.add_argument(
        "url",
        help="Gerrit change URL, number or Change-Id (any patch in "
             "the series)",
    )
    parser.add_argument(
        "--show-bots",
        action="store_true",
        help="Include bot accounts in reviewer list (filtered by default)",
    )
    parser.add_argument(
        "--pretty", "-p",
        action="store_true",
        help="Pretty-print JSON output",
    )
    return parser


def add_watch_parser(subparsers):
    """Add the 'watch' subcommand parser."""
    parser = subparsers.add_parser(
        "watch",
        help="Check CI status on a list of watched patches",
        description="Read a JSON file of watched patches and run Maloo "
                    "triage on each one. The JSON file should be an array "
                    "of objects with at least a 'gerrit_url' field.",
    )
    parser.add_argument(
        "file",
        help="JSON file with watched patches (array of {gerrit_url, ...})",
    )
    return parser


def add_maloo_parser(subparsers):
    """Add the 'maloo' subcommand parser."""
    parser = subparsers.add_parser(
        "maloo",
        help="Triage Maloo test results for a change",
        description="Parse Maloo test messages and show a summary "
                    "of enforced/optional pass/fail results. Maloo's vote "
                    "is the verdict: a failure it has since passed is shown "
                    "as PASSED_LATER. Accepts multiple URLs for batch mode.",
    )
    parser.add_argument("url", nargs="+", help="Gerrit change URL(s), number(s) or Change-Id(s)")
    parser.add_argument(
        "--patchset", "-r",
        type=int,
        default=None,
        help="Patchset number (default: the latest one tested; a "
             "commit-message-only patchset is not tested again). "
             "Only for single-URL mode.",
    )
    parser.add_argument(
        "--pretty", "-p",
        action="store_true",
        help="Pretty-print JSON output",
    )
    return parser


def add_checkout_parser(subparsers):
    """Add the 'checkout' subcommand parser."""
    parser = subparsers.add_parser(
        "checkout",
        aliases=["co"],
        help="Fetch and checkout a Gerrit change",
        description="Fetch a Gerrit change ref and checkout the source. "
                    "Detaches HEAD by default; use --branch to create a branch.",
    )
    parser.add_argument("url", help="Gerrit change URL, number or Change-Id")
    parser.add_argument(
        "--patchset", "-r",
        type=int,
        default=None,
        help="Patchset number (default: latest)",
    )
    parser.add_argument(
        "--branch", "-b",
        default=None,
        help="Create a branch with this name instead of detaching HEAD",
    )
    parser.add_argument(
        "--pretty", "-p",
        action="store_true",
        help="Pretty-print JSON output",
    )
    return parser


def add_find_user_parser(subparsers):
    """Add the 'find-user' subcommand parser."""
    parser = subparsers.add_parser(
        "find-user",
        help="Search for users by name (fuzzy matching)",
        description="Search for Gerrit users by name, email, or username. "
                    "Useful for finding the exact username before adding as reviewer.",
    )
    parser.add_argument(
        "queries", nargs="+", metavar="QUERY",
        help="Names, emails, or usernames to search for; with several, "
             "the output is {results: [one entry per query]}",
    )
    parser.add_argument(
        "--limit", "-n",
        type=int,
        default=10,
        help="Maximum number of results (default: 10)",
    )
    parser.add_argument(
        "--pretty", "-p",
        action="store_true",
        help="Pretty-print JSON output",
    )
    return parser


def add_test_numbers_parser(subparsers):
    """Add the 'test-numbers' subcommand parser."""
    parser = subparsers.add_parser(
        "test-numbers",
        help="Usable new subtest numbers in a lustre/tests script",
        description="Which new subtest numbers are free in a lustre/tests "
                    "script and sit in a gap no open change touches. A number "
                    "is usable only when no tip test, open change or except "
                    "list uses it, and no open change has a hunk in or within "
                    "3 lines of its gap (run_test of the test before it to the "
                    "first line of the test after it). Subtests in .ltsh "
                    "fragments (<suite>.d/) count as used but take no gap: "
                    "a new fragment can use any free number.",
    )
    parser.add_argument(
        "files", nargs="+", metavar="FILE",
        help="Test scripts: sanity.sh or lustre/tests/sanity.sh",
    )
    parser.add_argument(
        "--suggest", type=int, default=0, metavar="K",
        help="List up to K usable numbers, one per gap: inside the range "
             "first, then the append point",
    )
    parser.add_argument(
        "--family", metavar="ID",
        help="The next letter suffix after a family, e.g. 56x gives 56xc "
             "after 56xb; contested when an open change adds to the family",
    )
    parser.add_argument(
        "--branch", default="master",
        help="Target branch, or 'any' (default: master)",
    )
    parser.add_argument(
        "--days", type=int, default=60,
        help="Open changes updated in the last N days (default: 60)",
    )
    parser.add_argument(
        "--except-branches", metavar="B1,B2",
        help="Branches whose except lists a number must avoid "
             "(default: master," + ",".join(("b2_15", "b2_16", "b2_17")) + "; '' for none)",
    )
    parser.add_argument(
        "--human", action="store_true",
        help="A readable report instead of JSON",
    )
    parser.add_argument(
        "--pretty", "-p", action="store_true",
        help="Pretty-print JSON output",
    )
    return parser


def add_explain_parser(subparsers):
    """Add the 'explain' subcommand parser."""
    parser = subparsers.add_parser(
        "explain",
        help="Show detailed usage and examples for a command",
        description="Get detailed documentation with examples for a specific command. "
                    "This helps LLMs and users understand typical workflows and patterns.",
    )
    parser.add_argument(
        "command_name",
        help="Command to explain (e.g., 'add-reviewer', 'stage', 'review-series')",
    )
    return parser


def add_examples_parser(subparsers):
    """Add the 'examples' subcommand parser."""
    parser = subparsers.add_parser(
        "examples",
        help="Show common usage examples and workflows",
        description="Display practical examples showing typical gerrit workflows. "
                    "This helps LLMs and users quickly understand how to use the tool.",
    )
    parser.add_argument(
        "workflow",
        nargs="?",
        choices=["quick", "series", "staging", "reviewers", "all"],
        default="quick",
        help="Workflow to show examples for (default: quick)",
    )
    return parser


def add_done_parser(subparsers):
    """Add the 'done' shortcut command parser."""
    parser = subparsers.add_parser(
        "done",
        help="Mark a comment as done (shortcut for 'reply --done')",
        description="Quickly mark a comment thread as resolved with 'Done' message. "
                    "This is a shortcut for 'gc reply --done <url> <thread_index>'.",
    )
    parser.add_argument("url", help="Gerrit change URL, number or Change-Id")
    parser.add_argument(
        "thread_index",
        type=thread_index,
        help="Thread index from 'comments' output",
    )
    parser.add_argument(
        "message",
        nargs="?",
        default="Done",
        help="Custom message (default: 'Done')",
    )
    parser.add_argument(
        "--pretty", "-p",
        action="store_true",
        help="Pretty-print JSON output",
    )
    return parser


def add_ack_parser(subparsers):
    """Add the 'ack' shortcut command parser."""
    parser = subparsers.add_parser(
        "ack",
        help="Acknowledge a comment (shortcut for 'reply --ack')",
        description="Quickly acknowledge a comment thread with 'Acknowledged' message. "
                    "This is a shortcut for 'gc reply --ack <url> <thread_index>'.",
    )
    parser.add_argument("url", help="Gerrit change URL, number or Change-Id")
    parser.add_argument(
        "thread_index",
        type=thread_index,
        help="Thread index from 'comments' output",
    )
    parser.add_argument(
        "message",
        nargs="?",
        default="Acknowledged",
        help="Custom message (default: 'Acknowledged')",
    )
    parser.add_argument(
        "--pretty", "-p",
        action="store_true",
        help="Pretty-print JSON output",
    )
    return parser


def add_graph_parser(subparsers):
    """Add the 'graph' subcommand parser."""
    parser = subparsers.add_parser(
        "graph",
        help="Visualize the full DAG of related changes as an interactive HTML graph",
        description="Build and display an interactive graph of ALL related changes "
                    "for a Gerrit patch series. Unlike series-status which traces a "
                    "single linear chain, this shows the complete topology including "
                    "branches, abandoned forks, and stale patchsets. Opens an HTML "
                    "file with vis.js visualization.",
    )
    parser.add_argument(
        "url",
        help="Gerrit change URL, number or Change-Id (any patch in "
             "the series), "
             "or a JIRA ticket like LU-18222. Ticket form picks the "
             "anchor automatically: the in-flight patch whose series "
             "has the most in-flight members (newest merged patch "
             "when the ticket has nothing in flight) and pulls in "
             "every change whose subject starts with the ticket. "
             "hashtag:NAME (or #NAME) and topic:NAME build the graph "
             "of the changes carrying that hashtag or topic, picking "
             "the anchor among them, and track them as with "
             "--include-hashtag/--include-topic; the page opens "
             "with them ticked.",
    )
    parser.add_argument(
        "--output", "-o",
        default=None,
        help="Output HTML file path (default: temp file)",
    )
    parser.add_argument(
        "--no-open",
        action="store_true",
        help="Don't open the HTML file in a browser (just save it)",
    )
    parser.add_argument(
        "--skip-ci-details",
        action="store_true",
        help="Skip fetching change messages: no CI links and no review "
        "activity on the Stats tab (faster, fewer API calls)",
    )
    parser.add_argument(
        "--comments",
        action="store_true",
        help="Fetch detailed inline comments per change (slow, adds ~30s for large series)",
    )
    parser.add_argument(
        "--skip-topic",
        action="store_true",
        help="Do NOT include series sharing the anchor's topic "
             "(default: included)",
    )
    parser.add_argument(
        "--skip-hashtag",
        action="store_true",
        help="Do NOT include series sharing the anchor's hashtags "
             "(default: included)",
    )
    parser.add_argument(
        "--include-topic",
        default="",
        metavar="TOPICS",
        help="Comma-separated list of ADDITIONAL topics to include "
             "(beyond the anchor's own topic). They come first in the "
             "page's \"Hashtags/topics\" picker: the changes with a "
             "ticked one stand out, the others fade, and only they are "
             "counted (payload stats.focus)",
    )
    parser.add_argument(
        "--include-hashtag",
        default="",
        metavar="HASHTAGS",
        help="Comma-separated list of ADDITIONAL hashtags to include "
             "(beyond the anchor's own hashtags). Tracked like "
             "--include-topic",
    )
    parser.add_argument(
        "--include-private",
        action="store_true",
        help="Also show private changes the credentials can see. By "
             "default they are left out, so a page served to others "
             "does not show them",
    )
    parser.add_argument(
        "--ticket",
        default="",
        metavar="TICKETS",
        help="Comma-separated list of ADDITIONAL JIRA tickets to "
             "include (e.g. LU-18222). Works like --include-hashtag "
             "but matches changes whose subject STARTS with the "
             "ticket — mere mentions in the commit message don't "
             "count. Combine with a change URL/number to keep your "
             "own anchor, or with a bare-ticket url argument.",
    )
    parser.add_argument(
        "--branch",
        default=None,
        metavar="BRANCH",
        help="Branch for ticket-, hashtag- and topic-mode anchor "
             "selection (default: master). Only used then; with a "
             "change URL/number the anchor's own branch scopes the "
             "graph as usual.",
    )
    parser.add_argument(
        "--cross-project",
        action="store_true",
        help="Allow search-based expansion (topic, hashtag, "
             "commit-parent discovery) to pull in changes from "
             "OTHER projects/branches on the same Gerrit host. "
             "Default: results are scoped to the anchor's project + "
             "branch so a public-facing graph doesn't leak patches "
             "from another repo.",
    )
    parser.add_argument(
        "--conflicts",
        default=None,
        metavar="REPO",
        help="Trial-merge the in-flight changes in REPO, a local clone "
             "of the project: fetches the branch and the changes, "
             "then tries every change on the branch tip (after the "
             "changes it stands on) and every two changes that edit "
             "a common file together. Adds the 'Show conflicts' "
             "checkbox and a Conflicts section to the node panel. "
             "Only fetched objects are added to REPO.",
    )
    parser.add_argument(
        "--name",
        default=None,
        metavar="LABEL",
        help="Display LABEL in the graph title (top-left and browser "
             "tab) instead of the anchor change number. Useful for "
             "naming a series — e.g. 'PCC read-only' instead of "
             "'#38305'.",
    )
    parser.add_argument(
        "--pretty", "-p",
        action="store_true",
        help="Pretty-print JSON output",
    )
    return parser


def add_conflicts_parser(subparsers):
    """Add the 'conflicts' subcommand parser."""
    parser = subparsers.add_parser(
        "conflicts",
        help="Which open changes a change collides with, and which side should move",
        description="Trial-merge one change (or a local commit standing in "
                    "for it) against the open changes on its branch that "
                    "touch its files and are likely to land soon: queued in "
                    "<branch>-next, ready or release priority, or sharing a "
                    "hashtag or topic with it. Both landing orders, each "
                    "change's stack cherry-picked onto the branch tip; also "
                    "duplicate tests, fail_loc and connect flag "
                    "values and test exceptions that merge "
                    "cleanly, and clean merges editing the same "
                    "function. 'gc explain conflicts' describes the output.",
    )
    parser.add_argument(
        "change",
        help="Gerrit change URL, number or Change-Id",
    )
    parser.add_argument(
        "--repo",
        default=".",
        metavar="PATH",
        help="Local clone of the change's project (default: the current "
             "directory). Only fetched objects are added to it.",
    )
    tested = parser.add_mutually_exclusive_group()
    tested.add_argument(
        "--commit",
        default=None,
        metavar="SHA",
        help="Test this local commit (and the local commits below it) "
             "as the change instead of its uploaded patchset",
    )
    tested.add_argument(
        "--worktree",
        action="store_true",
        help="Test the uncommitted edits of tracked files in --repo's "
             "checkout, whose HEAD must be the change (as --commit with a "
             "throwaway commit of them; the index and branches are left "
             "alone)",
    )
    parser.add_argument(
        "--human",
        action="store_true",
        help="A readable, coloured report for a person instead of JSON: "
             "collisions grouped under the change whose lines conflict, "
             "tier, landing order and who moves in words (not with "
             "--pretty, --full or --envelope)",
    )
    parser.add_argument(
        "--full",
        action="store_true",
        help="Every field: commit hashes, all hashtags, per-order results "
             "as objects and the change lists behind clean, "
             "already_conflicting and not_tried (default: compact)",
    )
    parser.add_argument(
        "--hunks",
        action="store_true",
        help="Include each conflict's marker regions and their kind "
             "(insert-insert, edit-edit, adjacent, context). Large on a "
             "busy file; prefer --hunks-for",
    )
    parser.add_argument(
        "--hunks-for",
        dest="hunks_for",
        type=int,
        action="append",
        metavar="CN",
        help="Conflict regions only for the pairs with this change "
             "(repeatable; implies --hunks for those)",
    )
    parser.add_argument(
        "--max-age",
        type=int,
        default=30,
        metavar="DAYS",
        help="Ignore changes not updated for this many days, unless "
             "queued, ready or release priority (default: 30)",
    )
    parser.add_argument(
        "--blocker-tag",
        dest="blocker_tag",
        action="append",
        metavar="GLOB",
        help="Hashtag glob marking a release blocker (repeatable or "
             "comma-separated; replaces $GERRIT_CONFLICTS_BLOCKER_TAGS and "
             "the default *_review_blocker)",
    )
    parser.add_argument(
        "--priority-tag",
        dest="priority_tag",
        action="append",
        metavar="GLOB",
        help="Hashtag glob marking release priority (repeatable or "
             "comma-separated; replaces $GERRIT_CONFLICTS_PRIORITY_TAGS and "
             "the default *_review_priority)",
    )
    parser.add_argument(
        "--with",
        dest="with_",
        type=int,
        action="append",
        metavar="CN",
        help="Check against this change whatever the filters say "
             "(repeatable)",
    )
    parser.add_argument(
        "--all",
        action="store_true",
        help="Also trial-merge the 'other' tier (changes with nothing "
             "pushing them to land soon)",
    )
    parser.add_argument(
        "--pretty", "-p",
        action="store_true",
        help="Pretty-print JSON output",
    )
    return parser


def add_describe_parser(subparsers):
    """Add the 'describe' subcommand parser."""
    parser = subparsers.add_parser(
        "describe",
        help="Show machine-readable API description (for LLMs)",
        description="Returns a structured JSON document describing all available commands, "
                    "their arguments, types, defaults, output fields, and suggested next "
                    "actions. Use this to discover what the tool can do.",
    )
    parser.add_argument(
        "--command",
        dest="command_name",
        help="Show description for a specific command only",
    )
    parser.add_argument(
        "--pretty", "-p",
        action="store_true",
        help="Pretty-print JSON output",
    )
    return parser


def add_set_topic_parser(subparsers):
    """Add the 'set-topic' subcommand parser."""
    parser = subparsers.add_parser(
        "set-topic",
        help="Set the topic on a Gerrit change",
        description="Set or update the topic label on a Gerrit change. "
                    "Topics group related changes together.",
    )
    parser.add_argument("url", help="Gerrit change URL, number or Change-Id")
    parser.add_argument("topic", help="Topic name to set")
    parser.add_argument(
        "--pretty", "-p",
        action="store_true",
        help="Pretty-print JSON output",
    )
    return parser


def add_hashtag_parser(subparsers):
    """Add the 'hashtag' subcommand parser."""
    parser = subparsers.add_parser(
        "hashtag",
        help="Get or modify hashtags on a Gerrit change",
        description="Get, add, or remove hashtags on a Gerrit change. "
                    "Hashtags are free-form tags that can coexist with a change's topic.",
    )
    parser.add_argument("url", help="Gerrit change URL, number or Change-Id")
    parser.add_argument(
        "--add", "-a",
        metavar="TAG",
        action="append",
        default=[],
        help="Hashtag to add (repeatable)",
    )
    parser.add_argument(
        "--remove", "-r",
        metavar="TAG",
        action="append",
        default=[],
        help="Hashtag to remove (repeatable)",
    )
    parser.add_argument(
        "--pretty", "-p",
        action="store_true",
        help="Pretty-print JSON output",
    )
    return parser


def add_restore_parser(subparsers):
    """Add the 'restore' subcommand parser."""
    parser = subparsers.add_parser(
        "restore",
        help="Restore an abandoned Gerrit change",
        description="Restore a previously abandoned change back to active status.",
    )
    parser.add_argument("url", help="Gerrit change URL, number or Change-Id")
    parser.add_argument(
        "-m", "--message",
        help="Optional message explaining the restore",
    )
    parser.add_argument(
        "--pretty", "-p",
        action="store_true",
        help="Pretty-print JSON output",
    )
    return parser


def add_rebase_parser(subparsers):
    """Add the 'rebase' subcommand parser."""
    parser = subparsers.add_parser(
        "rebase",
        help="Trigger a server-side rebase",
        description="Rebase a change on the server without checking it out locally. "
                    "Useful for keeping a series current with its parent branch.",
    )
    parser.add_argument("url", help="Gerrit change URL, number or Change-Id")
    parser.add_argument(
        "--pretty", "-p",
        action="store_true",
        help="Pretty-print JSON output",
    )
    parser.add_argument(
        "--override-locks",
        action="store_true",
        help="If the change is locked (patch lock), lift the locks for "
             "this and set them again after it. Pass it only when the user said so",
    )
    return parser


def add_vote_parser(subparsers):
    """Add the 'vote' subcommand parser."""
    parser = subparsers.add_parser(
        "vote",
        aliases=["label"],
        help="Set a review label (Code-Review, Verified, etc.)",
        description="Set a review label/vote on a Gerrit change. "
                    "Example: gc vote <url> Code-Review +2",
    )
    parser.add_argument("url", help="Gerrit change URL, number or Change-Id")
    parser.add_argument("label", help="Label name (e.g. Code-Review, Verified)")
    parser.add_argument(
        "score", type=int,
        help="Score value (e.g. -2, -1, 0, +1, +2)",
    )
    parser.add_argument(
        "-m", "--message",
        help="Optional review message",
    )
    parser.add_argument(
        "--no-thread",
        dest="thread",
        action="store_false",
        help="Post the message as a bare change message, a change log "
             "entry nobody can reply to, instead of a patchset-level comment",
    )
    parser.add_argument(
        "--pretty", "-p",
        action="store_true",
        help="Pretty-print JSON output",
    )
    return parser


_LOCK_LABEL_HELP = ("Name of the lock label (default: $GERRIT_LOCK_LABEL, "
                    "else Patch-Lock)")


def add_lock_parser(subparsers):
    """Add the 'lock' subcommand parser."""
    parser = subparsers.add_parser(
        "lock",
        help="Lock a change against new patch sets (Patch-Lock +1)",
        description="Set the project's lock label (function PatchSetLock, "
                    "default Patch-Lock) on a change. While any lock is "
                    "set, Gerrit refuses new patch sets, rebase, abandon "
                    "and edits; reviews and submit still work. Does "
                    "nothing if the change is already locked, by anyone. "
                    "Example: gc lock 12345",
    )
    parser.add_argument("url", help="Gerrit change URL, number or Change-Id")
    parser.add_argument("--label", help=_LOCK_LABEL_HELP)
    parser.add_argument(
        "-m", "--message",
        help="Optional message posted with the lock, e.g. the reason",
    )
    parser.add_argument(
        "--pretty", "-p",
        action="store_true",
        help="Pretty-print JSON output",
    )
    return parser


def add_unlock_parser(subparsers):
    """Add the 'unlock' subcommand parser."""
    parser = subparsers.add_parser(
        "unlock",
        help="Unlock a change: remove every lock on it, whoever set it",
        description="Remove every lock on a change, whoever set it, so it "
                    "is unlocked. Others' locks need the project to grant "
                    "Remove Label on the lock label; if one cannot be "
                    "removed the command fails and names it. "
                    "Example: gc unlock 12345",
    )
    parser.add_argument("url", help="Gerrit change URL, number or Change-Id")
    parser.add_argument("--label", help=_LOCK_LABEL_HELP)
    parser.add_argument(
        "--pretty", "-p",
        action="store_true",
        help="Pretty-print JSON output",
    )
    return parser


def add_lock_status_parser(subparsers):
    """Add the 'lock-status' subcommand parser."""
    parser = subparsers.add_parser(
        "lock-status",
        help="Show whether a change is locked, and by whom",
        description="Show whether a change is locked (any vote of the lock "
                    "label's highest value on the current patch set) and "
                    "who holds the locks. Works without credentials. "
                    "Example: gc lock-status 12345",
    )
    parser.add_argument("url", help="Gerrit change URL, number or Change-Id")
    parser.add_argument("--label", help=_LOCK_LABEL_HELP)
    parser.add_argument(
        "--pretty", "-p",
        action="store_true",
        help="Pretty-print JSON output",
    )
    return parser


def add_diff_parser(subparsers):
    """Add the 'diff' subcommand parser."""
    parser = subparsers.add_parser(
        "diff",
        help="Show what changed between two patchsets",
        description="Compare two patchsets of a change to see what was "
                    "modified, for re-review after an update. With no "
                    "patchsets, the newest patchset against the one before "
                    "it (a change with one patchset is shown against its "
                    "parent). To read the change itself, use 'gc review'. "
                    "Examples: gc diff <url>; gc diff <url> 3; "
                    "gc diff <url> 3 5",
    )
    parser.add_argument("url", help="Gerrit change URL, number or Change-Id")
    parser.add_argument(
        "patchset_a", type=int, nargs="?",
        help="Base patchset number (default: the one before patchset_b)",
    )
    parser.add_argument(
        "patchset_b", type=int, nargs="?",
        help="Target patchset number (default: latest)",
    )
    parser.add_argument(
        "--unified", "-u",
        type=int,
        default=3,
        metavar="N",
        help="Lines of context around each changed hunk (default: 3)",
    )
    parser.add_argument(
        "--pretty", "-p",
        action="store_true",
        help="Pretty-print JSON output",
    )
    return parser


def add_message_parser(subparsers):
    """Add the 'message' subcommand parser."""
    parser = subparsers.add_parser(
        "message",
        help="Post a top-level message on a Gerrit change",
        description="Post a top-level message (not a file comment) on a "
                    "Gerrit change: a patchset-level comment, as the web UI's "
                    "reply box makes, which anyone can reply to. It is "
                    "resolved unless --unresolved is given; --no-thread "
                    "posts a bare change message instead.",
    )
    parser.add_argument("url", help="Gerrit change URL, number or Change-Id")
    parser.add_argument("text", help="Message text to post")
    parser.add_argument(
        "--unresolved",
        action="store_true",
        help="Open the comment as an unresolved thread, one that wants "
             "an answer",
    )
    parser.add_argument(
        "--no-thread",
        dest="thread",
        action="store_false",
        help="Post the message as a bare change message, a change log "
             "entry nobody can reply to, instead of a patchset-level comment",
    )
    parser.add_argument(
        "--pretty", "-p",
        action="store_true",
        help="Pretty-print JSON output",
    )
    return parser


def add_delete_comment_parser(subparsers):
    """Add the 'delete-comment' subcommand parser."""
    parser = subparsers.add_parser(
        "delete-comment",
        help="Delete a published comment (Gerrit admins only)",
        description="Delete a published comment. Gerrit keeps it in its "
                    "thread but replaces the text with 'Comment removed by: "
                    "<name>; Reason: <reason>' and resolves it; there is no "
                    "undo. Needs the Administrate Server capability. "
                    "Published comments cannot be edited, only deleted.",
    )
    parser.add_argument("url", help="Gerrit change URL, number or Change-Id")
    parser.add_argument(
        "comment_id",
        help="The comment's id (root_comment.id or replies[].id in "
             "'gc comments --all')",
    )
    parser.add_argument(
        "--reason", required=True,
        help="Why it is deleted; Gerrit shows it in place of the comment",
    )
    parser.add_argument(
        "--dry-run", "-n", action="store_true",
        help="Show the comment that would be deleted, without deleting it",
    )
    parser.add_argument(
        "--pretty", "-p", action="store_true",
        help="Pretty-print JSON output",
    )
    return parser


def add_delete_message_parser(subparsers):
    """Add the 'delete-message' subcommand parser."""
    parser = subparsers.add_parser(
        "delete-message",
        help="Delete a change message (Gerrit admins only)",
        description="Delete a change message (a change log entry). Gerrit "
                    "replaces its text with 'Change message removed by: "
                    "<name>' and the reason; there is no undo. It rewrites "
                    "the change's history, so this message and every later "
                    "one get new ids. Needs the Administrate Server "
                    "capability.",
    )
    parser.add_argument("url", help="Gerrit change URL, number or Change-Id")
    parser.add_argument(
        "message_id",
        help="The message's id, or a unique prefix of it, from "
             "'gc comments <url> --messages'; list it again after any "
             "deletion",
    )
    parser.add_argument(
        "--reason", required=True,
        help="Why it is deleted; Gerrit shows it in place of the message",
    )
    parser.add_argument(
        "--dry-run", "-n", action="store_true",
        help="Show the message that would be deleted, without deleting it",
    )
    parser.add_argument(
        "--pretty", "-p", action="store_true",
        help="Pretty-print JSON output",
    )
    return parser


def add_publish_drafts_parser(subparsers):
    """Add the 'publish-drafts' subcommand parser."""
    parser = subparsers.add_parser(
        "publish-drafts",
        help="Publish your draft comments on a change (full mode only)",
        description="Publish every draft comment of the logged-in account "
                    "on a change, on all patchsets. The command refuses "
                    "in drafts mode. --dry-run lists the drafts in any "
                    "mode and publishes nothing.",
    )
    parser.add_argument("url", help="Gerrit change URL, number or Change-Id")
    parser.add_argument(
        "--dry-run", "-n",
        action="store_true",
        help="List the drafts that would be published; publish nothing",
    )
    parser.add_argument(
        "--expect-patchset",
        type=int,
        metavar="N",
        help="Refuse unless the change is at patchset N",
    )
    parser.add_argument(
        "--pretty", "-p",
        action="store_true",
        help="Pretty-print JSON output",
    )
    return parser


def add_search_parser(subparsers):
    """Add the 'search' subcommand parser."""
    parser = subparsers.add_parser(
        "search",
        aliases=["s"],
        help="Search for Gerrit changes",
        description="Search Gerrit for changes matching a query. Uses the "
                    "same query syntax as the Gerrit web UI search bar. "
                    "Common operators: owner, reviewer, project, branch, "
                    "topic, hashtag, status, label, message, comment, "
                    "path, after, age, is. 'gc explain search' has more.",
    )
    parser.add_argument(
        "query",
        help="Gerrit search query (e.g. 'owner:self status:open', "
             "'project:fs/lustre-release topic:LU-12345')",
    )
    parser.add_argument(
        "--limit", "-n",
        type=int,
        default=25,
        help="Maximum number of results (default: 25)",
    )
    parser.add_argument(
        "--start", "-S",
        type=int,
        default=0,
        help="Offset for pagination (default: 0)",
    )
    parser.add_argument(
        "--all", "-a",
        action="store_true",
        help="Follow Gerrit's pages instead of returning one "
             "(up to --max; --limit and --start are ignored)",
    )
    parser.add_argument(
        "--max",
        type=int,
        default=500,
        help="With --all: stop after this many results (default: 500)",
    )
    parser.add_argument(
        "--pretty", "-p",
        action="store_true",
        help="Pretty-print JSON output",
    )
    return parser


def add_related_parser(subparsers):
    """Add the 'related' subcommand parser."""
    parser = subparsers.add_parser(
        "related",
        help="Get the relation chain (series) for a Gerrit change",
        description="Show all changes in the git relation chain for a change. "
                    "Returns the series from root ancestor to tip, in order. "
                    "Each entry carries its subject, status, Change-Id, the "
                    "related patchset's commit and, once merged, the commit "
                    "that landed (merged_commit).",
    )
    parser.add_argument("url", help="Gerrit change URL, number or Change-Id")
    parser.add_argument(
        "--pretty", "-p",
        action="store_true",
        help="Pretty-print JSON output",
    )
    return parser


def setup_parsers(subparsers, handlers):
    """Set up all subparsers and bind them to command handlers.

    Args:
        subparsers: The argparse subparsers object
        handlers: Dict mapping command names to handler functions

    Returns:
        None - parsers are added to subparsers in-place
    """
    check = subparsers.add_parser("check", help="Check Gerrit configuration and authentication without publishing")
    check.add_argument("--offline", action="store_true", help="Report the configuration file location without network access")
    check.set_defaults(func=handlers['check'])
    # Core comment commands
    add_extract_parser(subparsers).set_defaults(func=handlers['comments'])
    add_reply_parser(subparsers).set_defaults(func=handlers['reply'])
    add_batch_parser(subparsers).set_defaults(func=handlers['batch'])

    # Main entry points
    add_review_series_parser(subparsers).set_defaults(func=handlers['series'])
    add_review_parser(subparsers).set_defaults(func=handlers['review'])

    # Utility commands
    add_series_comments_parser(subparsers).set_defaults(
        func=handlers['series_comments'])
    add_series_status_parser(subparsers).set_defaults(
        func=handlers['series_status'])

    # Interactive mode

    # Session workflow commands
    add_work_on_patch_parser(subparsers).set_defaults(
        func=handlers['work_on_patch'])
    add_next_patch_parser(subparsers).set_defaults(func=handlers['next_patch'])
    add_finish_patch_parser(subparsers).set_defaults(
        func=handlers['finish_patch'])
    add_abort_session_parser(subparsers).set_defaults(
        func=handlers['abort'])
    add_rebase_status_parser(subparsers).set_defaults(
        func=handlers['status'])

    # Staging commands
    add_stage_reply_parser(subparsers).set_defaults(func=handlers['stage'])
    add_push_parser(subparsers).set_defaults(func=handlers['push'])
    add_upload_parser(subparsers).set_defaults(func=handlers['upload'])
    add_staged_parser(subparsers, handlers)  # Has its own subcommands

    # Reintegration commands
    add_continue_reintegration_parser(subparsers).set_defaults(
        func=handlers['continue_reintegration'])
    add_skip_reintegration_parser(subparsers).set_defaults(
        func=handlers['skip_reintegration'])

    # Reviewer commands
    add_reviewers_parser(subparsers).set_defaults(func=handlers['reviewers'])
    add_add_reviewer_parser(subparsers).set_defaults(func=handlers['add_reviewer'])
    add_remove_reviewer_parser(subparsers).set_defaults(
        func=handlers['remove_reviewer'])
    add_find_user_parser(subparsers).set_defaults(func=handlers['find_user'])
    add_test_numbers_parser(subparsers).set_defaults(
        func=handlers['test_numbers'])
    add_reviewer_candidates_parser(subparsers).set_defaults(
        func=handlers['reviewer_candidates'])
    add_abandon_parser(subparsers).set_defaults(func=handlers['abandon'])
    add_checkout_parser(subparsers).set_defaults(func=handlers['checkout'])

    # Test result triage
    add_maloo_parser(subparsers).set_defaults(func=handlers['maloo'])
    add_watch_parser(subparsers).set_defaults(func=handlers['watch'])

    # Change overview
    add_info_parser(subparsers).set_defaults(func=handlers['info'])
    add_series_info_parser(subparsers).set_defaults(
        func=handlers['series_info'])

    # Search
    add_search_parser(subparsers).set_defaults(func=handlers['search'])

    # Change management
    add_set_topic_parser(subparsers).set_defaults(
        func=handlers['set_topic'])
    add_hashtag_parser(subparsers).set_defaults(func=handlers['hashtag'])
    add_related_parser(subparsers).set_defaults(func=handlers['related'])
    add_restore_parser(subparsers).set_defaults(func=handlers['restore'])
    add_rebase_parser(subparsers).set_defaults(func=handlers['rebase'])

    # Review operations
    add_vote_parser(subparsers).set_defaults(func=handlers['vote'])
    add_lock_parser(subparsers).set_defaults(func=handlers['lock'])
    add_unlock_parser(subparsers).set_defaults(func=handlers['unlock'])
    add_lock_status_parser(subparsers).set_defaults(
        func=handlers['lock_status'])
    add_diff_parser(subparsers).set_defaults(func=handlers['diff'])

    # Top-level messaging
    add_message_parser(subparsers).set_defaults(func=handlers['message'])
    add_publish_drafts_parser(subparsers).set_defaults(
        func=handlers['publish_drafts'])
    add_delete_comment_parser(subparsers).set_defaults(
        func=handlers['delete_comment'])
    add_delete_message_parser(subparsers).set_defaults(
        func=handlers['delete_message'])

    # Help/documentation commands
    add_explain_parser(subparsers).set_defaults(func=handlers['explain'])
    add_examples_parser(subparsers).set_defaults(func=handlers['examples'])

    # Shortcut commands
    add_done_parser(subparsers).set_defaults(func=handlers['done'])
    add_ack_parser(subparsers).set_defaults(func=handlers['ack'])

    # Sashiko automated review

    # Visualization
    add_graph_parser(subparsers).set_defaults(func=handlers['graph'])
    add_conflicts_parser(subparsers).set_defaults(func=handlers['conflicts'])

    # Self-description (LLM discoverability)
    add_describe_parser(subparsers).set_defaults(func=handlers['describe'])
