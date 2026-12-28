"""Weigh reviewer candidates by how much review they already carry.

reviewer-candidates ranks by who knows the files, so the same few experts
came top for every change in an area, and a bot adding reviewers asked
them again and again: over six weeks four people took a third of its
asks, one with 23 of them still unanswered, while others were asked a
dozen times and never answered one.  This module adds what the history
of the files cannot say:

- Gerrit's load: recent open changes waiting on the person's vote against
  the votes they cast lately, a queue against a rate.
- The caller's own asks (--asked FILE): how many are still waiting on the
  person, how many came lately, and how often they were answered.

Expertise stays the first thing; the weights only reorder people who
know the code, and a hold marks someone not to ask now.
"""

import json
import math
from datetime import UTC, datetime

from ..parallel import WORKERS, parallel_map
from .reviewer_candidates import normalize_name, prefer_key

# Gerrit-wide load is read over changes updated in this many days.
LOAD_DAYS = 30
# Gerrit's page cap here; a count that reaches it is at least this.
LOAD_COUNT_CAP = 500

# How many of the caller's asks someone can carry: about three days of the
# Code-Review votes they cast, and never less than CAPACITY_MIN.  People who
# review the most are asked the most; this only keeps them from being buried.
CAPACITY_DAYS = 3
CAPACITY_MIN = 3
# Held when this many asks wait on them, or a week of their votes if more.
HOLD_PENDING = 6
HOLD_PENDING_DAYS = 7
# Asked at least this many times and answered none, and fewer than this many
# votes on Gerrit in the window: they seldom review, for us or anyone.
HOLD_UNANSWERED_ASKS = 4
HOLD_UNANSWERED_REVIEWED = 20
# Someone who seldom reviews still gets an ask now and then: held only this
# long after the last one, and past it their queue and answers weigh
# SELDOM_FACTOR, so they come round in turn.  Exactly that, not at least: with
# no votes and nothing waiting the queue reads 1.0, as if they were the
# freest reviewer of all, and put people who never review above those who do.
SELDOM_COOLDOWN_DAYS = 14
SELDOM_FACTOR = 0.5
# No Code-Review vote on Gerrit in this many days: not asked at all (Andreas,
# 2026-11-11: people who left were still added every fortnight).  Unless they
# own changes created in the window: then a newcomer, who may be one of a
# change's reviewers beside a senior one (the caller's rule).
ACTIVE_DAYS = 90
# A Reviewed-by on this share of the commits, and at least this many, is the
# gatekeeper who lands them, not an expert in these files.
GATEKEEPER_SHARE = 0.8
GATEKEEPER_REVIEWS = 10


class AskedError(ValueError):
    pass


def resolve_account(client, candidate):
    """The candidate's Gerrit account id, or None: by each email the
    history has for them, then by an exact name with one match."""
    account = find_account(client, candidate)
    return account["_account_id"] if account else None


def add_as(account, candidate):
    """How to name the candidate to Gerrit when the history's email is not
    the account's: its registered email, else its username (fb-eda7093d591d:
    bzzz@whamcloud.com resolves to account 119, but add-reviewer and
    find-user know only azhuravlev@thelustrecollective.com).  None when
    the listed email is already the account's, or nothing better is known."""
    email, user = account.get("email"), account.get("username")
    listed = (candidate.get("email") or "").lower()
    if email and email.lower() != listed:
        return email
    if not email and user:
        return user
    return None


def find_account(client, candidate):
    """The candidate's Gerrit account record, or None (see resolve_account)."""
    emails = list(dict.fromkeys(
        [candidate.get("email") or ""]
        + list((candidate.get("aliases") or {}).get("emails") or [])))
    for email in emails:
        if "@" not in email:
            continue
        found = client.search_accounts(email=email, limit=2) or []
        if len(found) == 1 and found[0].get("_account_id"):
            return found[0]
    name = candidate.get("name") or ""
    if name:
        found = client.search_accounts(name=f'"{name}"', limit=5) or []
        exact = [a for a in found
                 if normalize_name(a.get("name", "")) == normalize_name(name)]
        if len(exact) == 1 and exact[0].get("_account_id"):
            return exact[0]
        # An account named with the parts run together, in either order (Di
        # Wang: "wangdi", fb-41c4fdb656de).
        parts = normalize_name(name).split()
        joined = {"".join(parts), "".join(reversed(parts))}
        run_on = [a for a in found
                  if normalize_name(a.get("name", "")) in joined]
        if (not exact and len(parts) > 1 and len(run_on) == 1
                and run_on[0].get("_account_id")):
            return run_on[0]
    # Last, by the username an old history email suggests (its local part):
    # an @whamcloud.com address often survives as the Gerrit username though
    # the registered email has moved on (Alex Zhuravlev: bzzz@whamcloud.com ->
    # username bzzz, now azhuravlev@thelustrecollective.com).  username: is an
    # exact match in Gerrit, so a single hit is unambiguous.
    for email in emails:
        local = email.split("@", 1)[0] if "@" in email else ""
        if not local:
            continue
        found = client.search_accounts(username=local, limit=2) or []
        if len(found) == 1 and found[0].get("_account_id"):
            return found[0]
    return None


def _count(client, query):
    found = client.search_all(query, max_results=LOAD_COUNT_CAP,
                              page_size=LOAD_COUNT_CAP,
                              options=["SKIP_DIFFSTAT"])
    return len(found)


def account_load(client, account_id, days=LOAD_DAYS):
    """{waiting, reviewed} over changes updated in the window: open
    changes they review, not their own, with no vote of theirs; and
    changes carrying a Code-Review vote of theirs."""
    who = int(account_id)
    age = f"-age:{days}d"
    waiting = _count(client, (
        f"reviewer:{who} status:open -owner:{who} -is:wip {age} "
        f"-label:Code-Review=ANY,user={who}"))
    reviewed = _count(client, f"label:Code-Review=ANY,user={who} {age}")
    load = {"window_days": days, "waiting": waiting, "reviewed": reviewed}
    if reviewed == 0:
        load.update(activity(client, who))
    if LOAD_COUNT_CAP in (waiting, reviewed):
        load["capped_at"] = LOAD_COUNT_CAP
    return load


def activity(client, who, days=ACTIVE_DAYS, now=None):
    """{active_days, reviewed_active, owned_new} for someone with no vote in
    the load window: their Code-Review votes over the longer window, and if
    none, how many changes of theirs were created in it (not old ones
    someone else refreshed)."""
    out = {"active_days": days,
           "reviewed_active": _count(
               client, f"label:Code-Review=ANY,user={who} -age:{days}d")}
    if out["reviewed_active"] == 0:
        now = now or datetime.now(UTC)
        owned = client.search_all(f"owner:{who} -age:{days}d",
                                  max_results=LOAD_COUNT_CAP,
                                  page_size=LOAD_COUNT_CAP,
                                  options=["SKIP_DIFFSTAT"]) or []
        def age(change):  # Gerrit writes "2026-11-01 12:34:56.000000000"
            stamp = str(change.get("created") or "")[:19].replace(" ", "T")
            return _days_since(stamp + "Z", now)
        out["owned_new"] = sum(1 for change in owned
                               if (a := age(change)) is not None and a <= days)
    return out


def normalize_domains(domains):
    """Lowercase domains, a leading @ dropped; ValueError for an empty or
    malformed one."""
    out = []
    for domain in domains:
        d = (domain or "").strip().lower().removeprefix("@")
        if not d or "@" in d or any(c.isspace() for c in d):
            raise ValueError(f"--email-domain: not a domain: {domain!r}")
        out.append(d)
    return list(dict.fromkeys(out))


def email_domain(email):
    """The part after @, lowercased, or None."""
    if not email or "@" not in email:
        return None
    return email.rsplit("@", 1)[1].strip().lower() or None


def filter_by_domain(client, candidates, domains, done, cache):
    """(kept, dropped, unchecked): walk candidates in rank order and keep
    those whose Gerrit account's preferred email is in one of domains.

    Accounts are read in batches until done(kept) is true, so not every
    person in the history is looked up; unchecked counts the ones left.
    A kept candidate gets account_id (and add_as); a dropped one gets
    reason no_account or domain, and account_email.  A failed lookup
    raises: a filter must not let a person through on an error.
    cache maps (name, email) to the account record (or None) across calls.
    """
    def lookup(candidate):
        key = (candidate.get("name"), candidate.get("email"))
        if key not in cache:
            cache[key] = find_account(client, candidate)
        return cache[key]

    kept, dropped, i = [], [], 0
    while i < len(candidates) and not done(kept):
        batch = candidates[i:i + WORKERS]
        i += len(batch)
        for candidate, record in zip(batch, parallel_map(lookup, batch)):
            if not record or record.get("_account_id") is None:
                dropped.append(dict(candidate, reason="no_account"))
                continue
            email = record.get("email")
            if email_domain(email) not in domains:
                dropped.append(dict(candidate, reason="domain",
                                    account_email=email))
                continue
            candidate["account_id"] = record["_account_id"]
            if name := add_as(record, candidate):
                candidate["add_as"] = name
            kept.append(candidate)
    return kept, dropped, len(candidates) - i


def add_gerrit_load(client, candidates):
    """Set account_id and load on each candidate; a failure leaves that
    candidate's load null with load_error, and the rest go on.  A
    candidate that already has an account_id (--email-domain read it)
    is not looked up again."""
    def one(candidate):
        try:
            if candidate.get("account_id") is not None:
                record = {"_account_id": candidate["account_id"]}
            else:
                record = find_account(client, candidate)
            account = record["_account_id"] if record else None
            candidate["account_id"] = account
            if record and "add_as" not in candidate and (
                    name := add_as(record, candidate)):
                candidate["add_as"] = name
            candidate["load"] = (account_load(client, account)
                                 if account is not None else None)
            if account is None:
                candidate["load_error"] = "no unambiguous Gerrit account"
        except Exception as e:  # one person's lookup must not sink the list
            candidate.setdefault("account_id", None)
            candidate["load"] = None
            candidate["load_error"] = str(e)[:200]

    parallel_map(one, candidates)


def read_asked(path):
    """The asks file: {"by": ..., "people": [{account_id, name, email,
    asked, answered, pending, asked_14d, last_asked, ...}]}."""
    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
    except (OSError, ValueError) as e:
        raise AskedError(f"cannot read --asked {path}: {e}") from e
    people = data.get("people") if isinstance(data, dict) else None
    if not isinstance(people, list):
        raise AskedError(f"--asked {path} has no people list")
    return data


def _asked_index(people):
    index = {}
    for person in people:
        if not isinstance(person, dict):
            continue
        if person.get("account_id") is not None:
            index.setdefault(("a", int(person["account_id"])), person)
        for email in [person.get("email")] + list(person.get("emails") or []):
            if email:
                index.setdefault(("e", email.strip().lower()), person)
        if person.get("name"):
            index.setdefault(("n", normalize_name(person["name"])), person)
    return index


def match_asked(candidate, index):
    """The candidate's asks record: by account, then email, then name."""
    if candidate.get("account_id") is not None:
        found = index.get(("a", int(candidate["account_id"])))
        if found:
            return found
    emails = [candidate.get("email")] + list(
        (candidate.get("aliases") or {}).get("emails") or [])
    for email in emails:
        if email and ("e", email.lower()) in index:
            return index[("e", email.lower())]
    names = [candidate.get("name")] + list(
        (candidate.get("aliases") or {}).get("names") or [])
    for name in names:
        if name and ("n", normalize_name(name)) in index:
            return index[("n", normalize_name(name))]
    return None


def _days_since(stamp, now):
    try:
        then = datetime.strptime(str(stamp), "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=UTC)
    except ValueError:
        return None
    return (now - then).total_seconds() / 86400


def weigh(candidate, now=None, guess_gatekeeper=True, maintainer=False):
    """(balanced, factors, holds) for one candidate.

    balanced = sqrt(score) x queue x asks x answers.  The square root
    keeps a big expertise gap decisive while letting load decide among
    people who all know the code.
    """
    now = now or datetime.now(UTC)
    factors = {}
    holds = []
    seldom = None
    balanced = math.sqrt(max(0, candidate.get("score") or 0))
    # A named gatekeeper is held whatever their share; naming any turns the
    # share guess off.  A maintainer of these files is not held for them.
    if maintainer:
        pass
    elif candidate.get("gatekeeper"):
        holds.append("named as the gatekeeper who lands the commits")
    elif (guess_gatekeeper
            and (candidate.get("review_share") or 0) >= GATEKEEPER_SHARE
            and (candidate.get("reviewed") or 0) >= GATEKEEPER_REVIEWS):
        holds.append("on nearly every commit: the gatekeeper who lands them")
    load = candidate.get("load")
    reviewed = None
    # An ask on another port of this change is the same review as this
    # one: that port is not counted as more work waiting on them.
    same = int(candidate.get("port_waiting") or 0)
    if load:
        waiting, reviewed = max(0, load["waiting"] - same), load["reviewed"]
        factors["queue"] = round((reviewed + 1) / (reviewed + 1 + waiting), 2)
        if reviewed == 0:
            seldom = f"no Code-Review vote on Gerrit in {load['window_days']} days"
        if load.get("reviewed_active") == 0:
            days = load.get("active_days", ACTIVE_DAYS)
            if load.get("owned_new"):
                candidate["newcomer"] = True
            else:
                candidate["inactive"] = True
                holds.append(f"inactive: no Code-Review vote on Gerrit in "
                             f"{days} days and no change of their own")
    asked = candidate.get("asked")
    if asked:
        pending = max(0, int(asked.get("pending") or 0) - same)
        recent = int(asked.get("asked_14d") or 0)
        total = int(asked.get("asked") or 0)
        answered = int(asked.get("answered") or 0)
        rate = (reviewed or 0) / load["window_days"] if load else 0
        capacity = max(CAPACITY_MIN, rate * CAPACITY_DAYS)
        factors["asks"] = round(1 / (1 + (pending + recent / 2) / capacity), 2)
        factors["answers"] = round(min(1.0, 2 * (answered + 1) / (total + 2)), 2)
        candidate["hold_at"] = math.ceil(max(HOLD_PENDING, rate * HOLD_PENDING_DAYS))
        if pending >= max(HOLD_PENDING, rate * HOLD_PENDING_DAYS):
            holds.append(f"{pending} asks already waiting on them")
        if (total >= HOLD_UNANSWERED_ASKS and answered == 0
                and (reviewed is None or reviewed < HOLD_UNANSWERED_REVIEWED)):
            seldom = f"asked {total} times, answered none"
    if seldom:
        since = _days_since((asked or {}).get("last_asked"), now)
        if since is not None and since < SELDOM_COOLDOWN_DAYS:
            holds.append(f"{seldom}; last asked {since:.0f} days ago")
        else:
            for name in ("queue", "answers"):
                if name in factors:
                    factors[name] = SELDOM_FACTOR
    for value in factors.values():
        balanced *= value
    return round(balanced, 2), factors, holds


def balance(candidates, asked=None, now=None, guess_gatekeeper=True,
            maintainers=()):
    """Attach asked, balanced, factors and hold to each candidate and
    return them in balanced order, held ones last and the marked people
    (PREFER: other ports' reviewers, master change people, fixes authors)
    first among the rest.  maintainers (from MAINTAINERS, for the change's
    files) are never held as the gatekeeper; the list only releases that
    hold."""
    from .maintainers import person_keys
    index = _asked_index((asked or {}).get("people") or [])
    listed = {k for m in maintainers
              for k in person_keys([m["name"]], [m["email"]])}
    for candidate in candidates:
        if asked is not None:
            record = match_asked(candidate, index)
            candidate["asked"] = ({k: record.get(k) for k in (
                "asked", "answered", "pending", "asked_14d", "last_asked",
                "median_answer_days") if k in record} if record else None)
        balanced, factors, holds = weigh(
            candidate, now, guess_gatekeeper,
            bool(listed & set(person_keys(
                [candidate.get("name")]
                + list((candidate.get("aliases") or {}).get("names") or []),
                [candidate.get("email")]
                + list((candidate.get("aliases") or {}).get("emails") or [])))))
        candidate["balanced"] = balanced
        candidate["factors"] = factors
        candidate["hold"] = holds or None
    # A marked person leads the people with no hold; a hold still holds.
    return sorted(candidates, key=lambda c: (bool(c["hold"]),
                                             *prefer_key(c),
                                             -c["balanced"],
                                             -(c.get("score") or 0),
                                             c.get("name") or ""))
