"""Flask app: serves per-user dashboards, one refresher per user.

URLs are /<user>/... where <user> is a Gerrit username (account ids
canonicalize via redirect).  All Gerrit fetching uses the configured
credentials — any authenticated account can read every user's changes;
stars are the only self-only data and simply stay empty on other
users' boards.  The bare / redirects to the default user.

Each user's page renders from that user's in-memory snapshot
(persisted under data/users/<user>/); a per-user refresher thread
updates it on its interval or on demand.  The registry is a bounded
LRU: least-recently-used contexts are torn down (thread stopped, pool
closed) so URL scanning cannot accumulate threads, and failed account
resolutions are negative-cached so unknown tokens don't hammer Gerrit.

Deploy note: refreshers live in the web process, so run a single
worker (flask dev server, or `gunicorn -w 1 'gerrit_dashboard.app:create_app()'`).
"""

from __future__ import annotations

import base64
import datetime
import functools
import logging
import re
import threading
import time
from collections import OrderedDict
from pathlib import Path
from zoneinfo import ZoneInfo

from flask import (Flask, abort, has_request_context, jsonify, redirect, render_template,
                   request, url_for)
from gerrit_cli.client import GerritCommentsClient
from werkzeug.middleware.proxy_fix import ProxyFix

from . import __version__
from . import board_diff
from .classify import build_snapshot
from .config import Config
from .fetcher import GerritFetcher
from .history import History
from .store import SAFE_USERNAME_RE, list_boards, user_store
from .timeline import (build_feed, change_history, extract_events, flat_comments, hidden_events,
                       sync_board, thread_of)
from .timeline import change_info as timeline_change_info

log = logging.getLogger(__name__)

# Usernames go into Gerrit query strings and filesystem paths; the store
# enforces the same rule, so keep one definition.
USER_RE = SAFE_USERNAME_RE

# Seconds a failed account resolution stays cached (scanner tokens like
# "robots.txt" pass USER_RE but must not cost a Gerrit call per hit).
NEGATIVE_TTL = 300
# Hard cap on the resolver caches so a flood of distinct unknown tokens
# cannot grow process memory without bound (LRU-evicted beyond this).
RESOLVER_CACHE_MAX = 4096

_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_TS_RE = re.compile(r"^\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}$")

# Lowest auto-refresh interval the UI offers and the API accepts.  A
# stored value below it (hand-edited, written by an older version, or
# set by someone else on a shared instance) is clamped when loaded
# rather than silently honored forever.
MIN_INTERVAL = 300


def _age_since(epoch: float) -> str:
    """Compact 'how old is this board' label for the index."""
    if not epoch:
        return ""
    secs = max(0, int(time.time() - epoch))
    if secs < 90:
        return "just now"
    if secs < 3600:
        return f"{secs // 60}m ago"
    if secs < 86400:
        return f"{secs // 3600}h ago"
    return f"{secs // 86400}d ago"


class AppState:
    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.snapshot: dict | None = None
        self.refreshing = False
        self.last_error: str | None = None
        self.last_duration: float | None = None
        self.wakeup = threading.Event()
        self.stop = threading.Event()
        # Auto-refresh interval in seconds; 0 = disabled (manual only).
        self.interval = 0
        # Live fetch progress: {phase, done, total} while refreshing.
        self.progress: dict | None = None
        # Serializes refreshes of THIS board: however many are requested,
        # only one ever runs (the rest coalesce into the next one).
        self.refresh_lock = threading.Lock()
        self.last_refresh_at = 0.0
        # A refresh has been asked for but has not started yet (waiting
        # out the rate cap) — the UI shows this as "queued".
        self.pending = False

    def request_refresh(self) -> None:
        with self.lock:
            self.pending = True
            self.wakeup.set()

    def take_wakeup(self) -> bool:
        """Atomically consume a pending wakeup (no lost-set window)."""
        with self.lock:
            pending = self.wakeup.is_set()
            self.wakeup.clear()
            return pending

    def cooldown_remaining(self, min_seconds: int) -> float:
        """Seconds until this board may refresh again (0 = now)."""
        if min_seconds <= 0 or not self.last_refresh_at:
            return 0.0
        return max(0.0, self.last_refresh_at + min_seconds - time.time())


class TimelineState:
    """A board's timeline sync: at most one runs, and not more often than
    the configured floor, however often the page is opened."""

    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.running = False
        self.progress: dict | None = None
        self.error: str | None = None
        self.finished_at = 0.0
        self.result: dict | None = None


class UserCtx:
    """Everything belonging to one user's board.  Constructed OUTSIDE the
    registry lock (does disk I/O); start() is called only once the ctx
    won the registry insert."""

    def __init__(self, cfg: Config, username: str) -> None:
        self.cfg = cfg
        self.username = username
        self.store = user_store(cfg.data_dir, username,
                                migrate_legacy=(username == cfg.default_user))
        self.fetcher = GerritFetcher(cfg, self.store, target=username)
        self.state = AppState()
        self.timeline = TimelineState()
        self.after_refresh = None   # set by the app: the Timeline sync
        self.state.snapshot = self.store.load_snapshot(
            projects=cfg.projects, show_private=cfg.show_private)
        saved = self.store.load_settings().get("refresh_seconds")
        interval = saved if isinstance(saved, int) else cfg.refresh_seconds
        self.state.interval = MIN_INTERVAL if 0 < interval < MIN_INTERVAL else interval

    def start(self) -> None:
        threading.Thread(
            target=_refresher_loop,
            args=(self.fetcher, self.store, self.cfg, self.state, self.after_refresh),
            name=f"gd-refresher-{self.username}", daemon=True,
        ).start()

    def teardown(self) -> None:
        self.state.stop.set()
        self.state.request_refresh()  # unblock a wait(None)
        self.fetcher.close()


def refresh_once(fetcher: GerritFetcher, store, config: Config, state: AppState) -> dict:
    """Fetch + classify + persist one board.

    Only one refresh per board runs at a time: a caller arriving while
    one is in flight returns the current snapshot instead of starting a
    second full fetch against Gerrit.
    """
    if not state.refresh_lock.acquire(blocking=False):
        log.info("refresh already running; skipping duplicate")
        with state.lock:
            return state.snapshot or {}
    try:
        return _refresh_locked(fetcher, store, config, state)
    finally:
        state.last_refresh_at = time.time()
        state.refresh_lock.release()


def _refresh_locked(fetcher: GerritFetcher, store, config: Config, state: AppState) -> dict:
    with state.lock:
        state.refreshing = True
        state.pending = False
        state.progress = None
    started = time.time()

    def on_progress(phase: str, done: int, total: int) -> None:
        with state.lock:
            state.progress = {"phase": phase, "done": done, "total": total}

    try:
        bundle = fetcher.fetch_bundle(progress=on_progress)
        snapshot = build_snapshot(bundle, config)
        store.save_snapshot(snapshot)
        with state.lock:
            state.snapshot = snapshot
            state.last_error = "; ".join(bundle["errors"]) if bundle["errors"] else None
            state.last_duration = time.time() - started
        return snapshot
    except Exception as exc:  # noqa: BLE001 - keep serving the stale snapshot
        log.exception("refresh failed")
        with state.lock:
            state.last_error = str(exc)
            state.last_duration = time.time() - started
        raise
    finally:
        with state.lock:
            state.refreshing = False
            state.progress = None


def _refresher_loop(fetcher: GerritFetcher, store, config: Config, state: AppState,
                    after=None) -> None:
    first = True
    while not state.stop.is_set():
        manual = state.take_wakeup()
        # With auto-refresh disabled (interval 0) only refresh on demand —
        # plus once at startup when there is no snapshot at all.
        if state.interval > 0 or manual or (first and state.snapshot is None):
            # Rate cap: hold off until this board's cooldown expires, so
            # repeated requests cost at most one refresh per window
            # instead of hammering Gerrit.  The request is deferred, not
            # dropped — the refresh still happens, just a bit later.
            wait = state.cooldown_remaining(config.min_refresh_seconds)
            if wait > 0 and state.stop.wait(timeout=wait):
                break
            try:
                refresh_once(fetcher, store, config, state)
            except Exception:  # noqa: BLE001
                pass  # already logged; stale snapshot keeps serving
            # One refresh: the board, then the Timeline -- which then mostly
            # reuses what the board just fetched (the shared caches).
            if after is not None:
                try:
                    after()
                except Exception:  # noqa: BLE001
                    log.exception("timeline after refresh failed")
        first = False
        state.wakeup.wait(timeout=state.interval if state.interval > 0 else None)


TLC_DIR = Path(__file__).parent / "static" / "tlc"


@functools.lru_cache(maxsize=1)
def tlc_inline() -> dict:
    """The design system's stylesheets, script and icon, for a static export.

    A snapshot file has to stand alone, so the CSS goes in a <style> with the
    Latin fonts as data URIs; the Latin Extended faces are left out to keep
    the file small, and the browser falls back for those few characters.
    """
    css = "\n".join((TLC_DIR / "css" / f).read_text()
                     for f in ("tokens.css", "base.css", "components.css"))
    css = re.sub(r"@font-face \{[^}]*latin-ext\.woff2[^}]*\}\s*", "", css)

    def font(m: re.Match) -> str:
        data = base64.b64encode((TLC_DIR / "fonts" / m.group(1)).read_bytes()).decode()
        return f'url("data:font/woff2;base64,{data}")'

    css = re.sub(r'url\("\.\./fonts/([a-z0-9-]+\.woff2)"\)', font, css)
    icon = base64.b64encode((TLC_DIR / "icons" / "gerrit-dashboard.svg").read_bytes()).decode()
    return {
        "css": css,
        "js": (TLC_DIR / "js" / "tlc-display.js").read_text(),
        "icon": f"data:image/svg+xml;base64,{icon}",
    }


_FONT_FACE_RE = re.compile(r"@font-face \{[^}]*\}")


@functools.lru_cache(maxsize=1)
def _tlc_token_css() -> str:
    return (TLC_DIR / "css" / "tokens.css").read_text()


def tlc_font_faces(inline: bool = False) -> str:
    """Only the design system's @font-face rules, for a page that does not
    load its stylesheets (the classic design under TLC branding)."""
    if inline:
        return "\n".join(_FONT_FACE_RE.findall(tlc_inline()["css"]))
    return "\n".join(
        re.sub(r'url\("\.\./fonts/([a-z0-9-]+\.woff2)"\)',
               lambda m: f'url("{url_for("static", filename="tlc/fonts/" + m.group(1))}")',
               face)
        for face in _FONT_FACE_RE.findall(_tlc_token_css()))


@functools.lru_cache(maxsize=1)
def tlc_chrome_css() -> str:
    """Tokens and components without fonts or base element styles: what the
    shared Display menu needs inside the classic design's static export."""
    css = "\n".join((TLC_DIR / "css" / f).read_text() for f in ("tokens.css", "components.css"))
    return _FONT_FACE_RE.sub("", css)


def create_app(config: Config | None = None, start_refresher: bool = True) -> Flask:
    cfg = config or Config.from_env()

    app = Flask(__name__)
    app.jinja_env.globals["tlc_inline"] = tlc_inline
    app.jinja_env.globals["tlc_font_faces"] = tlc_font_faces
    app.jinja_env.globals["tlc_chrome_css"] = tlc_chrome_css
    app.jinja_env.filters["bkey"] = board_diff.block_key
    # Honor X-Forwarded-{Proto,Host,Prefix} from the fronting nginx so
    # url_for() builds /gerrit/... URLs behind https://host/gerrit/.
    app.wsgi_app = ProxyFix(app.wsgi_app, x_for=1, x_proto=1, x_host=1, x_prefix=1)

    # Cloudflare tells browsers to keep static files for hours, so each URL
    # carries the file's mtime and a changed file is fetched at once.
    @app.url_defaults
    def _static_version(endpoint: str, values: dict) -> None:
        if endpoint == "static" and "filename" in values and "v" not in values:
            try:
                values["v"] = int((Path(app.static_folder) / values["filename"]).stat().st_mtime)
            except OSError:
                pass

    users: OrderedDict[str, UserCtx] = OrderedDict()
    accounts: "OrderedDict[str, dict]" = OrderedDict()   # url token -> resolved account
    negative: "OrderedDict[str, float]" = OrderedDict()  # url token -> retry-after ts
    resolver_lock = threading.Lock()    # guards accounts/negative (worker threads race)
    registry_lock = threading.Lock()
    resolver_holder: list[GerritCommentsClient] = []
    history_holder: list[History] = []
    app.config["gd"] = {"config": cfg, "users": users, "registry_lock": registry_lock}

    @app.context_processor
    def _inject_chrome() -> dict:
        # Deployment web chrome available to every template: the first-visit
        # theme default and the optional "back to the parent site" link.
        return {
            "default_theme": cfg.default_theme,
            "site_name": cfg.site_name,
            "site_home": cfg.site_home or "/",
            "tlc_branding": cfg.tlc_branding,
            "gd_version": __version__,
            "gd_design": _design(),
        }

    def _design() -> str:
        # Per-viewer choice between the TLC design and the classic one it
        # replaced; outside a request (CLI snapshot export) it is TLC.
        if has_request_context() and request.cookies.get("gd-design") == "classic":
            return "classic"
        return "tlc"

    def _template(name: str) -> str:
        return f"classic/{name}" if _design() == "classic" else name

    def _resolver() -> GerritCommentsClient:
        # Lazy: `snapshot --cached` must work without Gerrit credentials.
        if not resolver_holder:
            resolver_holder.append(GerritCommentsClient())
        return resolver_holder[0]

    def _cache_put(cache: "OrderedDict", key: str, value) -> None:
        cache[key] = value
        cache.move_to_end(key)
        while len(cache) > RESOLVER_CACHE_MAX:
            cache.popitem(last=False)  # drop least-recently-used

    def canonical_user(token: str) -> str | None:
        """Resolve a username or account id to the canonical url token."""
        if not USER_RE.match(token):
            return None
        # Board allowlist: on a restricted (public) instance only the
        # listed usernames resolve, and everything else is rejected
        # WITHOUT a Gerrit lookup — no account-enumeration oracle, no
        # arbitrary token spawning a privileged fetch or an on-disk dir.
        if cfg.boards and token not in cfg.boards:
            return None
        with resolver_lock:
            acct = accounts.get(token)
            if acct is not None:
                accounts.move_to_end(token)
            else:
                retry_at = negative.get(token, 0)
                if time.time() < retry_at:
                    return None
        if acct is None:
            try:
                acct = _resolver().rest.get(f"/accounts/{token}")
            except Exception:  # noqa: BLE001 - unknown account or Gerrit away
                # Boards that exist on disk keep working through Gerrit
                # outages/restarts; genuinely unknown tokens are
                # negative-cached so scanners cost one call per TTL.
                if (cfg.data_dir / "users" / token / "snapshot.json").is_file():
                    return token
                with resolver_lock:
                    _cache_put(negative, token, time.time() + NEGATIVE_TTL)
                return None
            with resolver_lock:
                _cache_put(accounts, token, acct)
                username = acct.get("username") or ""
                if username and username not in accounts:
                    _cache_put(accounts, username, acct)
        username = acct.get("username") or ""
        # A username outside our charset cannot be a URL token — fall
        # back to the numeric id as the canonical form.
        if username and USER_RE.match(username):
            return username
        return str(acct.get("_account_id"))

    def get_ctx(user: str) -> UserCtx:
        with registry_lock:
            ctx = users.get(user)
            if ctx is not None:
                users.move_to_end(user)
                return ctx
        # Construct outside the lock (disk I/O, legacy migration) —
        # double-checked insert; the loser discards its context.
        fresh = UserCtx(cfg, user)
        fresh.after_refresh = lambda c=fresh: _timeline_if_due(c)
        evicted: list[UserCtx] = []
        with registry_lock:
            ctx = users.get(user)
            if ctx is None:
                users[user] = fresh
                ctx = fresh
                fresh = None
                while len(users) > cfg.max_users:
                    for k in users:  # oldest first
                        if k != user and k != cfg.default_user:
                            evicted.append(users.pop(k))
                            break
                    else:
                        break
        if fresh is not None:
            fresh.teardown()
        elif start_refresher:
            ctx.start()
        for old in evicted:
            log.info("evicting idle user context %s", old.username)
            old.teardown()
        return ctx

    def resolve_or_404(user: str):
        """Returns (ctx, None) or (None, redirect-to-canonical)."""
        canonical = canonical_user(user)
        if canonical is None:
            abort(404, "unknown Gerrit user")
        if canonical != user:
            view = request.endpoint or "index"
            args = dict(request.view_args or {})
            args["user"] = canonical
            qargs = {k: v for k, v in request.args.to_dict(flat=False).items()
                     if k not in args}
            return None, redirect(url_for(view, **args, **qargs))
        return get_ctx(canonical), None

    def _foreign_origin() -> bool:
        # Light CSRF guard for an internal tool: state-changing requests
        # from a browser carry Origin; reject ones from other sites.
        origin = request.headers.get("Origin")
        return bool(origin) and origin.rstrip("/") != request.host_url.rstrip("/")

    def _reject_write():
        """403 for a mutating request from another site.

        Note these endpoints only touch this app's own per-user files
        (watchlist/hidden/interval) and never write to Gerrit.  Without
        auth in front, any client can edit any board — deliberate for a
        shared instance; put basic-auth in front for a closed one.
        """
        if _foreign_origin():
            return jsonify({"error": "cross-origin request rejected"}), 403
        return None

    @app.route("/")
    def root():
        """Board index: which boards exist, how fresh, and open/add one."""
        boards = list_boards(cfg.data_dir)
        live = set()
        with registry_lock:
            live = set(users)
        for b in boards:
            b["live"] = b["username"] in live
            b["age"] = _age_since((b["summary"] or {}).get("fetched_at", 0))
        return render_template(
            _template("landing.html"),
            boards=boards,
            default_user=cfg.default_user,
            gerrit_url=cfg.gerrit_base_url,
            error=request.args.get("err", ""),
            added=request.args.get("added", ""),
        )

    @app.route("/open")
    def open_board():
        """Landing-page form target: /open?user=x → /x/ (or back with why)."""
        token = (request.args.get("user") or "").strip().lstrip("@")
        if not token:
            return redirect(url_for("root", err="enter a Gerrit username or account id"))
        if not USER_RE.match(token):
            return redirect(url_for("root", err=f"{token!r} is not a valid Gerrit username"))
        if cfg.boards and token not in cfg.boards:
            return redirect(url_for("root", err=f"{token} is not on this instance's board list"))
        if canonical_user(token) is None:
            return redirect(url_for("root", err=f"no Gerrit account for {token!r}"))
        return redirect(url_for("index", user=token))

    @app.route("/<user>/")
    def index(user: str):
        ctx, resp = resolve_or_404(user)
        if resp:
            return resp
        html = _render_board(ctx, user, form_error=request.args.get("werr", ""))
        try:
            return board_diff.annotate(html, board_diff.parse(html))
        except ValueError:
            log.exception("board blocks unbalanced; serving without update markers")
            return html

    def _render_board(ctx: UserCtx, user: str, form_error: str = "") -> str:
        state = ctx.state
        with state.lock:
            snapshot = state.snapshot
            refreshing = state.refreshing
            error = state.last_error
        return render_template(
            _template("dashboard.html"),
            snapshot=snapshot,
            refreshing=refreshing,
            error=error,
            form_error=form_error,
            static_mode=False,
            gerrit_url=cfg.gerrit_base_url,
            user=user,
        )

    _TC_RE = re.compile(r'<button data-tab="(\w+)"(?: class="([^"]*)")?[^>]*>[^<]*'
                        r'<span class="tcount" data-tc="\w+">([^<]*)</span>')

    @app.route("/<user>/api/board", methods=["POST"])
    def api_board(user: str):
        """What changed on the board since the page was built: the blocks
        whose fingerprints the browser does not have (board_diff), and the
        tab counts.  No Gerrit request: the current snapshot, drawn again."""
        ctx, resp = resolve_or_404(user)
        if resp:
            return resp
        payload = request.get_json(silent=True)
        if not isinstance(payload, dict):
            return jsonify({"error": "JSON body expected"}), 400
        have = {}
        for key, fps in (payload.get("b") or {}).items():
            if isinstance(fps, list) and len(fps) == 2:
                have[str(key)] = (str(fps[0]), str(fps[1]))
        with ctx.state.lock:
            snap = ctx.state.snapshot or {}
        if not snap:
            return jsonify({"reload": True})
        html = _render_board(ctx, user)
        try:
            roots = board_diff.parse(html)
        except ValueError:
            log.exception("board blocks unbalanced")
            return jsonify({"reload": True})
        return jsonify({
            "snapshot_id": snap.get("snapshot_id"),
            "blocks": board_diff.diff(roots, have),
            "tabs": {tab: {"n": n, "attn": "attn" in (cls or "")}
                     for tab, cls, n in _TC_RE.findall(html)},
        })

    @app.route("/<user>/api/data")
    def api_data(user: str):
        ctx, resp = resolve_or_404(user)
        if resp:
            return resp
        with ctx.state.lock:
            return jsonify(ctx.state.snapshot or {})

    @app.route("/<user>/api/status")
    def api_status(user: str):
        ctx, resp = resolve_or_404(user)
        if resp:
            return resp
        state = ctx.state
        queued_for = state.cooldown_remaining(cfg.min_refresh_seconds)
        with state.lock:
            out = {
                "refreshing": state.refreshing,
                "pending": state.pending,
                "queued_for": round(queued_for, 1),
                "progress": state.progress,
                "error": state.last_error,
                "duration": state.last_duration,
                "interval": state.interval,
                "snapshot_id": (state.snapshot or {}).get("snapshot_id"),
                "generated_at": (state.snapshot or {}).get("generated_at"),
                "fetched_at": (state.snapshot or {}).get("fetched_at"),
            }
        # The one refresh covers the Timeline too: its part of the status.
        out["timeline"] = _timeline_status(ctx)
        return jsonify(out)

    @app.route("/<user>/api/refresh", methods=["POST"])
    def api_refresh(user: str):
        blocked = _reject_write()
        if blocked:
            return blocked
        ctx, resp = resolve_or_404(user)
        if resp:
            return resp
        payload = request.get_json(silent=True)
        state = ctx.state
        with state.lock:
            busy = state.refreshing or state.pending
        if busy:
            # One is running or queued, and it brings the board and then its
            # Timeline: asking again would only queue a second one behind
            # the rate cap ("queued 30s") for nothing.
            return jsonify({"ok": True, "board": False, "already": True}), 202
        if isinstance(payload, dict) and payload.get("open"):
            if state.snapshot is None and not state.last_refresh_at:
                # A board without data refreshes itself as soon as it is
                # created (the refresher's first round): nothing to ask for.
                return jsonify({"ok": True, "board": False, "already": True}), 202
            # Opening the page: the board only when its data is older than
            # refresh_on_open_seconds, the Timeline when due -- switching
            # back and forth costs Gerrit nothing.
            fetched = (state.snapshot or {}).get("fetched_at") or 0
            if cfg.refresh_on_open_seconds and time.time() - fetched < cfg.refresh_on_open_seconds:
                return jsonify({"ok": True, "board": False, "timeline": _start_timeline(ctx)}), 202
        # The board, then (in the same thread) the Timeline.
        ctx.state.request_refresh()
        return jsonify({"ok": True, "board": True}), 202

    @app.route("/<user>/api/interval", methods=["POST"])
    def api_interval(user: str):
        blocked = _reject_write()
        if blocked:
            return blocked
        ctx, resp = resolve_or_404(user)
        if resp:
            return resp
        payload = request.get_json(silent=True)
        if not isinstance(payload, dict):
            payload = request.form
        try:
            seconds = int(payload.get("seconds"))
        except (TypeError, ValueError):
            return jsonify({"error": "seconds must be an integer"}), 400
        # Floor matches the lowest option the UI offers; anything shorter
        # is pure load on Gerrit for a board nobody is watching live.
        if seconds != 0 and not MIN_INTERVAL <= seconds <= 86400:
            return jsonify(
                {"error": f"seconds must be 0 (off) or {MIN_INTERVAL}..86400"}), 400
        ctx.state.interval = seconds
        ctx.store.update_settings(refresh_seconds=seconds)
        ctx.state.request_refresh()  # re-arm the loop with the new timeout
        return jsonify({"ok": True, "interval": seconds})

    @app.route("/<user>/api/hidden", methods=["POST"])
    def hidden_add(user: str):
        blocked = _reject_write()
        if blocked:
            return blocked
        ctx, resp = resolve_or_404(user)
        if resp:
            return resp
        payload = request.get_json(silent=True)
        if not isinstance(payload, dict):
            payload = request.form
        change = (payload.get("change") or "").strip()
        if not change:
            return jsonify({"error": "missing change"}), 400
        try:
            number = ctx.store.hidden_add(change, limit=cfg.max_hidden)
        except ValueError as exc:
            return jsonify({"error": str(exc)}), 400
        ctx.state.request_refresh()
        return jsonify({"ok": True, "number": number}), 201

    @app.route("/<user>/api/hidden/<int:number>", methods=["DELETE"])
    def hidden_remove(user: str, number: int):
        blocked = _reject_write()
        if blocked:
            return blocked
        ctx, resp = resolve_or_404(user)
        if resp:
            return resp
        if not ctx.store.hidden_remove(number):
            return jsonify({"error": "not hidden"}), 404
        ctx.state.request_refresh()
        return jsonify({"ok": True})

    @app.route("/<user>/api/watchlist", methods=["POST"])
    def watchlist_add(user: str):
        blocked = _reject_write()
        if blocked:
            return blocked
        ctx, resp = resolve_or_404(user)
        if resp:
            return resp
        payload = request.get_json(silent=True)
        if not isinstance(payload, dict):
            payload = request.form
        change = (payload.get("change") or "").strip()
        note = (payload.get("note") or "").strip()
        if not change:
            return jsonify({"error": "missing change"}), 400
        try:
            entry = ctx.store.watchlist_add(change, note, limit=cfg.max_watchlist)
        except ValueError as exc:
            return jsonify({"error": str(exc)}), 400
        ctx.state.request_refresh()
        return jsonify(entry), 201

    @app.route("/<user>/api/watchlist/<int:number>", methods=["DELETE"])
    def watchlist_remove(user: str, number: int):
        blocked = _reject_write()
        if blocked:
            return blocked
        ctx, resp = resolve_or_404(user)
        if resp:
            return resp
        if not ctx.store.watchlist_remove(number):
            return jsonify({"error": "not on watchlist"}), 404
        ctx.state.request_refresh()
        return jsonify({"ok": True})

    # Convenience for form-posts without JS fetch (progressive enhancement).
    @app.route("/<user>/watchlist/add", methods=["POST"])
    def watchlist_add_form(user: str):
        blocked = _reject_write()
        if blocked:
            return blocked
        ctx, resp = resolve_or_404(user)
        if resp:
            return resp
        change = (request.form.get("change") or "").strip()
        note = (request.form.get("note") or "").strip()
        try:
            ctx.store.watchlist_add(change, note, limit=cfg.max_watchlist)
            ctx.state.request_refresh()
        except ValueError as exc:
            return ("", 303, {"Location": url_for("index", user=user, werr=str(exc))})
        return ("", 303, {"Location": url_for("index", user=user)})

    # ---- Timeline --------------------------------------------------------------

    def _history() -> History:
        if not history_holder:
            with registry_lock:
                if not history_holder:
                    history_holder.append(History(cfg.data_dir))
        return history_holder[0]

    def _me(ctx: UserCtx) -> tuple[int | None, tuple]:
        """The board's account id and its @-mention aliases."""
        me = ctx.fetcher._me
        if me:
            return me.get("_account_id"), (me.get("username", ""), me.get("email", ""),
                                           me.get("name", ""))
        acct = _history().board(ctx.username).get("account_id")
        snap = (ctx.state.snapshot or {}).get("self") or {}
        return acct or snap.get("account_id"), (snap.get("username", ""), "", snap.get("name", ""))

    def _run_timeline_sync(ctx: UserCtx) -> None:
        tl = ctx.timeline

        def on_progress(phase: str, done: int, total: int) -> None:
            with tl.lock:
                tl.progress = {"phase": phase, "done": done, "total": total}

        try:
            watch = [e["number"] for e in ctx.store.load_watchlist()]
            result = sync_board(ctx.fetcher, _history(), cfg, ctx.username, watch,
                                progress=on_progress)
            with tl.lock:
                tl.result = result
                tl.error = "; ".join(result["errors"][:3]) or None
        except Exception as exc:  # noqa: BLE001 - shown on the tab, history stays
            log.exception("timeline sync failed for %s", ctx.username)
            with tl.lock:
                tl.error = str(exc)
        finally:
            with tl.lock:
                tl.running = False
                tl.progress = None
                tl.finished_at = time.time()

    def _claim_timeline(ctx: UserCtx) -> bool:
        """Whether a Timeline sync may start now (none running, the last
        one not within the floor); if so it is marked running."""
        tl = ctx.timeline
        with tl.lock:
            if tl.running or time.time() - tl.finished_at < cfg.timeline_min_sync_seconds:
                return False
            tl.running = True
            tl.error = None
            return True

    def _timeline_if_due(ctx: UserCtx) -> None:
        """After a board refresh, in the refresher's thread."""
        if _claim_timeline(ctx):
            _run_timeline_sync(ctx)

    def _start_timeline(ctx: UserCtx) -> bool:
        if not _claim_timeline(ctx):
            return False
        threading.Thread(target=_run_timeline_sync, args=(ctx,),
                         name=f"gd-timeline-{ctx.username}", daemon=True).start()
        return True

    @app.route("/<user>/api/timeline/sync", methods=["POST"])
    def timeline_sync(user: str):
        blocked = _reject_write()
        if blocked:
            return blocked
        ctx, resp = resolve_or_404(user)
        if resp:
            return resp
        started = _start_timeline(ctx)
        return jsonify({"started": started, "running": ctx.timeline.running}), 202 if started else 200

    def _timeline_status(ctx: UserCtx) -> dict:
        tl = ctx.timeline
        with tl.lock:
            out = {"running": tl.running, "progress": tl.progress, "error": tl.error,
                   "result": tl.result}
        if not out["running"]:
            me, aliases = _me(ctx)
            if me:
                watch = {e["number"] for e in ctx.store.load_watchlist()}
                feed = build_feed(_history(), ctx.username, me, aliases=aliases, watch=watch,
                                  days=1, owner_only_tags=tuple(cfg.owner_only_tags),
                                  gerrit_url=cfg.gerrit_base_url)
                out["unread"] = feed["unread_count"]
        return out

    @app.route("/<user>/api/timeline/status")
    def timeline_status(user: str):
        ctx, resp = resolve_or_404(user)
        if resp:
            return resp
        return jsonify(_timeline_status(ctx))

    @app.route("/<user>/api/timeline/read", methods=["POST"])
    def timeline_read(user: str):
        blocked = _reject_write()
        if blocked:
            return blocked
        ctx, resp = resolve_or_404(user)
        if resp:
            return resp
        payload = request.get_json(silent=True)
        if not isinstance(payload, dict):
            return jsonify({"error": "JSON body expected"}), 400
        upto = payload.get("upto")
        if not isinstance(upto, str) or not _TS_RE.match(upto):
            return jsonify({"error": "upto must be 'YYYY-MM-DD HH:MM:SS'"}), 400
        if payload.get("all"):
            _history().mark_all_read(ctx.username, upto)
            return jsonify({"ok": True})
        change = payload.get("change")
        if not isinstance(change, int) or change <= 0:
            return jsonify({"error": "change must be a change number"}), 400
        if payload.get("unread"):
            # upto is then the card's earliest event: it and what follows is unread
            before = (datetime.datetime.strptime(upto, "%Y-%m-%d %H:%M:%S")
                      - datetime.timedelta(seconds=1)).strftime("%Y-%m-%d %H:%M:%S")
            _history().mark_unread(ctx.username, change, before)
        else:
            _history().mark_read(ctx.username, change, upto)
        return jsonify({"ok": True})

    @app.route("/<user>/timeline")
    def timeline(user: str):
        ctx, resp = resolve_or_404(user)
        if resp:
            return resp
        me, aliases = _me(ctx)
        if not me:
            return '<p class="tl-loading">The first check of Gerrit is still running.</p>'
        before = request.args.get("before")
        if before and not _DATE_RE.match(before):
            before = None
        view = "date" if request.args.get("view") == "date" else "new"
        default_days = 3 if (before or view == "date") else 2
        try:
            days = min(31, max(1, int(request.args.get("days", default_days))))
        except ValueError:
            days = default_days
        watch = {e["number"] for e in ctx.store.load_watchlist()}
        feed = build_feed(_history(), ctx.username, me, aliases=aliases, watch=watch,
                          tz=request.args.get("tz", "UTC")[:64], days=days, before=before,
                          owner_only_tags=tuple(cfg.owner_only_tags),
                          gerrit_url=cfg.gerrit_base_url, view=view)
        return render_template("_timeline.html", feed=feed,
                               only_days=request.args.get("only") == "days")

    def _change_with_comments(ctx: UserCtx, number: int) -> tuple[dict | None, dict | None]:
        """A change (as the board's refresh cached it, else fetched once) and
        its comments (fetched once per version of the change).  None when
        this instance does not serve it -- the same answer for "no such
        change", so no other change can be probed through here."""
        cache = ctx.fetcher.cache
        change = cache.latest(number)
        if change is None:
            change, _status = ctx.fetcher.fetch_change_status(number)
        if not change:
            return None, None
        if ((cfg.projects and change.get("project") not in cfg.projects)
                or (not cfg.show_private and change.get("is_private"))):
            return None, None
        if not change.get("total_comment_count"):
            return change, {}
        return change, ctx.fetcher.comments(number, change.get("meta_rev_id"))

    @app.route("/<user>/timeline/change")
    def timeline_change(user: str):
        """One change's History (for its row on the board), from its creation."""
        ctx, resp = resolve_or_404(user)
        if resp:
            return resp
        me, aliases = _me(ctx)
        try:
            number = int(request.args.get("change", ""))
        except ValueError:
            return "change must be a number", 400
        if not me:
            return '<p class="tl-muted">The first check of Gerrit is still running.</p>'
        try:
            change, comments = _change_with_comments(ctx, number)
        except Exception as exc:  # noqa: BLE001 - Gerrit away: say so in the row
            log.warning("history of %s failed: %s", number, exc)
            return '<p class="tl-muted">Gerrit did not answer; try again in a moment.</p>'
        if change is None:
            return '<p class="tl-muted">This change is not available here.</p>'
        watch = {e["number"] for e in ctx.store.load_watchlist()}
        hist = change_history(change, comments, me, aliases=aliases, watch=watch,
                              tz=request.args.get("tz", "UTC")[:64],
                              owner_only_tags=tuple(cfg.owner_only_tags),
                              gerrit_url=cfg.gerrit_base_url)
        return render_template("_timeline_change.html", hist=hist)

    @app.route("/<user>/timeline/thread")
    def timeline_thread(user: str):
        """A comment's whole thread, from the timeline history (no Gerrit call)."""
        ctx, resp = resolve_or_404(user)
        if resp:
            return resp
        try:
            number = int(request.args.get("change", ""))
        except ValueError:
            return "change must be a number", 400
        comment = request.args.get("comment", "")[:200]
        h = _history()
        thread = []
        if number in h.board_change_numbers(ctx.username):
            thread = thread_of(h.change_comments(number), comment)
        if not thread:
            # a change's History on the board: its comments from the cache
            try:
                change, comments = _change_with_comments(ctx, number)
            except Exception:  # noqa: BLE001
                change, comments = None, None
            if change is not None:
                thread = thread_of(flat_comments(comments), comment)
        tz = request.args.get("tz", "UTC")[:64]
        try:
            zone = ZoneInfo(tz)
        except Exception:  # noqa: BLE001
            zone = ZoneInfo("UTC")
        for c in thread:
            when = datetime.datetime.strptime(c["ts"], "%Y-%m-%d %H:%M:%S").replace(
                tzinfo=datetime.timezone.utc).astimezone(zone)
            c["when"] = when.strftime("%a %d %b %H:%M")
        return render_template("_timeline_thread.html", thread=thread, current=comment)

    @app.route("/<user>/timeline/hidden")
    def timeline_hidden(user: str):
        """What one Timeline card left out, each with the reason."""
        ctx, resp = resolve_or_404(user)
        if resp:
            return resp
        me, aliases = _me(ctx)
        try:
            number = int(request.args.get("change", ""))
        except ValueError:
            return "change must be a number", 400
        since = request.args.get("since", "")
        until = request.args.get("until", "")
        if not me or not _TS_RE.match(since) or (until and not _TS_RE.match(until)):
            return "since/until must be 'YYYY-MM-DD HH:MM:SS'", 400
        watch = {e["number"] for e in ctx.store.load_watchlist()}
        events = info = None
        if request.args.get("full") == "1":
            # a change's History on the board: from the cached change, not the timeline history
            change, comments = _change_with_comments(ctx, number)
            if change is None:
                return render_template("_timeline_hidden.html", items=[])
            events = extract_events(change, comments)
            for ev in events:
                ev["change"] = number
            info = timeline_change_info(change)
            info["floor_role"] = "cc"   # as change_history: the whole story
        items = hidden_events(_history(), ctx.username, me, number, since, until,
                              aliases=aliases, watch=watch,
                              tz=request.args.get("tz", "UTC")[:64],
                              owner_only_tags=tuple(cfg.owner_only_tags), events=events, info=info)
        return render_template("_timeline_hidden.html", items=items)

    @app.route("/<user>/export")
    def export(user: str):
        ctx, resp = resolve_or_404(user)
        if resp:
            return resp
        with ctx.state.lock:
            snapshot = ctx.state.snapshot
        if snapshot is None:
            return jsonify({"error": "no snapshot yet"}), 503
        html = render_template(
            _template("dashboard.html"), snapshot=snapshot, refreshing=False,
            error=None, form_error="", static_mode=True,
            gerrit_url=cfg.gerrit_base_url, user=user,
        )
        return html, 200, {
            "Content-Type": "text/html; charset=utf-8",
            "Content-Disposition": "attachment; filename=dashboard.html",
        }

    return app
