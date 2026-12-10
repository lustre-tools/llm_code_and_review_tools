"""Upload command: push HEAD, or a series ending at HEAD, to Gerrit."""

import sys

from ..envelope import error_response_from_dict
from ..errors import ExitCode
from ..upload import UploadError, upload
from ._helpers import _cli, output_result, output_success


def cmd_upload(args):
    """Push HEAD to refs/for/<branch> as the selected credential set."""
    cli = _cli()
    command = "upload"
    pretty = getattr(args, "pretty", False)

    try:
        data = upload(
            cli.GerritCommentsClient(),
            repo=args.repo,
            change=args.change,
            branch=args.branch,
            project=args.project,
            topic=args.topic,
            dry_run=args.dry_run,
            amend=not args.no_amend,
            series=args.series,
            expect_patchset=args.expect_patchset,
            base=args.base,
            private=getattr(args, "private", None),
            wip=getattr(args, "wip", None),
            ci_reviewers=not getattr(args, "no_ci_reviewers", False),
            author_edit=not getattr(args, "no_author_edit", False),
            max_commits=getattr(args, "max_commits", None),
            # An explicit upload is the owner updating on purpose: a
            # locked merge commit is unlocked, pushed and locked again.
            unlock_merges=True,
            override_locks=getattr(args, "override_locks", False),
        )
    except UploadError as e:
        output_result(
            error_response_from_dict(
                e.code, e.message, command, details=e.details
            ),
            pretty,
        )
        sys.exit(e.exit_code)

    output_success(data, command, pretty)
    sys.exit(ExitCode.SUCCESS)
