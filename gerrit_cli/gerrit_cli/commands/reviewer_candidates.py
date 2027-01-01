"""reviewer-candidates: who knows the files a change touches.

Reviewer-finding runs worked this out by hand for every change: per
touched file, a git log for Reviewed-by trailers and another for authors
over the last year, tallied and ranked.  This does the tally from a local
checkout's history; picking who to add stays with the caller.
"""

import re
import subprocess
import sys
import unicodedata
from collections import Counter

from ..ci_parse import is_bot_participant
from ..errors import ErrorCode, ExitCode
from ._helpers import _cli, error_code_for, output_error, output_success
from .reviewers import commit_author

# A reviewer is worth more than an author: authors of a file are often
# not the people who review it (get_maintainer.pl's weakness).
REVIEW_WEIGHT = 2
AUTHOR_WEIGHT = 1

_CHANGE_ID = re.compile(r"^Change-Id:\s*(I[0-9a-f]{40})\s*$", re.M)
_TRAILER = re.compile(r"^\s*Reviewed-by:\s*(.*?)\s*<([^<>\s]+)>\s*$",
                      re.IGNORECASE | re.MULTILINE)
_RS, _US = "\x1e", "\x1f"
# Fixes: 1234567890ab ("LU-1 llite: subject")
_FIXES = re.compile(r"^\s*Fixes:\s*([0-9a-fA-F]{7,40})\b", re.MULTILINE)

_CHANGE_OPTIONS = ["CURRENT_REVISION", "CURRENT_COMMIT", "CURRENT_FILES",
                   "DETAILED_LABELS", "DETAILED_ACCOUNTS"]


# With --load or --asked, how many times --limit to weigh before cutting.
BALANCE_POOL = 3

# load_error on someone whose Gerrit account was not found.
NO_ACCOUNT = "no unambiguous Gerrit account"

# Fewer people than this not already on the change, and the window is
# widened to --widen-to months (test files and quiet code often have no
# history in 12 months).
WIDEN_BELOW = 3

# Senior: a Reviewed-by on this many landed commits anywhere in the tree over
# SENIOR_MONTHS (Andreas, 2026-11-11).  A newcomer reviewing a change of
# substance needs one beside them.
SENIOR_REVIEWS = 20
SENIOR_MONTHS = 12

ORDER_RULES = {
    "score": "by score (git history: reviews x2, authorship x1), highest "
             "first",
    "balanced": "people without a hold first, then held people; within "
                "each, by balanced (sqrt(score) x queue x asks x answers), "
                "highest first. Hold: pending asks >= max(6, 7 days of "
                "their Code-Review rate), a gatekeeper, or asked 4+ times, "
                "answered none and under 20 Code-Review votes on Gerrit in "
                "30 days (held 14 days after each ask; someone who votes "
                "more is not held for it); hold_at is the pending count that "
                "holds each person. eligible lists the people shown with "
                "no hold who are not already on the change, in order. "
                "held_omitted names held people the limit left out, so "
                "they are not added by hand. Inactive: no Code-Review vote on "
                "Gerrit in 90 days and no change of their own created then; "
                "held, never asked. Newcomer: no vote in 90 days but owns "
                "new changes; at most one per change, beside a senior "
                "reviewer on changes of substance. Senior: Reviewed-by on "
                "20+ commits tree-wide in 12 months",
}


def normalize_name(name):
    """Lowercase, accents and punctuation dropped, spaces collapsed."""
    text = unicodedata.normalize("NFKD", name or "")
    text = "".join(c for c in text if not unicodedata.combining(c))
    text = re.sub(r"[^\w\s]", " ", text.lower())
    return " ".join(text.split())


def _keys(name, email):
    keys = []
    if email and "@" in email:
        keys.append("e:" + email.strip().lower())
    norm = normalize_name(name)
    if norm:
        keys.append("n:" + norm)
    return keys


class Identities:
    """People as merged identities: one email under two names, or one
    name under two emails, are the same person (union-find on both)."""

    def __init__(self):
        self.parent = {}

    def _find(self, key):
        self.parent.setdefault(key, key)
        while self.parent[key] != key:
            self.parent[key] = self.parent[self.parent[key]]
            key = self.parent[key]
        return key

    def add(self, name, email):
        keys = _keys(name, email)
        for key in keys[1:]:
            self.parent[self._find(key)] = self._find(keys[0])
        return self._find(keys[0]) if keys else None

    def lookup(self, name, email):
        """The person an account is, if any history knows them."""
        for key in _keys(name, email):
            if key in self.parent:
                return self._find(key)
        return None


def change_id(message):
    """The last Change-Id trailer in a commit message, or None."""
    found = _CHANGE_ID.findall(message or "")
    return found[-1] if found else None


def git_history(repo, ref, paths, months):
    """[{hash, name, email, date, reviewers: [(name, email)], files}] for
    the non-merge commits on ref within the window touching paths."""
    cmd = [
        "git", "-C", repo, "-c", "core.quotePath=false",
        "--literal-pathspecs", "log", "--no-merges", "--name-only",
        f"--since={months} months ago",
        f"--format={_RS}%H{_US}%an{_US}%ae{_US}%cs{_US}%B{_US}",
        ref, "--", *paths,
    ]
    proc = subprocess.run(cmd, capture_output=True, text=True,
                          errors="replace")
    if proc.returncode != 0:
        raise ValueError(f"git log failed in {repo}: {proc.stderr.strip()}")
    commits = []
    for record in proc.stdout.split(_RS)[1:]:
        parts = record.split(_US)
        if len(parts) < 6:
            continue
        sha, name, email, date, body, rest = parts[:6]
        commits.append({
            "hash": sha, "name": name, "email": email, "date": date,
            "reviewers": _TRAILER.findall(body),
            "files": [line for line in rest.splitlines() if line.strip()],
            "change_id": change_id(body),
        })
    return commits


def review_counts(repo, ref, months=SENIOR_MONTHS):
    """(Identities, Counter of root -> commits carrying their Reviewed-by)
    over the whole tree's non-merge commits on ref in the window."""
    cmd = ["git", "-C", repo, "log", "--no-merges",
           f"--since={months} months ago", f"--format={_RS}%B", ref]
    proc = subprocess.run(cmd, capture_output=True, text=True,
                          errors="replace")
    if proc.returncode != 0:
        raise ValueError(f"git log failed in {repo}: {proc.stderr.strip()}")
    ids, tally = Identities(), []
    for body in proc.stdout.split(_RS)[1:]:
        tally.append({ids.add(n, e) for n, e in _TRAILER.findall(body)})
    counts = Counter()
    for roots in tally:
        counts.update({ids._find(r) for r in roots if r is not None})
    return ids, counts


def mark_senior(candidates, ids, counts, threshold=SENIOR_REVIEWS):
    """Set senior and reviews_12m on each candidate, by any of their
    names or emails."""
    for entry in candidates:
        aliases = entry.get("aliases") or {}
        roots = {ids.lookup(n, "") for n in [entry.get("name")]
                 + list(aliases.get("names") or [])}
        roots |= {ids.lookup("", e) for e in [entry.get("email")]
                  + list(aliases.get("emails") or [])}
        total = max((counts[ids._find(r)] for r in roots if r is not None),
                    default=0)
        entry["reviews_12m"] = total
        entry["senior"] = total >= threshold


def fixes_authors(repo, message):
    """[{commit, name, email}] for each Fixes: line of message, the author
    read from repo; a commit repo does not have gets found: false."""
    out = []
    for sha in dict.fromkeys(_FIXES.findall(message or "")):
        proc = subprocess.run(
            ["git", "-C", repo, "log", "-1", "--no-walk",
             f"--format=%H{_US}%an{_US}%ae{_US}%s", f"{sha}^{{commit}}", "--"],
            capture_output=True, text=True, errors="replace")
        parts = proc.stdout.strip().split(_US)
        if proc.returncode != 0 or len(parts) != 4:
            out.append({"commit": sha, "found": False})
            continue
        full, name, email, subject = parts
        out.append({"commit": full[:12], "subject": subject, "name": name,
                    "email": email, "found": True})
    return out


def _bot(name, email):
    return is_bot_participant({"name": name, "username": (email or "").split("@")[0]})


# Marked people come first, in this order: a reviewer of another port of
# the change, then the master change's author or reviewer, then a fixes
# author.  The marks only reorder; exclusions and holds still apply.
PREFER = ("ports", "master", "fixes")


def _merge_mark(into, fields):
    """Add one mark's fields to a person's: ports lists join, port_waiting
    adds up, and master "author" wins over "reviewer"."""
    for key, value in fields.items():
        if key == "ports":
            into["ports"] = sorted(set(into.get("ports", [])) | set(value))
        elif key == "port_waiting":
            into[key] = into.get(key, 0) + value
        elif key == "master" and into.get("master") == "author":
            continue
        else:
            into[key] = value


def prefer_key(entry):
    """Sort key part: the marked people first, in PREFER order."""
    return tuple(not entry.get(mark) for mark in PREFER)


def rank_candidates(commits, exclude=(), on_change=None, fixes=(),
                    gatekeepers=(), marked=()):
    """Tally reviews and authorship per person and file, then rank.

    exclude: [(name, email, reason)] people left out (owner, author).
    on_change: [(name, email, role)] people already on the change, who
    are marked, not dropped.
    fixes: [(name, email)] authors of the commits the change fixes: put
    first and marked fixes, even with no history on the files; an
    exclusion still applies to them.
    gatekeepers: [(name, email)] people the caller names as the gatekeeper
    who lands the commits: marked gatekeeper, in every window.
    marked: [(name, email, fields)] people to mark with fields (see
    reviewer_ports.port_marks) and put first in PREFER order, also with
    no history on the files, as fixes authors are.
    Returns (candidates, excluded), each ranked by score.
    """
    ids = Identities()
    events = []  # (name, email, kind, file, date)
    for commit in commits:
        people = [(commit["name"], commit["email"], "authored")]
        people += [(n, e, "reviewed") for n, e in commit["reviewers"]]
        for name, email, kind in people:
            ids.add(name, email)
            for path in commit["files"]:
                events.append((name, email, kind, path, commit["date"]))
    marked = [(name, email, {"fixes": True}) for name, email in fixes] + [
        (name, email, dict(fields)) for name, email, fields in marked]
    # Before any root is used as a key: adding an identity can merge two.
    for name, email, _fields in marked:
        ids.add(name, email)
    for name, email in gatekeepers:
        ids.add(name, email)

    people = {}
    for name, email, kind, path, date in events:
        root = ids.lookup(name, email)
        person = people.setdefault(root, {
            "names": Counter(), "emails": Counter(), "files": {},
            "last_reviewed": "", "last_authored": "", "bot": False,
            "count_reviewed": 0, "count_authored": 0,
        })
        person["names"][name] += 1
        if email:
            person["emails"][email.lower()] += 1
        person["bot"] = person["bot"] or _bot(name, email)
        per_file = person["files"].setdefault(path, {"reviewed": 0, "authored": 0})
        per_file[kind] += 1
        last = "last_" + kind
        person[last] = max(person[last], date)

    # A commit counts once per person however many files it touches.
    for commit in commits:
        seen = set()
        for name, email, kind in [(commit["name"], commit["email"], "authored")] + [
                (n, e, "reviewed") for n, e in commit["reviewers"]]:
            root = ids.lookup(name, email)
            if (root, kind) not in seen:
                seen.add((root, kind))
                people[root]["count_" + kind] += 1

    marks = {}
    for name, email, fields in marked:
        root = ids.lookup(name, email)
        _merge_mark(marks.setdefault(root, {}), fields)
        if root not in people:  # no history on these files in the window
            people[root] = {
                "names": Counter({name: 1}),
                "emails": Counter({email.lower(): 1} if email else {}),
                "files": {}, "last_reviewed": "", "last_authored": "",
                "bot": _bot(name, email),
                "count_reviewed": 0, "count_authored": 0,
            }

    excluded_roots = {}
    for name, email, reason in exclude:
        root = ids.lookup(name, email)
        if root is not None:
            excluded_roots.setdefault(root, reason)
    gatekeeper_roots = {ids.lookup(name, email) for name, email in gatekeepers}
    roles = {}
    for name, email, role in on_change or ():
        root = ids.lookup(name, email)
        if root is not None:
            roles.setdefault(root, role)

    candidates, excluded = [], []
    for root, person in people.items():
        reviewed = person["count_reviewed"]
        authored = person["count_authored"]
        files = sorted(
            ({"path": path, **counts} for path, counts in person["files"].items()),
            key=lambda f: (-(f["reviewed"] * REVIEW_WEIGHT
                             + f["authored"] * AUTHOR_WEIGHT), f["path"]))
        entry = {
            # The commonest spelling; on a tie, the one written with capitals.
            "name": max(person["names"].items(),
                        key=lambda item: (item[1], sum(map(str.isupper, item[0]))))[0],
            "email": (person["emails"].most_common(1) or [("", 0)])[0][0],
            "score": reviewed * REVIEW_WEIGHT + authored * AUTHOR_WEIGHT,
            "reviewed": reviewed,
            "authored": authored,
            # Near 1 for whoever lands every commit (the gatekeeper's
            # Reviewed-by), which says little about knowing these files.
            "review_share": round(reviewed / len(commits), 2) if commits else 0,
            "last_reviewed": person["last_reviewed"] or None,
            "last_authored": person["last_authored"] or None,
            "file_count": len(files),
            "files": files,
            "on_change": roles.get(root),
        }
        entry.update(marks.get(root, {}))
        if root in gatekeeper_roots:
            entry["gatekeeper"] = True
        names = sorted(person["names"])
        emails = sorted(person["emails"])
        if len(names) > 1 or len(emails) > 1:
            entry["aliases"] = {"names": names, "emails": emails}
        reason = "bot" if person["bot"] else excluded_roots.get(root)
        if reason:
            excluded.append(dict(entry, reason=reason))
        else:
            candidates.append(entry)

    def order(entry):
        latest = max(entry["last_reviewed"] or "", entry["last_authored"] or "")
        return (*prefer_key(entry), -entry["score"], -entry["file_count"],
                -int(latest.replace("-", "") or 0), entry["name"])

    return sorted(candidates, key=order), sorted(excluded, key=order)


def _touched(files):
    """The paths in one of Gerrit's file maps, a rename's old path too."""
    found = []
    for path, info in (files or {}).items():
        if path.startswith("/"):  # /COMMIT_MSG, /MERGE_LIST
            continue
        found.append(path)
        old = (info or {}).get("old_path")
        if old:
            found.append(old)
    return list(dict.fromkeys(found))


def merge_files(client, change_number, revision):
    """The files a merge differs in from any of its parents.  Gerrit lists
    a merge's files against the automatic merge, so a merge without
    conflicts lists none; this asks for each parent instead."""
    parents = (revision.get("commit") or {}).get("parents") or []
    if len(parents) < 2:
        return []
    found = []
    for number in range(1, len(parents) + 1):
        found += _touched(client.rest.get(
            f"/changes/{change_number}/revisions/current/files"
            f"?parent={number}"))
    return list(dict.fromkeys(found))


def change_context(client, change_number):
    """(files, exclude, on_change, summary, message) from the change on
    Gerrit; message is the current revision's commit message."""
    change = client.get_change(change_number, options=_CHANGE_OPTIONS)
    revision = (change.get("revisions") or {}).get(
        change.get("current_revision") or "") or {}
    files = _touched(revision.get("files"))
    from_parents = False
    if not files:
        files = merge_files(client, change_number, revision)
        from_parents = bool(files)
    owner = change.get("owner") or {}
    author = commit_author(change)
    exclude = [(owner.get("name", ""), owner.get("email", ""), "owner")]
    if author:
        exclude.append((author["name"], author["email"], "commit_author"))
    on_change = []
    owner_id = owner.get("_account_id")
    for role in ("REVIEWER", "CC"):
        for account in (change.get("reviewers") or {}).get(role) or []:
            if account.get("_account_id") == owner_id:
                continue
            on_change.append((account.get("name", ""),
                              account.get("email", ""), role))
    summary = {
        "change_number": change_number,
        "project": change.get("project"),
        "branch": change.get("branch"),
        "subject": change.get("subject"),
        "owner": {"name": owner.get("name", ""), "email": owner.get("email", ""),
                  "account_id": owner_id},
        "commit_author": author,
    }
    if from_parents:
        summary["paths_from"] = "merge parents"
    message = (revision.get("commit") or {}).get("message") or ""
    return files, exclude, on_change, summary, message


def drop_owner(found, excluded, owner_id):
    """Move the people in found whose Gerrit account owns the change to
    excluded, in place.  fb-7fb73e331f67, fb-494b4ff2f3ab: Di Wang's commits
    say "wangdi" with an email his account does not show, so neither name
    nor email matched the owner; only the account looked up later does."""
    if owner_id is None:
        return
    excluded += [dict(c, reason="owner") for c in found
                 if c.get("account_id") == owner_id]
    found[:] = [c for c in found if c.get("account_id") != owner_id]


def compact_candidate(entry):
    """What choosing a reviewer needs from one candidate, flat: who, how
    well they know the files, their load and asks, and any hold."""
    out = {key: entry.get(key) for key in (
        "name", "email", "account_id", "score", "reviewed", "last_reviewed",
        "on_change", "senior", "reviews_12m")}
    for flag in ("fixes", "newcomer", "inactive", "maintainer"):
        if entry.get(flag):
            out[flag] = True
    for key in ("master", "ports", "port_waiting"):
        if entry.get(key):
            out[key] = entry[key]
    if entry.get("add_as"):
        out["add_as"] = entry["add_as"]
    if entry.get("account_id") is None:
        # fb-4354c0d9d048, fb-40c0a2b9cdb5: no Gerrit account found, so
        # load and holds are unknown and balanced may rank them too high.
        out["no_account"] = True
    if "balanced" in entry:
        out["balanced"] = entry["balanced"]
    if "load" in entry:
        load = entry["load"] or {}
        out["waiting"] = load.get("waiting")
        out["votes"] = load.get("reviewed")
        # fb-501c7741fb5f: "votes 0" read as wrong for someone with +1s
        # 56 days back; say the window, and the longer one when looked at.
        out["votes_days"] = load.get("window_days")
        if "reviewed_active" in load:
            out["votes_active"] = load["reviewed_active"]
            out["active_days"] = load.get("active_days")
    if "asked" in entry:
        asked = entry["asked"] or {}
        for key in ("asked", "answered", "pending", "last_asked"):
            out[key] = asked.get(key)
        out["hold_at"] = entry.get("hold_at")
    if "hold" in entry:
        out["hold"] = entry["hold"]
    if entry.get("reason"):
        out["reason"] = entry["reason"]
    return out


def compact_data(data, on_change):
    """The --compact payload: the change, who is on it, and per candidate
    only the fields compact_candidate keeps; files, factors and the
    examined paths are left out."""
    out = {key: data[key] for key in (
        "change_number", "subject", "owner", "commit_author", "order",
        "order_rule", "eligible", "asked_by", "window_months",
        "widened_from", "paths_without_history", "count", "total_candidates",
        "held_omitted", "maintainers_file", "fixes", "master_change",
        "ports", "email_domains", "domain_unchecked")
        if key in data}
    out["on_change"] = [{"name": name, "email": email or None, "role": role}
                        for name, email, role in on_change]
    out["candidates"] = [compact_candidate(c) for c in data["candidates"]]
    out["excluded"] = [{"name": e.get("name"), "email": e.get("email"),
                        "reason": e.get("reason"),
                        **{k: e[k] for k in ("fixes", "master", "ports")
                           if e.get(k)},
                        **({"account_email": e["account_email"]}
                           if "account_email" in e else {})}
                       for e in data["excluded"]]
    out["maintainers"] = [{k: v for k, v in m.items() if k != "files"}
                          for m in data.get("maintainers") or []]
    return out


TABLE_COLUMNS = ("# name <email> status senior files_rev last_rev rev12m "
                 "[bal waiting votes asked/answered/pending]; status "
                 "ends in maintainer for someone MAINTAINERS names, "
                 "fixes for the author of a commit the change fixes, "
                 "master:author or master:reviewer for the master change "
                 "of a port, and port:N,... for a reviewer of another "
                 "port")

MAINTAINER_COLUMNS = ("name <email> R|M where [sections]: where is "
                      "rank:N in rows, on_change:ROLE, excluded:REASON, "
                      "hold:REASONS or not_listed; information only, "
                      "MAINTAINERS is stale and changes no ranking")


def maintainer_row(m):
    """One short line for a person MAINTAINERS names for the files."""
    return (f"{m.get('name')} <{m.get('email') or ''}> {m.get('role')} "
            f"{_maintainer_where(m)} [{'; '.join(m.get('sections') or [])}]")


def _maintainer_where(m):
    """Where a MAINTAINERS person stands: rank:N, on_change:ROLE,
    excluded:REASON, hold:REASONS or not_listed."""
    if m.get("on_change"):
        where = "on_change:" + str(m["on_change"])
    elif m.get("excluded"):
        where = "excluded:" + str(m["excluded"])
    elif m.get("rank"):
        where = f"rank:{m['rank']}"
    elif m.get("hold"):
        where = "hold:" + _hold_text(m["hold"])
    else:
        where = "not_listed"
    return where


def _hold_text(hold):
    if isinstance(hold, (list, tuple)):
        return ",".join(str(h) for h in hold)
    return str(hold)


def table_row(rank, entry):
    """One short line for a candidate, from fields already computed."""
    if entry.get("on_change"):
        status = "on_change:" + str(entry["on_change"])
    elif entry.get("hold"):
        status = "hold:" + _hold_text(entry["hold"])
    else:
        status = "eligible"
    marks = [m for m in ("fixes", "newcomer", "inactive", "maintainer")
             if entry.get(m)] + port_mark_text(entry)
    if "load" in entry and entry.get("account_id") is None:
        marks.append("no_account")   # fb-40c0a2b9cdb5: load and holds unknown
    if marks:
        status += " " + ",".join(marks)
    # The address Gerrit knows them by, when the history's is stale.
    email = entry.get("add_as") or entry.get("email") or ""
    row = (f"{rank} {entry.get('name')} <{email}> "
           f"{status} {'senior' if entry.get('senior') else '-'} "
           f"{entry.get('reviewed')} {entry.get('last_reviewed') or '-'} "
           f"{entry.get('reviews_12m')}")
    if "balanced" in entry:
        row += f" {entry['balanced']}"
    if "load" in entry:
        load = entry["load"] or {}
        row += f" {load.get('waiting')} {load.get('reviewed')}"
    if "asked" in entry:
        a = entry["asked"] or {}
        row += (f" {a.get('asked')}/{a.get('answered')}/{a.get('pending')}")
    return row


def port_mark_text(entry):
    """["master:author"|"master:reviewer", "port:N,M"] for the marks
    a port gets, as --table and --summary print them."""
    out = []
    if entry.get("master"):
        out.append(f"master:{entry['master']}")
    if entry.get("ports"):
        out.append("port:" + ",".join(str(n) for n in entry["ports"]))
    return out


def port_lines(data):
    """{master_change, ports} as short text for --summary: the master
    change, and per other port its reviewers with their votes."""
    out = {}
    master = data.get("master_change")
    if master:
        out["master_change"] = (f"{master['number']} {master['branch']} "
                                f"{master['status']}")
    if "ports" in data:
        out["ports"] = [
            f"{p['number']} {p['project']} {p['branch']} {p['status']}: "
            + (", ".join(f"{r['name']}({r['vote']:+d})" if r["vote"]
                         else r["name"] for r in p["reviewers"]) or "-")
            for p in data["ports"]]
    return out


def table_data(data, on_change):
    """The --table payload: the --compact header fields, then one text
    row per candidate in ranked order (columns names them) and one per
    excluded person; no per-candidate objects."""
    out = compact_data(data, on_change)
    out["columns"] = TABLE_COLUMNS
    out["rows"] = [table_row(i, c)
                   for i, c in enumerate(data["candidates"], 1)]
    del out["candidates"]
    out["excluded"] = [f"{e.get('name')} <{e.get('email') or ''}> "
                       f"{e.get('reason')}"
                       + (f" {e.get('account_email') or '-'}"
                          if "account_email" in e else "")
                       for e in data["excluded"]]
    out["maintainer_columns"] = MAINTAINER_COLUMNS
    out["maintainers"] = [maintainer_row(m)
                          for m in data.get("maintainers") or []]
    return out


def _number(value):
    """A score field as short as it reads: 3.0 as 3, None as -."""
    if value is None:
        return "-"
    if isinstance(value, float) and value.is_integer():
        return str(int(value))
    return str(value)


def summary_row(entry, rank=None):
    """One short line for a candidate in --summary: who (name, the address
    to add them by and the Gerrit account), the key score fields, and any
    marks; held people end in their reasons."""
    email = entry.get("add_as") or entry.get("email") or ""
    account = entry.get("account_id")
    row = f"{rank} " if rank is not None else ""
    row += f"{entry.get('name')} <{email}> #{account if account is not None else '-'}"
    row += (f" score={_number(entry.get('score'))}"
            f" rev={_number(entry.get('reviewed'))}"
            f" last={entry.get('last_reviewed') or '-'}")
    if "balanced" in entry:
        row += f" bal={_number(entry['balanced'])}"
    if "load" in entry:
        row += f" waiting={_number((entry['load'] or {}).get('waiting'))}"
    if entry.get("asked"):
        row += f" pending={_number(entry['asked'].get('pending'))}"
    marks = [m for m in ("senior", "fixes", "newcomer", "inactive",
                         "maintainer") if entry.get(m)] + port_mark_text(entry)
    if account is None and "load" in entry:
        marks.append("no_account")   # load and holds unknown
    if marks:
        row += " " + ",".join(marks)
    hold = entry.get("hold")
    if hold:
        row += ": " + ("; ".join(hold) if isinstance(hold, (list, tuple))
                       else str(hold))
    return row


def summary_data(data, on_change):
    """The --summary payload, a few hundred bytes to a couple of KB:
    eligible people in the tool's order (the order field), one line each;
    held people with their reasons, those --limit cut only as names grouped
    by reason; who is on the change; excluded names grouped by reason; and the MAINTAINERS people with where they stand.
    No order_rule, files, factors or per-field objects
    (fb-2f3a44bece9a, fb-ecb01caf8cc3, fb-50327d70bed9 and others)."""
    out = {key: data[key] for key in (
        "change_number", "order", "window_months", "widened_from",
        "email_domains", "domain_unchecked") if key in data}
    if data.get("paths_without_history"):
        out["paths_without_history"] = data["paths_without_history"]
    out.update(port_lines(data))
    candidates = data["candidates"]
    eligible = [c for c in candidates
                if not c.get("hold") and not c.get("on_change")]
    out["eligible"] = [summary_row(c, i) for i, c in enumerate(eligible, 1)]
    held = [summary_row(c) for c in candidates
            if c.get("hold") and not c.get("on_change")]
    out["held"] = held
    # The held people --limit cut can be dozens: names under each reason,
    # not a line each (fb-9809a751e198).
    omitted = {}
    for h in data.get("held_omitted") or []:
        reason = re.sub(r"\d+", "N", "; ".join(h.get("hold") or []) or "held")
        omitted.setdefault(reason, []).append(h.get("name"))
    if omitted:
        out["held_omitted"] = omitted
    out["on_change"] = [f"{name} {role}" for name, _email, role in on_change]
    excluded = {}
    for e in data["excluded"]:
        excluded.setdefault(e.get("reason") or "excluded", []).append(
            e.get("name"))
    out["excluded"] = excluded
    # rank in maintainers counts every listed candidate; here say the
    # eligible rank, or held, so it matches the lines above.
    eligible_rank = {id(c): i for i, c in enumerate(eligible, 1)}
    rows = []
    for m in data.get("maintainers") or []:
        where = _maintainer_where(m)
        rank = m.get("rank")
        if (not m.get("on_change") and not m.get("excluded") and rank
                and 0 < rank <= len(candidates)):
            listed = candidates[rank - 1]
            where = (f"eligible:{eligible_rank[id(listed)]}"
                     if id(listed) in eligible_rank else "held")
        rows.append(f"{m.get('name')} {m.get('role')} {where}")
    out["maintainers"] = rows
    out["legend"] = ("eligible: rank name <email> #account_id score "
                     "rev(Reviewed-by on the files) last(review) [bal "
                     "waiting pending] marks; held ends in its reasons; "
                     "'gc explain reviewer-candidates' for the fields")
    return out


def _free(candidate):
    """Counts toward WIDEN_BELOW: not on the change, and found by the
    history (a fixes author with no history on the files does not)."""
    return not candidate.get("on_change") and candidate.get("score", 0) > 0


def _person_match(person, entry):
    """True when person (a name or an email) is entry, or one of its
    aliases."""
    from .maintainers import person_keys
    wanted = set(person_keys([person], [person]))
    aliases = entry.get("aliases") or {}
    have = set(person_keys(
        [entry.get("name")] + list(aliases.get("names") or []),
        [entry.get("email")] + list(aliases.get("emails") or [])))
    return bool(wanted & have)


def _weigh_one(entry, client, asked, guess_gatekeeper, maintainers):
    """Load (with a client) and hold for one person outside the list."""
    from . import reviewer_load
    if client is not None:
        reviewer_load.add_gerrit_load(client, [entry])
    reviewer_load.balance([entry], asked, guess_gatekeeper=guess_gatekeeper,
                          maintainers=maintainers)


def person_report(people, balanced, ranked_all, excluded, limit, weigh):
    """One record per --person: where they stand and their hold.  balanced
    is the weighed pool in final order, before the --limit cut; weigh, when
    holds are read (--load or --asked), weighs someone outside that pool."""
    out = []
    for person in people:
        record = {"person": person}
        found = next((c for c in balanced if _person_match(person, c)), None)
        if found is not None:
            rank = balanced.index(found) + 1
            record.update(name=found.get("name"), email=found.get("email"),
                          where="listed" if not limit or rank <= limit
                          else "cut by --limit", rank=rank)
        else:
            gone = next((e for e in excluded if _person_match(person, e)),
                        None)
            if gone is not None:
                record.update(name=gone.get("name"), email=gone.get("email"),
                              where="excluded: " + str(gone.get("reason")))
                out.append(record)
                continue
            known = next((c for c in ranked_all if _person_match(person, c)),
                         None)
            if known is not None:
                found = dict(known)
                record["where"] = "below the weighed pool"
            else:
                found = {"name": "" if "@" in person else person,
                         "email": person if "@" in person else "",
                         "score": 0, "files": []}
                record["where"] = "no history on these files"
            if weigh:
                weigh(found)
            record.update(name=found.get("name"), email=found.get("email"))
        for key in ("score", "on_change", "account_id", "load", "asked",
                    "balanced"):
            if found.get(key) is not None:
                record[key] = found[key]
        if weigh:
            record["hold"] = found.get("hold") or None
        else:
            record["hold"] = "unknown: give --load or --asked to read holds"
        out.append(record)
    return out


def parent_dirs(paths, limit=3):
    """The directories holding ``paths``, for a wider search: at least two
    levels deep (lustre/quota, not lustre), and not lustre/tests, whose
    history is everyone's."""
    dirs = []
    for path in paths:
        parent = path.rstrip("/").rpartition("/")[0]
        if "/" in parent and parent != "lustre/tests" and parent not in dirs:
            dirs.append(parent)
    return dirs[:limit]


def cmd_reviewer_candidates(args):
    """Rank reviewer candidates for a change's files from git history."""
    command = "reviewer-candidates"
    pretty = getattr(args, "pretty", False)
    try:
        paths = list(getattr(args, "paths", None) or [])
        if not args.url and not paths:
            raise ValueError("Give a change, or files with --path")
        if args.months <= 0:
            raise ValueError("--months must be positive")
        repo = args.repo or "."
        check = subprocess.run(["git", "-C", repo, "rev-parse", "--verify",
                                "--quiet", f"{args.ref}^{{commit}}"],
                               capture_output=True, text=True)
        if check.returncode != 0:
            raise ValueError(f"{repo} is not a git checkout with ref "
                             f"{args.ref}; point --repo at a lustre-release "
                             "checkout")

        if getattr(args, "fixes", False) and not args.url:
            raise ValueError("--fixes reads the change's commit message; "
                             "give a change")
        data = {}
        message = ""
        exclude = [(e, e, "excluded") for e in (args.exclude or [])]
        on_change = []
        client = None
        if args.url:
            cli = _cli()
            _base, change_number = cli.GerritCommentsClient.parse_gerrit_url(args.url)
            client = cli.GerritCommentsClient()
            files, more_exclude, on_change, summary, message = change_context(
                client, change_number)
            data.update(summary)
            exclude += more_exclude
            if not paths:
                paths = files
        if not paths:
            raise ValueError("The change touches no files; name some "
                             "with --path")

        load = getattr(args, "load", False)
        asked_path = getattr(args, "asked", None)
        balancing = bool(load or asked_path)
        # Balancing puts held people last, so weigh a wider pool than the
        # limit; otherwise held people near the top by score fill the list
        # and push out people who could be asked.  0: no cut.
        pool = args.limit * BALANCE_POOL if balancing else args.limit
        domains = getattr(args, "email_domain", None)
        if domains:
            from . import reviewer_load
            domains = reviewer_load.normalize_domains(domains)
            if client is None:
                client = _cli().GerritCommentsClient()
        accounts = {}
        gatekeepers = [(g, g) for g in (getattr(args, "gatekeeper", None) or [])]
        fixes = []
        if getattr(args, "fixes", False):
            data["fixes"] = fixes_authors(repo, message)
            fixes = [(f["name"], f["email"]) for f in data["fixes"]
                     if f["found"]]
        marked = []
        if args.url:
            # A port names its master change in a Lustre-change: trailer;
            # without one, Gerrit is not searched.
            from .reviewer_ports import port_context, port_marks
            master, ports = port_context(client, message, change_number)
            if master is not None:
                data["master_change"] = master
                data["ports"] = ports
                marked = port_marks(master, ports, {
                    g.lower() for g in getattr(args, "gatekeeper", None) or []})

        def ranked(months, may_widen):
            """(commits, candidates, excluded, unchecked) for the window.
            With --email-domain, the filter reads accounts in rank order
            until the pool is full and, when the window may still widen,
            WIDEN_BELOW people not on the change are kept."""
            commits = git_history(repo, args.ref, paths, months)
            candidates, excluded = rank_candidates(commits, exclude, on_change,
                                                   fixes, gatekeepers, marked)
            if not domains:
                return commits, candidates, excluded, 0

            def done(kept):
                if pool <= 0 or len(kept) < pool:
                    return False
                free = sum(1 for c in kept if _free(c))
                return not may_widen or free >= WIDEN_BELOW
            kept, dropped, unchecked = reviewer_load.filter_by_domain(
                client, candidates, domains, done, accounts)
            excluded = excluded + dropped
            drop_owner(kept, excluded, owner_id)
            return commits, kept, excluded, unchecked

        owner_id = (data.get("owner") or {}).get("account_id")
        months = args.months
        widen_to = getattr(args, "widen_to", 36) or 0
        commits, candidates, excluded, unchecked = ranked(
            months, widen_to > months)
        free = [c for c in candidates if _free(c)]
        if len(free) < WIDEN_BELOW and widen_to > months:
            data["widened_from"] = months
            months = widen_to
            commits, candidates, excluded, unchecked = ranked(months, False)
        # Read before balancing: a listed maintainer is not held as the
        # gatekeeper.  That is all it changes in the ranking.
        from .maintainers import change_maintainers, mark_maintainers
        source, maintainers = change_maintainers(repo, args.ref, paths)
        order = "score"
        if balancing:
            from . import reviewer_load
            asked = reviewer_load.read_asked(asked_path) if asked_path else None
            if load and client is None:
                client = _cli().GerritCommentsClient()
            order = "balanced"
            if asked is not None:
                data["asked_by"] = asked.get("by")
                data["asked_generated_at"] = asked.get("generated_at")

        def balanced(found):
            """The pool of ``found``, weighed, held people last."""
            weighed = found[:pool] if pool > 0 else list(found)
            if load:
                reviewer_load.add_gerrit_load(client, weighed)
                drop_owner(found, excluded, owner_id)
                drop_owner(weighed, [], owner_id)
            return reviewer_load.balance(
                weighed, asked, guess_gatekeeper=not gatekeepers,
                maintainers=maintainers)

        ranked_all = candidates
        if balancing:
            candidates = balanced(ranked_all)
            if widen_to > months and not any(
                    _free(c) and not c.get("hold") for c in candidates):
                # fb-16900f4da3f1, fb-e5ea83657960: enough people in the
                # window, but every one held, so nobody could be asked.
                data["widened_from"] = months
                months = widen_to
                commits, ranked_all, excluded, unchecked = ranked(months, False)
                candidates = balanced(ranked_all)
        elif pool > 0:
            candidates = candidates[:pool]
        # fb-e751a4940cb0: at --ref HEAD the change's own commit is in
        # the log, and a file it adds looked as if it had history.
        own = change_id(message)
        known = {f for c in commits if not own or c["change_id"] != own
                 for f in c["files"]}
        total = len(ranked_all)
        if domains:
            data["email_domains"] = domains
            data["domain_unchecked"] = unchecked
        people = getattr(args, "person", None) or []
        if people:
            # fb-0db49db0e879: a named series reviewer who never touched
            # these files was in no list, so his hold could not be read.
            people = person_report(
                people, candidates, ranked_all, excluded, args.limit,
                balancing and (lambda entry: _weigh_one(
                    entry, client if load else None, asked,
                    not gatekeepers, maintainers)))
        if args.limit > 0:
            if balancing:
                # fb-704a1fad3491, fb-3affa57c47a6: the cut dropped held
                # people silently, and runs went looking for them.
                data["held_omitted"] = [
                    {"name": c.get("name"), "email": c.get("email"),
                     "hold": c["hold"],
                     **({"inactive": True} if c.get("inactive") else {})}
                    for c in candidates[args.limit:] if c.get("hold")]
            candidates = candidates[:args.limit]
        ids, counts = review_counts(repo, args.ref)
        mark_senior(candidates, ids, counts)
        if args.brief:
            for entry in candidates + excluded:
                entry["files"] = [f["path"] for f in entry["files"]]
        data.update({
            "repo": repo,
            "ref": args.ref,
            "window_months": months,
            "commits_examined": len(commits),
            "paths": paths,
            "paths_without_history": [p for p in paths if p not in known
                                      and not any(k.startswith(p.rstrip("/") + "/")
                                                  for k in known)],
            "order": order,
            "order_rule": ORDER_RULES[order],
            "candidates": candidates,
            "eligible": [c["name"] for c in candidates
                         if not c.get("hold") and not c.get("on_change")],
            "count": len(candidates),
            "total_candidates": total,
            "excluded": excluded,
        })
        # fb-019d54d2436c: the LFSCK maintainer get_maintainer.pl names
        # first was not ranked.  MAINTAINERS is stale (Patrick,
        # 2026-11-12): beside the ranking only, never in it.
        data["maintainers_file"] = source
        data["maintainers"] = mark_maintainers(
            maintainers, candidates, excluded, on_change,
            data.get("held_omitted") or [])
        hint = None
        # fb-6964b228fe50: the one eligible person had no Gerrit account and
        # everyone else was held; the run searched the directory itself.
        askable = [c for c in candidates
                   if not c.get("hold") and not c.get("on_change")
                   and c.get("load_error") != NO_ACCOUNT]
        if not askable:
            # fb-e751a4940cb0, fb-c7ec6fc880f6: a change that only adds
            # files (a new test) has no history to rank.
            parents = parent_dirs(paths)
            hint = (("No eligible reviewer in the history of these files"
                     if not data["eligible"] else
                     "Every eligible reviewer in the history of these files "
                     "has no Gerrit account that could be found")
                    + (" (paths_without_history has the files with none)"
                       if data["paths_without_history"] else "")
                    + ". Retry with --path on the code the change exercises "
                    "(for a new test, the source it drives)"
                    + (", on the directory ("
                       + " ".join(f"--path {d}" for d in parents) + ")"
                       if parents else "")
                    + ", or widen --months.")
        if getattr(args, "summary", False):
            data = summary_data(data, on_change)
        elif getattr(args, "table", False):
            data = table_data(data, on_change)
        elif getattr(args, "compact", False):
            data = compact_data(data, on_change)
        if hint:
            data["hint"] = hint
        if people:
            data["people"] = people
        output_success(data, command, pretty)
        sys.exit(ExitCode.SUCCESS)
    except ValueError as e:
        sys.exit(output_error(ErrorCode.INVALID_INPUT, str(e), command, pretty))
    except Exception as e:
        sys.exit(output_error(error_code_for(e), str(e), command, pretty))
