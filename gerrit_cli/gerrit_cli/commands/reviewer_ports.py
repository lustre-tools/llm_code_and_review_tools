"""reviewer-candidates on a port: who already knows the change it carries.

A port of a master change to another branch (b2_15, for one) names its
master change in a Lustre-change: trailer.  The people who wrote and reviewed
that master change know the code best, and a reviewer of another port of
the same change reviews this one quickly.  This module finds both from
Gerrit; reviewer_candidates marks and ranks them.
"""

import re

from ..ci_parse import is_bot_participant
from .reviewers import commit_author

# Lustre-change: https://review.whamcloud.com/67210, the /c/<project>/+/N
# form, the old /#/c/N/ form, or a bare number.
_LUSTRE_CHANGE = re.compile(r"^\s*Lustre-change:\s*(\S+)", re.IGNORECASE | re.MULTILINE)
_NUMBER = re.compile(r"(?:/\+/|/c/|\.com/|^)(\d+)(?:[/#?]|$)")

_OPTIONS = ["CURRENT_REVISION", "CURRENT_COMMIT", "DETAILED_LABELS",
            "DETAILED_ACCOUNTS"]
# More ports than this of one change is not expected (one for each
# maintained branch); a cap keeps a bad query from reading Gerrit for minutes.
SEARCH_LIMIT = 25


def master_number(message):
    """The change number in the message's last Lustre-change: trailer, or
    None when the message has none (the change is not a port)."""
    for value in reversed(_LUSTRE_CHANGE.findall(message or "")):
        found = _NUMBER.search(value)
        if found:
            return int(found.group(1))
    return None


def _person(account):
    return {"name": account.get("name") or "", "email": account.get("email") or ""}


def _votes(change):
    """{account_id: Code-Review value} on the change's current votes."""
    votes = (((change.get("labels") or {}).get("Code-Review") or {})
             .get("all") or [])
    return {v.get("_account_id"): v.get("value") or 0 for v in votes}


def _people(change, skip=()):
    """The REVIEWER accounts on a change that are people: not bots, not
    its owner, none in skip (account ids)."""
    owner = (change.get("owner") or {}).get("_account_id")
    out = []
    for account in (change.get("reviewers") or {}).get("REVIEWER") or []:
        who = account.get("_account_id")
        if who == owner or who in skip or is_bot_participant(account):
            continue
        out.append(account)
    return out


def master_summary(change, number):
    """{number, project, branch, status, subject, author, submitter,
    reviewers}: reviewers are the people with a Code-Review vote other
    than 0, but not the submitter, whose +2 on master is the gatekeeper
    who lands it."""
    submitter = change.get("submitter") or {}
    votes = _votes(change)
    reviewers = [dict(_person(a), vote=votes[a["_account_id"]])
                 for a in _people(change, {submitter.get("_account_id")})
                 if votes.get(a.get("_account_id"))]
    return {
        "number": number,
        "project": change.get("project"),
        "branch": change.get("branch"),
        "status": change.get("status"),
        "subject": change.get("subject"),
        "author": commit_author(change),
        "submitter": _person(submitter) if submitter else None,
        "reviewers": reviewers,
    }


def port_summary(change):
    """{number, project, branch, status, owner, reviewers}: each REVIEWER
    with their Code-Review vote, 0 when they have not voted.  On a port
    that is no longer open, only the people who voted: someone who never
    voted did not review it.  Never its submitter, who lands it."""
    votes = _votes(change)
    submitter = (change.get("submitter") or {}).get("_account_id")
    is_open = change.get("status") == "NEW"
    return {
        "number": change.get("_number"),
        "project": change.get("project"),
        "branch": change.get("branch"),
        "status": change.get("status"),
        "owner": _person(change.get("owner") or {}),
        "reviewers": [dict(_person(a), vote=votes.get(a["_account_id"], 0))
                      for a in _people(change, {submitter})
                      if is_open or votes.get(a["_account_id"])],
    }


def _message(change):
    revision = (change.get("revisions") or {}).get(
        change.get("current_revision") or "") or {}
    return (revision.get("commit") or {}).get("message") or ""


def find_ports(client, number, change_id, this_number):
    """The other ports of master change number, not abandoned: changes
    whose Lustre-change: trailer names it, found by a message search
    (ports that took a new Change-Id) and by the master Change-Id (ports
    that kept it, with or without the trailer).  A message hit is kept
    only when its trailer names number, so a change that only mentions
    the URL does not count."""
    found = {}
    queries = [f'message:"review.whamcloud.com/{number}" -status:abandoned']
    if change_id:
        queries.append(f"change:{change_id} -status:abandoned")
    for query in queries:
        for change in client.search_changes(query, limit=SEARCH_LIMIT,
                                            options=_OPTIONS) or []:
            n = change.get("_number")
            if n in (number, this_number) or n in found:
                continue
            same_id = change_id and change.get("change_id") == change_id
            if same_id or master_number(_message(change)) == number:
                found[n] = port_summary(change)
    return sorted(found.values(), key=lambda p: (p["project"] or "",
                                                 p["branch"] or "",
                                                 p["number"] or 0))


def port_context(client, message, this_number):
    """(master, ports) for the change with commit message message:
    master_summary of the change its Lustre-change: trailer names, and
    port_summary of each other port.  (None, []) when the message has no
    trailer."""
    number = master_number(message)
    if number is None:
        return None, []
    change = client.get_change(number, options=_OPTIONS)
    master = master_summary(change, number)
    return master, find_ports(client, number, change.get("change_id"),
                              this_number)


def port_marks(master, ports, gatekeeper_keys=()):
    """[(name, email, fields)] to mark in the ranking.

    The master change's author and reviewers get master: "author" or
    "reviewer" (author wins).  A reviewer of another port gets ports:
    [numbers], and port_waiting: how many of those ports are open with no
    vote of theirs, so that the load rules count that ask and this one
    as one.  gatekeeper_keys (lowercased names and emails from
    --gatekeeper) are not marked: their vote lands the change."""
    def gatekeeper(r):
        return bool({r["name"].lower(), r["email"].lower()}
                     & set(gatekeeper_keys))
    marks = []
    if master:
        author = master.get("author")
        if author:
            marks.append((author["name"], author["email"], {"master": "author"}))
        for r in master.get("reviewers") or []:
            if gatekeeper(r):
                continue
            marks.append((r["name"], r["email"], {"master": "reviewer"}))
    for port in ports:
        for r in port["reviewers"]:
            if gatekeeper(r):
                continue
            waiting = int(port["status"] == "NEW" and not r["vote"])
            marks.append((r["name"], r["email"],
                          {"ports": [port["number"]], "port_waiting": waiting}))
    return marks
