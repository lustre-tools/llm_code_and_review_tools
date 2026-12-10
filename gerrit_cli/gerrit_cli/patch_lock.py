"""Patch locks: one on/off switch over Gerrit's PatchSetLock label.

A patch lock is a label whose function is PatchSetLock (the project's
config defines it; the default name is "Patch-Lock").  While anyone holds
the label's highest value on the current patch set, Gerrit refuses new
patch sets, rebase, abandon, move and edits of the change; votes,
comments and submit still work.  Gerrit keeps one such vote per person,
and the change is unlocked only when every one is gone.

This module presents that as one switch: locking adds no vote when the
change is already locked by anyone, and unlocking removes every lock,
whoever set it.  It only calls the REST endpoints the web UI uses, so it
can never do more than the account may do there.
"""

import os
from typing import Any

LOCK_LABEL_ENV_VAR = "GERRIT_LOCK_LABEL"
DEFAULT_LOCK_LABEL = "Patch-Lock"

LOCK_OPTIONS = ["DETAILED_LABELS", "DETAILED_ACCOUNTS"]
# Also the current commit, to tell a merge commit by its parents.
LOCK_OPTIONS_WITH_COMMIT = LOCK_OPTIONS + ["CURRENT_REVISION",
                                           "CURRENT_COMMIT"]


def lock_label(explicit: str | None = None) -> str:
    """The label name: explicit, else $GERRIT_LOCK_LABEL, else Patch-Lock."""
    return (explicit or os.environ.get(LOCK_LABEL_ENV_VAR)
            or DEFAULT_LOCK_LABEL)


def account_fields(info: dict[str, Any]) -> dict[str, Any]:
    """The fields of an AccountInfo worth printing."""
    out: dict[str, Any] = {"account_id": info.get("_account_id")}
    for key in ("name", "username", "email"):
        if info.get(key):
            out[key] = info[key]
    return out


def holder_names(accounts: list[dict[str, Any]]) -> str:
    """'Alice, Bob' for printed accounts (account_fields output)."""
    return ", ".join(a.get("name") or a.get("username")
                     or str(a.get("account_id")) for a in accounts)


def lock_state(change: dict[str, Any], label: str) -> dict[str, Any]:
    """Who holds a lock on a change, read from its ChangeInfo.

    Args:
        change: ChangeInfo fetched with LOCK_OPTIONS (or
            LOCK_OPTIONS_WITH_COMMIT for "is_merge").
        label: The lock label's name.

    Return: {"configured": bool, "lock_value": int | None,
             "locks": [ApprovalInfo, ...], "permitted": bool,
             "removable_ids": set of account ids, "is_merge": bool}.
             "configured" is False when the change's project has no such
             label; the lock fields are then empty.  "is_merge" is True
             when the current patch set has two or more parents (needs
             the commit options).
    """
    revision = (change.get("revisions") or {}).get(
        change.get("current_revision") or "", {})
    parents = (revision.get("commit") or {}).get("parents") or []
    is_merge = len(parents) > 1
    info = (change.get("labels") or {}).get(label)
    if info is None:
        return {"configured": False, "lock_value": None, "locks": [],
                "permitted": False, "removable_ids": set(),
                "is_merge": is_merge}
    # PatchSetLock counts the label's highest value as the lock.
    values = [int(v) for v in (info.get("values") or {}) if v.strip()]
    lock_value = max(values) if values else 1
    locks = [a for a in info.get("all") or []
             if (a.get("value") or 0) >= lock_value]
    permitted = [int(v) for v in
                 (change.get("permitted_labels") or {}).get(label, [])]
    removable = (change.get("removable_labels") or {}).get(label) or {}
    removable_ids = {a.get("_account_id")
                     for accounts in removable.values() for a in accounts}
    return {"configured": True, "lock_value": lock_value, "locks": locks,
            "permitted": lock_value in permitted,
            "removable_ids": removable_ids, "is_merge": is_merge}


def remove_all_locks(
    client: Any, change_number: int, state: dict[str, Any], me: int | None,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Remove every lock on a change that the account may remove.

    Args:
        client: GerritCommentsClient.
        change_number: The change.
        state: lock_state() of the change.
        me: The calling account's id.

    Return: (removed, refused) as account_fields lists; refused holds
            the locks the account may not remove, which stay.
    """
    removed: list[dict[str, Any]] = []
    refused: list[dict[str, Any]] = []
    label = _label_of(state)
    for vote in state["locks"]:
        who = vote.get("_account_id")
        if who == me:
            client.delete_vote(change_number, "self", label)
            removed.append(account_fields(vote))
        elif who in state["removable_ids"]:
            client.delete_vote(change_number, who, label)
            removed.append(account_fields(vote))
        else:
            refused.append(account_fields(vote))
    return removed, refused


def set_lock(client: Any, change_number: int, state: dict[str, Any],
             message: str | None = None) -> None:
    """Vote the lock on a change (the caller checks it is not locked)."""
    client.post_review(
        change_number=change_number,
        revision_id="current",
        message=message or None,
        labels={_label_of(state): state["lock_value"]},
    )


def _label_of(state: dict[str, Any]) -> str:
    return state.get("label") or lock_label()


def fetch_lock_state(client: Any, change_number: int, label: str,
                     with_commit: bool = False) -> tuple[dict, dict]:
    """Fetch a change and its lock_state (with "label" set in it).

    Return: (ChangeInfo, lock_state).
    """
    change = client.get_change(
        change_number,
        LOCK_OPTIONS_WITH_COMMIT if with_commit else LOCK_OPTIONS)
    state = lock_state(change, label)
    state["label"] = label
    return change, state
