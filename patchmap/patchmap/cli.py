"""patchmap: which agent session owns which patch, branch and worktree.

The map is ~/.claude/patchmap.yaml (PATCHMAP_FILE overrides): a YAML
list with one flow mapping per line, one line per patch.  Every string is
written JSON-quoted (valid YAML), so it parses without PyYAML and survives
colons and '#' in descriptions.  Write it only through this script, which
takes a lock so concurrent sessions do not clobber each other.

  patchmap set --dir ~/src/x.wt/LU-123-foo --ticket LU-123 --desc "foo fix" \\
               --state "local, unpushed"
  patchmap set --patch 71234 --state "PS2 in CI"   # row found by patch...
  patchmap set --dir ~/src/x.wt/LU-123-foo --patch 71234   # ...or by dir
      # a dir or branch that matches several rows is refused, not guessed
  patchmap show [--mine | --session ID | --stale] [--json] [--local]
  patchmap list ...         # the same as show
  patchmap get KEY [--local]   # KEY: patch number, dir, or branch
  patchmap rm KEY
  patchmap title            # this session's name, as show prints it

A patch is a change number on the default tracker, <tracker>:N on another
one, owner/repo#N for a GitHub PR, or "new" before it has one.
~/.config/patchmap.toml (PATCHMAP_CONFIG moves it) gives each tracker and
ticket prefix a URL template, which show prints:

  [trackers]
  default = "https://review.whamcloud.com/{n}"
  gerrithub = "https://review.gerrithub.io/{n}"
  github = "https://github.com/{repo}/pull/{n}"
  [tickets]
  "LU-" = "https://jira.whamcloud.com/browse/{id}"

Each host keeps its own map, written only by sessions on that host.  A
host that lists others under [remotes] reads their maps over ssh, read
only, so show and get there cover every host; a host that cannot reach
one warns and shows the rest:

  [remotes]
  sookie = "sookie"            # name = ssh destination, or a table:
  # sookie = { ssh = "sookie.example.com", map = "~/.claude/patchmap.yaml" }

set and rm refuse a row another host's map holds.  --on HOST runs the
command on HOST over ssh, for a host allowed to log in there.  A session
working on another host's worktree may still record it here with --host.
PATCHMAP_REMOTE=HOST is the old opt-in other way round: every command runs
on HOST, the map's host, as if from this one.

A row whose state starts with "landed", "merged" or "abandoned" is closed:
set stamps it with a `closed` time, and it is dropped from the map seven
days later (PATCHMAP_RETAIN_DAYS), so a session marks a finished patch
rather than removing its row, and show still lists it until then.
"""

import argparse
import datetime
import fcntl
import getpass
import glob
import json
import os
import re
import shlex
import socket
import subprocess
import sys
import tomllib

MAP = os.path.expanduser(os.environ.get("PATCHMAP_FILE", "~/.claude/patchmap.yaml"))
FIELDS = [
    "patch",
    "ticket",
    "desc",
    "branch",
    "dir",
    "host",
    "session",
    "app",
    "title",
    "state",
    "closed",
    "updated",
    "updated_by",
]
# A state that starts with one of these closes the row.
CLOSED_STATE = re.compile(r"\s*(landed|merged|abandoned)\b", re.IGNORECASE)
TIME_FORMAT = "%Y-%m-%d %H:%M"
HEADER = "# patchmap.yaml: one line per patch; write it with `patchmap set`, read with `patchmap show`.\n"
HOME = os.path.expanduser("~")
# The map's name before patchmap moved here; the first run renames it.
OLD_MAP = os.path.expanduser("~/.claude/patch-sessions.yaml")


def tilde(path):
    path = os.path.abspath(os.path.expanduser(path))
    if path == HOME or path.startswith(HOME + "/"):
        return "~" + path[len(HOME) :]
    return path


def short_host():
    return socket.gethostname().split(".")[0]


def scalar(value):
    if value is None:
        return "null"
    if isinstance(value, int):
        return str(value)
    return json.dumps(value, ensure_ascii=False)


def dump_row(row):
    parts = [f"{k}: {scalar(row[k])}" for k in FIELDS if row.get(k) is not None]
    parts += [f"{k}: {scalar(v)}" for k, v in row.items() if k not in FIELDS and v is not None]
    return "- {" + ", ".join(parts) + "}\n"


def parse_row(line):
    """Parse '- {k: v, ...}' as written by dump_row (JSON scalars)."""
    body = line.strip()
    if not (body.startswith("- {") and body.endswith("}")):
        raise ValueError(f"not a patchmap row: {line.strip()!r}")
    text, out, i = body[3:-1], [], 0
    # Quote the bare keys, leaving JSON strings untouched, then json.loads.
    key_start = True
    while i < len(text):
        c = text[i]
        if c == '"':
            j = i + 1
            while text[j] != '"':
                j += 2 if text[j] == "\\" else 1
            out.append(text[i : j + 1])
            i = j + 1
            key_start = False
        elif key_start and not c.isspace():
            j = text.index(":", i)
            out.append(json.dumps(text[i:j].strip()) + ":")
            i = j + 1
            key_start = False
        else:
            if c == ",":
                key_start = True
            out.append(c)
            i += 1
    return json.loads("{" + "".join(out) + "}")


def retain_days():
    try:
        return float(os.environ.get("PATCHMAP_RETAIN_DAYS", "7"))
    except ValueError:
        return 7.0


def is_closed(row):
    return bool(CLOSED_STATE.match(str(row.get("state") or "")))


def expired(row, now=None):
    """Whether a closed row has been kept its retention period.  A row closed
    before the closed stamp existed counts from its last update."""
    if not is_closed(row):
        return False
    when = row.get("closed") or row.get("updated")
    try:
        closed = datetime.datetime.strptime(str(when), TIME_FORMAT)
    except ValueError:
        return False
    now = now or datetime.datetime.now()
    return now - closed > datetime.timedelta(days=retain_days())


def load(path=None):
    """This map's rows, less closed ones past retention, which the next
    save then leaves out of the file."""
    path = path or MAP
    rows = []
    if os.path.exists(path):
        with open(path) as f:
            for n, line in enumerate(f, 1):
                if line.strip() and not line.lstrip().startswith("#"):
                    try:
                        row = parse_row(line)
                    except (ValueError, json.JSONDecodeError) as e:
                        sys.exit(f"patchmap: {path}:{n}: {e}")
                    # "lu" was the ticket's field before tickets were any tracker's
                    if "lu" in row:
                        row.setdefault("ticket", row.pop("lu"))
                    if not expired(row):
                        rows.append(row)
    return rows


def save(rows, path=None):
    path = path or MAP
    rows.sort(key=lambda r: (not isinstance(r.get("patch"), int), str(r.get("patch")), r.get("dir") or ""))
    tmp = f"{path}.tmp.{os.getpid()}"
    with open(tmp, "w") as f:
        f.write(HEADER)
        f.writelines(dump_row(r) for r in rows)
    os.replace(tmp, path)


class Locked:
    def __enter__(self):
        os.makedirs(os.path.dirname(MAP), exist_ok=True)
        self.fd = open(MAP + ".lock", "a")
        fcntl.flock(self.fd, fcntl.LOCK_EX)
        return self

    def __exit__(self, *exc):
        self.fd.close()


def migrate():
    """Rename the map from its old name, under the old name's lock.

    The old name stays as a symlink to the new one for a while, for
    sessions that read the file by its old name.  Remove it once none do.
    """
    if os.environ.get("PATCHMAP_FILE") or os.path.islink(OLD_MAP) or not os.path.exists(OLD_MAP):
        return
    if os.path.exists(MAP):
        return
    with open(OLD_MAP + ".lock", "a") as fd:
        fcntl.flock(fd, fcntl.LOCK_EX)
        if os.path.islink(OLD_MAP) or not os.path.exists(OLD_MAP) or os.path.exists(MAP):
            return
        os.rename(OLD_MAP, MAP)
        os.symlink(os.path.basename(MAP), OLD_MAP)
        print(f"patchmap: moved {tilde(OLD_MAP)} to {tilde(MAP)}", file=sys.stderr)


def as_patch(value):
    if value is None:
        return None
    return int(value) if str(value).isdigit() else str(value)


def matches(row, key):
    # "new" is the placeholder of every unpushed row, never a key
    if key is None or key == "new":
        return False
    if str(key).isdigit():
        return row.get("patch") == int(key)
    return key in (row.get("patch"), row.get("branch"), row.get("dir")) or (
        key.startswith(("~", "/", ".")) and row.get("dir") == tilde(key)
    )


def find(rows, *keys):
    for key in keys:
        for row in rows:
            if matches(row, key):
                return row
    return None


class Ambiguous(Exception):
    """A key that names more than one row."""

    def __init__(self, key, rows):
        super().__init__(key)
        self.key = key
        self.rows = rows


def select(rows, patch, dir_, branch):
    """The one row set should update, or None for a new row.

    The keys are tried from the most to the least specific: the patch
    number, then the worktree, then the branch.  The first that matches
    decides, and must match exactly one row: many patches share a
    checkout (~/src/lustre-claude) and a branch name (master), so taking
    the first of several clobbered another session's row.  A branch
    match is ignored for a row in another directory than --dir names,
    and a dir or branch match for a row that already has another patch
    number than --patch: that is a new patch in the same checkout.
    Raises Ambiguous when the deciding key matches more than one row.
    """
    number = as_patch(patch) if patch and patch != "new" else None
    for key in (patch, dir_, branch):
        hits = [r for r in rows if matches(r, key)]
        if key is branch and dir_:
            hits = [r for r in hits if not r.get("dir") or r.get("dir") == dir_]
        if key is not patch and number is not None:
            hits = [r for r in hits if r.get("patch") in (None, "new", number)]
        if len(hits) > 1:
            raise Ambiguous(key, hits)
        if hits:
            return hits[0]
    return None


def ambiguous_exit(err):
    sys.exit(
        f"patchmap: {err.key} matches {len(err.rows)} rows, so nothing was changed; "
        "name the row by its patch number, or a --dir no other row has:\n"
        + "".join(dump_row(r) for r in err.rows)
    )


def git_branch(path):
    try:
        out = subprocess.run(
            ["git", "-C", os.path.expanduser(path), "rev-parse", "--abbrev-ref", "HEAD"],
            capture_output=True,
            text=True,
            timeout=10,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    branch = out.stdout.strip()
    return branch if out.returncode == 0 and branch != "HEAD" else None


def label(row):
    patch = row.get("patch") or "new"
    inner = " ".join(x for x in (row.get("ticket"), row.get("desc")) if x)
    return f'{patch} ("{inner}")' if inner else str(patch)


# ---- links ----


def config_path():
    xdg = os.environ.get("XDG_CONFIG_HOME") or os.path.expanduser("~/.config")
    return os.path.expanduser(os.environ.get("PATCHMAP_CONFIG") or os.path.join(xdg, "patchmap.toml"))


def load_config():
    path = config_path()
    try:
        with open(path, "rb") as f:
            conf = tomllib.load(f)
    except FileNotFoundError:
        return {}
    except (OSError, tomllib.TOMLDecodeError) as e:
        print(f"patchmap: ignoring {tilde(path)}: {e}", file=sys.stderr)
        return {}
    return {k: v for k, v in conf.items() if isinstance(v, dict)}


def _fill(template, **fields):
    try:
        return template.format(**fields)
    except (KeyError, IndexError, ValueError, AttributeError):
        return None


def patch_url(patch, conf):
    """The URL of a patch from the [trackers] templates, or None."""
    trackers = conf.get("trackers", {})
    if isinstance(patch, int):
        tracker, fields = "default", {"n": patch}
    elif isinstance(patch, str) and re.fullmatch(r"[\w.-]+/[\w.-]+#\d+", patch):
        repo, n = patch.split("#")
        tracker, fields = "github", {"repo": repo, "n": n}
    elif isinstance(patch, str) and re.fullmatch(r"[\w.-]+:\d+", patch):
        tracker, n = patch.split(":")
        fields = {"n": n}
    else:
        return None
    template = trackers.get(tracker)
    return _fill(template, **fields) if isinstance(template, str) else None


def ticket_url(ticket, conf):
    """The URL of a ticket from the longest matching [tickets] prefix, or None."""
    if not ticket:
        return None
    prefixes = [p for p, t in conf.get("tickets", {}).items() if isinstance(t, str) and ticket.startswith(p)]
    if not prefixes:
        return None
    return _fill(conf["tickets"][max(prefixes, key=len)], id=ticket)


# ---- other hosts' maps ----
#
# Each host keeps its own map, written only by sessions on that host.  A
# host whose config lists [remotes] reads their maps over ssh, read only,
# and shows them with its own:
#
#   [remotes]
#   sookie = "sookie"                  # host name = ssh destination
#   build = { ssh = "build.example.com", map = "~/.claude/patchmap.yaml" }
#
# Nothing is ever written to a remote map from here, except by running
# patchmap there with --on, which needs this host to log in to that one.

DEFAULT_MAP = "~/.claude/patchmap.yaml"


def remote_timeout():
    try:
        return max(1, int(os.environ.get("PATCHMAP_REMOTE_TIMEOUT", "5")))
    except ValueError:
        return 5


def remotes(conf):
    """{name: {"ssh": destination, "map": path}} from [remotes], less this host."""
    out = {}
    for name, spec in (conf.get("remotes") or {}).items():
        if name in (short_host(), socket.gethostname()):
            continue
        if isinstance(spec, str):
            spec = {"ssh": spec}
        if not isinstance(spec, dict):
            print(f"patchmap: ignoring [remotes] {name}: not a string or table", file=sys.stderr)
            continue
        out[name] = {"ssh": str(spec.get("ssh", name)), "map": str(spec.get("map", DEFAULT_MAP))}
    return out


def ssh_argv(dest, command):
    """ssh that never prompts and gives up quickly on a host that is down."""
    ssh = shlex.split(os.environ.get("PATCHMAP_SSH", "ssh"))
    return [*ssh, "-o", "BatchMode=yes", "-o", f"ConnectTimeout={remote_timeout()}", dest, command]


def remote_path(path):
    """A path for the far side's shell, with ~ left for it to expand."""
    if path == "~" or path.startswith("~/"):
        return "~" + (shlex.quote(path[1:]) if path != "~" else "")
    return shlex.quote(path)


def load_remote(name, spec):
    """A remote host's rows, each marked with the map it came from, or None
    (with a warning) when it cannot be read."""
    path = remote_path(spec["map"])
    argv = ssh_argv(spec["ssh"], f"if [ -e {path} ]; then cat -- {path}; fi")
    try:
        out = subprocess.run(argv, capture_output=True, text=True, timeout=remote_timeout() * 3)
    except (OSError, subprocess.TimeoutExpired) as e:
        print(f"patchmap: {name}'s map not read: {e}", file=sys.stderr)
        return None
    if out.returncode != 0:
        err = out.stderr.strip().splitlines()
        print(f"patchmap: {name}'s map not read: {err[-1] if err else f'ssh exit {out.returncode}'}", file=sys.stderr)
        return None
    rows = []
    for n, line in enumerate(out.stdout.splitlines(), 1):
        if line.strip() and not line.lstrip().startswith("#"):
            try:
                row = parse_row(line)
            except (ValueError, json.JSONDecodeError) as e:
                print(f"patchmap: {name}:{spec['map']}:{n}: skipped: {e}", file=sys.stderr)
                continue
            if "lu" in row:
                row.setdefault("ticket", row.pop("lu"))
            row.setdefault("host", name)
            row["map"] = name
            if not expired(row):
                rows.append(row)
    return rows


def same_patch(a, b):
    """Rows for one patch: the same change number, or the same worktree."""
    if a.get("patch") not in (None, "new") and a.get("patch") == b.get("patch"):
        return True
    return bool(a.get("dir")) and a.get("dir") == b.get("dir") and a.get("host") == b.get("host")


def load_all(conf, local_only=False):
    """This host's rows, then each remote's.  A remote's map is the word on
    its own host's rows: a row this map holds for that host (from before the
    maps were split, or `set --host`) gives way to the remote's row for the
    same patch."""
    rows = load()
    if local_only:
        return rows
    for name, spec in remotes(conf).items():
        theirs = load_remote(name, spec)
        if theirs is None:
            continue
        rows = [r for r in rows if not (r.get("host") == name and any(same_patch(r, t) for t in theirs))]
        rows += theirs
    return rows


def remote_row(conf, keys):
    """(host, row) of the first remote map with a row matching one of keys,
    or (None, None)."""
    keys = [k for k in keys if k is not None]
    for name, spec in remotes(conf).items() if keys else ():
        row = find(load_remote(name, spec) or [], *keys)
        if row:
            return name, row
    return None, None


# ---- session names ----
#
# A session's name comes from, in order:
#  1. the Claude desktop app's record of it (macOS), which holds the
#     sidebar title, its local_ id and the CLI session ids it has run under;
#  2. its Claude Code transcript, on any host: the last "custom-title"
#     record (a /rename, or the app's title), else the last "ai-title";
#  3. the title `set` stored in the row, for a session whose host is not
#     this one.

SESSIONS_GLOB = os.environ.get(
    "PATCHMAP_SESSIONS_GLOB", "~/Library/Application Support/Claude/claude-code-sessions/*/*/local_*.json"
)
# The tail is read first: the CLI writes the title records again and again,
# so the last few MB of even a long transcript hold one.
TAIL_BYTES = 4 << 20


def claude_dir():
    return os.path.expanduser(os.environ.get("CLAUDE_CONFIG_DIR", "~/.claude"))


def app_names():
    """Map CLI session uuid and local_ id to (title, archived)."""
    names = {}
    for path in glob.glob(os.path.expanduser(SESSIONS_GLOB)):
        try:
            with open(path) as f:
                rec = json.load(f)
        except (OSError, ValueError):
            continue
        entry = (rec.get("title") or rec.get("sessionId"), bool(rec.get("isArchived")))
        for sid in [rec.get("sessionId"), rec.get("cliSessionId"), *(rec.get("priorCliSessionIds") or [])]:
            if isinstance(sid, str):
                names[sid] = entry
    return names


def _titles_in(lines):
    custom = ai = None
    for line in lines:
        if b'"custom-title"' not in line and b'"ai-title"' not in line:
            continue
        try:
            rec = json.loads(line)
        except ValueError:
            continue  # the tail's first line is usually cut
        if rec.get("type") == "custom-title" and rec.get("customTitle"):
            custom = rec["customTitle"]
        elif rec.get("type") == "ai-title" and rec.get("aiTitle"):
            ai = rec["aiTitle"]
    return custom, ai


def transcript_title(path):
    """The name a transcript gives its session, or None."""
    try:
        with open(path, "rb") as f:
            size = f.seek(0, os.SEEK_END)
            f.seek(max(0, size - TAIL_BYTES))
            custom, ai = _titles_in(f.read().splitlines())
            if custom is None and size > TAIL_BYTES:
                f.seek(0)
                custom, ai_head = _titles_in(f)
                ai = ai or ai_head
    except OSError:
        return None
    return custom or ai


def transcript_path(sid):
    paths = glob.glob(os.path.join(glob.escape(claude_dir()), "projects", "*", glob.escape(sid) + ".jsonl"))
    return max(paths, key=os.path.getmtime) if paths else None


class SessionNames:
    """Session names on this host, looked up as rows ask for them."""

    def __init__(self):
        self.app = app_names()
        self.cache = {}

    def lookup(self, sid, app=None):
        """(title, archived) for a session, or (None, False)."""
        hit = self.app.get(sid) or self.app.get(app or "")
        if hit:
            return hit
        if not sid:
            return None, False
        if sid not in self.cache:
            path = transcript_path(sid)
            self.cache[sid] = transcript_title(path) if path else None
        return self.cache[sid], False

    def label(self, row):
        sid = str(row.get("session") or "")
        title, archived = self.lookup(sid, row.get("app"))
        title = title or row.get("title")
        if title is None:
            return sid[:8] or "-"
        return f'"{title}"' + (" [archived]" if archived else "") + (f" ({sid[:8]})" if sid else "")


def own_session():
    """(session id, app id, title) of the session this runs in.

    PATCHMAP_SESSION_TITLE carries the title across PATCHMAP_REMOTE's ssh,
    where the session's transcript is not.
    """
    sid = os.environ.get("CLAUDE_CODE_SESSION_ID")
    app = os.environ.get("CLAUDE_CODE_HOST_SESSION_ID")
    title = os.environ.get("PATCHMAP_SESSION_TITLE")
    if title is None and (sid or app):
        title = SessionNames().lookup(sid, app)[0]
    return sid, app, title


def default_host():
    """The host a new row is on: this one, or PATCHMAP_REMOTE's caller."""
    return os.environ.get("PATCHMAP_HOST") or short_host()


def owns(row, sid, app):
    """Whether this session owns the row: the same session id, or the same
    desktop-app session, which starts a new CLI session id on each resume."""
    return bool(sid and row.get("session") == sid) or bool(app and row.get("app") == app)


# ---- commands ----


def cmd_set(args):
    dir_ = tilde(args.dir) if args.dir else None
    keys = (args.patch, dir_, args.branch)
    try:
        here = select(load(), *keys)
    except Ambiguous as err:
        ambiguous_exit(err)
    if here is None:
        refuse_remote_row(keys, f"patchmap --on {{host}} set {' '.join(shlex.quote(a) for a in args.argv)}")
    with Locked():
        rows = load()
        try:
            row = select(rows, *keys)
        except Ambiguous as err:
            ambiguous_exit(err)
        if row is None:
            if not (args.dir or (args.patch and args.patch != "new")):
                sys.exit("patchmap: a new row needs --dir or --patch NNNNN")
            row = {}
            rows.append(row)
        if args.dir and not args.branch and "branch" not in row:
            args.branch = git_branch(args.dir)
        # A row stays its owner's: another session updating its state does
        # not take it over, unless it says so with --take or --session.
        sid, app, title = own_session()
        owner = row.get("session")
        if args.session is None and sid and (not owner or owns(row, sid, app) or args.take):
            args.session = sid
            args.app = args.app or app
            args.title = args.title or title
        elif args.session is None and owner and sid:
            print(
                f"patchmap: {label(row)} stays with session {SessionNames().label(row)}; --take to take it over",
                file=sys.stderr,
            )
        updates = {
            "patch": as_patch(args.patch),
            "ticket": args.ticket,
            "desc": args.desc,
            "branch": args.branch,
            "dir": dir_,
            "host": args.host,
            "session": args.session,
            "app": args.app,
            "title": args.title,
            "state": args.state,
        }
        if args.session and args.session != owner and not (args.app and args.app == row.get("app")):
            # another session's app id and title do not carry over
            row.pop("app", None)
            row.pop("title", None)
        row.update({k: v for k, v in updates.items() if v is not None})
        row.setdefault("patch", "new")
        row.setdefault("host", default_host())
        now = datetime.datetime.now().strftime(TIME_FORMAT)
        row["updated"] = now
        # closed stays the time the patch first closed; reopened, it goes
        if not is_closed(row):
            row.pop("closed", None)
        elif not row.get("closed"):
            row["closed"] = now
        # who changed someone else's row: a session id, or user@host from a shell
        if sid and row.get("session") == sid:
            row.pop("updated_by", None)
        else:
            row["updated_by"] = sid or f"{getpass.getuser()}@{default_host()}"
        for k in args.clear or []:
            row.pop(k, None)
        save(rows)
        print(dump_row(row), end="")


def refuse_remote_row(keys, how):
    """Exit when the row is another host's: that host's sessions write it."""
    host, row = remote_row(load_config(), keys)
    if host:
        sys.exit(
            f"patchmap: {label(row)} is in {host}'s map, which only sessions on {host} write; "
            f"update it from one of them, or run: {how.format(host=host)}"
        )


def updated_by_label(row, names):
    who = row.get("updated_by")
    if not who or "@" in who:
        return who
    return names.label({"session": who})


def stale(row):
    d = row.get("dir")
    return bool(d) and row.get("host") == short_host() and not os.path.isdir(os.path.expanduser(d))


def cmd_show(args):
    conf = load_config()
    rows = load_all(conf, args.local)
    names = SessionNames()
    if args.mine:
        args.session = os.environ.get("CLAUDE_CODE_SESSION_ID")
        if not args.session:
            sys.exit("patchmap: --mine needs $CLAUDE_CODE_SESSION_ID")
    if args.session:
        key = args.session.lower()
        rows = [r for r in rows if str(r.get("session", "")).startswith(args.session) or key in names.label(r).lower()]
    if args.stale:
        rows = [r for r in rows if stale(r)]
    if args.json:
        for r in rows:
            r["url"] = patch_url(r.get("patch"), conf)
            r["ticket_url"] = ticket_url(r.get("ticket"), conf)
            r["label"] = label(r)
            r["session_label"] = names.label(r)
            r["dir_gone"] = stale(r)
            r["updated_by_label"] = updated_by_label(r, names)
        json.dump(rows, sys.stdout)
        print()
        return
    out = []
    for r in rows:
        flag = "  [dir gone]" if stale(r) else ""
        links = "  ".join(u for u in (patch_url(r.get("patch"), conf), ticket_url(r.get("ticket"), conf)) if u)
        out.append(
            f"{label(r)}  [{names.label(r)}]\n"
            f"    {r.get('state', '?')}{flag}\n"
            f"    {r.get('host', '?')}:{r.get('dir') or '-'}"
            + (f"  ({r['map']}'s map)" if r.get("map") and r["map"] != r.get("host") else "")
            + f"  branch {r.get('branch') or '-'}"
            f"  updated {r.get('updated', '?')}"
            + (f"  closed {r['closed']}" if r.get("closed") else "")
            + (f" by {updated_by_label(r, names)}" if r.get("updated_by") else "")
            + (f"\n    {links}" if links else "")
        )
    page("".join(line + "\n" for line in out), args.no_pager)


def page(text, no_pager=False):
    """Print text, through a pager when stdout is a terminal, as git does.

    PATCHMAP_PAGER, then PAGER, names it ("" or "cat" for none); less gets
    LESS=FRX unless LESS is set, so output that fits on one screen just
    prints.
    """
    pager = os.environ.get("PATCHMAP_PAGER", os.environ.get("PAGER", "less"))
    if no_pager or not sys.stdout.isatty() or pager.strip() in ("", "cat"):
        sys.stdout.write(text)
        return
    env = dict(os.environ)
    env.setdefault("LESS", "FRX")
    try:
        proc = subprocess.Popen(pager, shell=True, stdin=subprocess.PIPE, env=env, text=True)
    except OSError:
        sys.stdout.write(text)
        return
    try:
        proc.stdin.write(text)
        proc.stdin.close()
    except BrokenPipeError:
        pass  # the pager quit before reading it all
    proc.wait()


def cmd_get(args):
    for r in load_all(load_config(), args.local):
        if matches(r, args.key):
            print(dump_row(r), end="")


def cmd_rm(args):
    with Locked():
        rows = load()
        if args.key == "new":
            sys.exit("patchmap: 'new' matches every unpushed row; remove one by --dir, branch or patch number")
        gone = [r for r in rows if matches(r, args.key)]
        if not gone:
            refuse_remote_row((args.key,), f"patchmap --on {{host}} rm {shlex.quote(args.key)}")
            sys.exit(f"patchmap: no row matches {args.key}")
        if len(gone) > 1 and not args.all:
            sys.exit(
                f"patchmap: {args.key} matches {len(gone)} rows; use --all to remove them all:\n"
                + "".join(dump_row(r) for r in gone)
            )
        save([r for r in rows if r not in gone])
        # print what went, so a mistake can be put back with `set`
        print(f"removed {len(gone)} row(s):")
        for r in gone:
            print(dump_row(r), end="")


def cmd_title(args):
    sid, app, title = own_session()
    if not (sid or app):
        sys.exit("patchmap: not in a Claude Code session ($CLAUDE_CODE_SESSION_ID unset)")
    print(title or sid)


def remote_argv(remote, argv, args, worktree_here=True):
    """The ssh command that runs a set, show, get or rm on the map's host.

    A set gets this session filled in first: the far side has neither this
    session's environment nor its transcript.  Under PATCHMAP_REMOTE the
    worktree is on this host, so this host's name goes too, and a relative
    --dir is made absolute here, where it means something.  Under --on the
    worktree is on the far host, so neither is.
    """
    argv = list(argv)
    if args.cmd == "set":
        if args.dir and worktree_here:
            i = argv.index("--dir") if "--dir" in argv else None
            if i is not None:
                argv[i + 1] = tilde(args.dir)
            else:
                argv = [a if not a.startswith("--dir=") else "--dir=" + tilde(args.dir) for a in argv]
            if not args.branch:
                branch = git_branch(args.dir)
                if branch:
                    argv += ["--branch", branch]
        # who is asking, as the environment the far side would have here;
        # not --session, which would take the row over
        sid, app, title = own_session()
        ident = {
            "CLAUDE_CODE_SESSION_ID": sid,
            "CLAUDE_CODE_HOST_SESSION_ID": app,
            "PATCHMAP_SESSION_TITLE": title,
            "PATCHMAP_HOST": short_host() if worktree_here else None,
        }
        env = [f"{k}={v}" for k, v in ident.items() if v]
        cmd = os.environ.get("PATCHMAP_REMOTE_CMD", "patchmap")
        return ssh_argv(remote, shlex.join(["env", *env, *shlex.split(cmd), *argv]))
    elif args.cmd == "show" and args.mine:
        sid = os.environ.get("CLAUDE_CODE_SESSION_ID")
        if not sid:
            sys.exit("patchmap: --mine needs $CLAUDE_CODE_SESSION_ID")
        argv = [a for a in argv if a != "--mine"] + ["--session", sid]
    cmd = os.environ.get("PATCHMAP_REMOTE_CMD", "patchmap")
    return ssh_argv(remote, shlex.join([*shlex.split(cmd), *argv]))


def _version():
    # patchmap runs on hosts without llm-tool-common.
    from importlib import metadata
    from pathlib import Path

    try:
        from llm_tool_common.version import checkout_version
        found = checkout_version("patchmap", __file__)
        if found:
            return found
    except Exception:  # noqa: BLE001 - optional on these hosts
        pass
    project = Path(__file__).resolve().parents[1] / "pyproject.toml"
    if project.is_file() and project.parent.name == "patchmap":
        return tomllib.loads(project.read_text())["project"]["version"]
    try:
        return metadata.version("patchmap")
    except metadata.PackageNotFoundError:
        try:
            from llm_tool_common.version import bundled_version
        except ImportError:
            return "dev"
        return bundled_version("patchmap", "dev")


class _VersionAction(argparse.Action):
    """argparse's version action, asking git only when the option is given."""

    def __init__(self, option_strings, dest, **_):
        super().__init__(option_strings, argparse.SUPPRESS, nargs=0, default=argparse.SUPPRESS,
                         help="show program's version number and exit")

    def __call__(self, parser, *_):
        print(f"{parser.prog} {_version()}")
        parser.exit()


def build_parser():
    p = argparse.ArgumentParser(
        prog="patchmap", description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    p.add_argument("--version", action=_VersionAction)
    p.add_argument("--on", metavar="HOST", help="run the command on HOST (a [remotes] name, or an ssh destination)")
    sub = p.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("set", help="add or update a row (found by patch, dir or branch)")
    s.add_argument("--patch", help="change number, TRACKER:N, PR (owner/repo#N), or new")
    s.add_argument("--ticket", "--lu", help="the work item: LU-nnnnn, or any [tickets] key")
    for f in ("desc", "branch", "dir", "host", "session", "app", "title", "state"):
        s.add_argument("--" + f)
    s.add_argument("--clear", action="append", choices=FIELDS, help="drop a field from the row")
    s.add_argument("--take", action="store_true", help="make this session the row's owner")
    s.set_defaults(func=cmd_set)
    s = sub.add_parser("show", aliases=["list"], help='print rows as NNNNN ("TICKET desc"), with their links')
    s.add_argument("--mine", action="store_true", help="only this session's rows ($CLAUDE_CODE_SESSION_ID)")
    s.add_argument("--session", help="only rows of a session (id prefix or title text)")
    s.add_argument("--stale", action="store_true", help="only rows whose worktree on this host is gone")
    s.add_argument("--json", action="store_true", help="the rows as a JSON list, with their labels")
    s.add_argument("--local", action="store_true", help="only this host's map, not [remotes]")
    s.add_argument("--no-pager", action="store_true", help="never page, even on a terminal")
    s.set_defaults(func=cmd_show)
    s = sub.add_parser("get", help="print matching rows as YAML")
    s.add_argument("key")
    s.add_argument("--local", action="store_true", help="only this host's map, not [remotes]")
    s.set_defaults(func=cmd_get)
    s = sub.add_parser("rm", help="remove a row by patch, dir or branch")
    s.add_argument("key")
    s.add_argument("--all", action="store_true", help="remove every matching row, not only one")
    s.set_defaults(func=cmd_rm)
    s = sub.add_parser("title", help="print this session's name")
    s.set_defaults(func=cmd_title)
    return p


def main(argv=None):
    argv = sys.argv[1:] if argv is None else argv
    args = build_parser().parse_args(argv)
    # the subcommand's own words, without --on
    args.argv = argv[argv.index(args.cmd) + 1 :] if args.cmd in argv else []
    # "list" is show by another name, as in `ltvm list`; a remote host's
    # patchmap may be older and know only "show"
    if args.cmd == "list":
        args.cmd = "show"
    if args.on and args.cmd != "title" and args.on not in (short_host(), socket.gethostname()):
        dest = remotes(load_config()).get(args.on, {"ssh": args.on})["ssh"]
        sys.exit(subprocess.run(remote_argv(dest, [args.cmd, *args.argv], args, worktree_here=False)).returncode)
    remote = os.environ.get("PATCHMAP_REMOTE")
    if remote and args.cmd != "title" and remote not in (short_host(), socket.gethostname()):
        sys.exit(subprocess.run(remote_argv(remote, [args.cmd, *args.argv], args)).returncode)
    migrate()
    args.func(args)


if __name__ == "__main__":
    main()
