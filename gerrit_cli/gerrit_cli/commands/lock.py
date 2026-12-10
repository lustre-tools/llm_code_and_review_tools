"""Patch lock commands: lock, unlock, lock-status.

See gerrit_cli.patch_lock: lock and unlock are one on/off switch over
Gerrit's PatchSetLock label -- lock adds no vote when the change is
already locked by anyone, unlock removes every lock, whoever set it.
"""

import sys

from ..errors import ErrorCode, ExitCode
from ..mode import MODE_ENV_VAR, MODE_FULL, DraftModeError, is_drafts_mode
from ..patch_lock import (DEFAULT_LOCK_LABEL, LOCK_LABEL_ENV_VAR,  # noqa: F401
                          account_fields, fetch_lock_state, holder_names,
                          lock_state, remove_all_locks, set_lock)
from ..patch_lock import lock_label as _lock_label
from ._helpers import _cli, error_code_for, output_error, output_success


def lock_label(args) -> str:
    """The label name: --label, else $GERRIT_LOCK_LABEL, else Patch-Lock."""
    return _lock_label(getattr(args, "label", None))


def _not_configured(change_number: int, label: str) -> str:
    return (f"Change {change_number}'s project has no '{label}' label. "
            f"Use --label (or {LOCK_LABEL_ENV_VAR}) if the lock label has "
            f"another name; an admin adds it to the project's "
            f"project.config.")


def cmd_lock_status(args):
    """Show whether a change is locked, and by whom."""
    cli = _cli()
    command = "lock-status"
    pretty = getattr(args, "pretty", False)
    label = lock_label(args)
    try:
        _, change_number = cli.GerritCommentsClient.parse_gerrit_url(args.url)
        client = cli.GerritCommentsClient()
        change, state = fetch_lock_state(client, change_number, label)
        data = {
            "change_number": change_number,
            "status": change.get("status"),
            "label": label,
            "configured": state["configured"],
            "locked": bool(state["locks"]),
            "locked_by": [account_fields(a) for a in state["locks"]],
        }
        output_success(data, command, pretty)
        sys.exit(ExitCode.SUCCESS)
    except ValueError as e:
        sys.exit(output_error(ErrorCode.INVALID_INPUT, str(e), command, pretty))
    except Exception as e:
        sys.exit(output_error(error_code_for(e), str(e), command, pretty))


def cmd_lock(args):
    """Lock a change: vote the lock label's highest value on it."""
    cli = _cli()
    command = "lock"
    pretty = getattr(args, "pretty", False)
    label = lock_label(args)
    try:
        _, change_number = cli.GerritCommentsClient.parse_gerrit_url(args.url)
        client = cli.GerritCommentsClient()
        change, state = fetch_lock_state(client, change_number, label)
        if not state["configured"]:
            sys.exit(output_error(ErrorCode.INVALID_INPUT,
                                  _not_configured(change_number, label),
                                  command, pretty))
        if change.get("status") != "NEW":
            sys.exit(output_error(
                ErrorCode.CHANGE_CLOSED,
                f"Change {change_number} is {change.get('status')}; only "
                f"an open change can be locked.", command, pretty))

        if state["locks"]:
            # Already on: a second vote would only be one more lock for
            # unlock to remove.
            data = {
                "success": True,
                "change_number": change_number,
                "label": label,
                "already_locked": True,
                "locked": True,
                "locked_by": [account_fields(a) for a in state["locks"]],
            }
            output_success(data, command, pretty)
            sys.exit(ExitCode.SUCCESS)
        if not state["permitted"]:
            sys.exit(output_error(
                ErrorCode.API_ERROR,
                f"Your account may not set {label} "
                f"+{state['lock_value']} on change {change_number}.",
                command, pretty))

        set_lock(client, change_number, state,
                 message=getattr(args, "message", None))
        data = {
            "success": True,
            "change_number": change_number,
            "label": label,
            "already_locked": False,
            "locked": True,
            "locked_by": [account_fields(client.get_self_account())],
        }
        output_success(data, command, pretty)
        sys.exit(ExitCode.SUCCESS)
    except DraftModeError as e:
        sys.exit(output_error(ErrorCode.CONFIG_ERROR, str(e), command, pretty))
    except ValueError as e:
        sys.exit(output_error(ErrorCode.INVALID_INPUT, str(e), command, pretty))
    except Exception as e:
        sys.exit(output_error(error_code_for(e), str(e), command, pretty))


def cmd_unlock(args):
    """Unlock a change: remove every lock on it, whoever set it."""
    cli = _cli()
    command = "unlock"
    pretty = getattr(args, "pretty", False)
    label = lock_label(args)
    try:
        if is_drafts_mode():
            # Removing a vote publishes a change message; there is no draft
            # of it, just as there is no draft vote.
            raise DraftModeError(
                f"Removing a lock cannot be drafted. {MODE_ENV_VAR} allows "
                f"draft comments only; have the account owner run this "
                f"with {MODE_ENV_VAR}={MODE_FULL}.")
        _, change_number = cli.GerritCommentsClient.parse_gerrit_url(args.url)
        client = cli.GerritCommentsClient()
        change, state = fetch_lock_state(client, change_number, label)
        if not state["configured"]:
            sys.exit(output_error(ErrorCode.INVALID_INPUT,
                                  _not_configured(change_number, label),
                                  command, pretty))

        me = client.get_self_account().get("_account_id")
        removed, refused = remove_all_locks(client, change_number, state, me)
        if refused:
            done = (f" Removed: {holder_names(removed)}." if removed else "")
            sys.exit(output_error(
                ErrorCode.API_ERROR,
                f"Change {change_number} is still locked: your account may "
                f"not remove the lock of {holder_names(refused)}.{done}",
                command, pretty))

        data = {
            "success": True,
            "change_number": change_number,
            "label": label,
            "removed": removed,
            "locked": False,
        }
        output_success(data, command, pretty)
        sys.exit(ExitCode.SUCCESS)
    except DraftModeError as e:
        sys.exit(output_error(ErrorCode.CONFIG_ERROR, str(e), command, pretty))
    except ValueError as e:
        sys.exit(output_error(ErrorCode.INVALID_INPUT, str(e), command, pretty))
    except Exception as e:
        sys.exit(output_error(error_code_for(e), str(e), command, pretty))
