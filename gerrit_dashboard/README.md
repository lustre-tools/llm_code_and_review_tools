# gerrit-dashboard

A "what needs my attention?" dashboard for a Gerrit server running the
Lustre CI (review.whamcloud.com by default). It replaces the stock Gerrit
dashboard as a daily overview: an attention-ranked triage list, a watchlist
with CI state, and per-role sections (my patches / patches I carry for
others / reviews I owe). **Strictly read-only against Gerrit** — the tool
only ever issues GETs, and never votes, comments or stars.

Why it exists: Gerrit tells you what changed, not what you should do next.
This reads the CI bots' comments (jenkins builds, Maloo test sessions, the
gerrit janitor, checkpatch) and the review labels, then ranks everything by
what is actually blocking you.

## Quick start

The repository's `install.sh` installs the dashboard along with the
other tools (the sibling `gerrit_cli` package is the only non-PyPI
dependency — never `pip install gerrit-cli` from PyPI, an unrelated
project owns that name there):

```bash
./install.sh                              # venv + all tools, dashboard included
export GERRIT_URL=https://review.whamcloud.com
export GERRIT_USER=<your-gerrit-username>
export GERRIT_PASS=<HTTP password from Gerrit ▸ Settings ▸ HTTP Credentials>
gerrit-dashboard serve                    # http://127.0.0.1:1055
```

Open `/<gerrit-username>/` for a board; the bare `/` redirects to
`GD_DEFAULT_USER` (defaults to the credential's own account). Account ids
work too and redirect to the canonical username. A board is created lazily
on first visit, with its own watchlist, hidden list, settings and snapshot
under `data/users/<user>/`.

All fetching uses the configured credentials, so any account's board can be
viewed; Gerrit stars are self-only and appear only on the credential
owner's board. **There is no authentication** — anyone who can reach the
page can view any board and edit its watchlist. Put basic-auth in front of
it if that matters for your deployment.

A refresh covers the board and then its Timeline, with one progress bar.
It runs when you press Refresh, and when you open the page if the board's
data is older than five minutes (`GD_REFRESH_ON_OPEN_SECONDS`; the
Timeline part then runs at most once a minute). It fetches in full only
the changes that moved, so a refresh with nothing new is a handful of
list queries. There is no timed auto-refresh by default; coming back to the
page's browser tab counts as opening it, and the Refresh button turns into
"Out of date · refresh" when the data is older than 15 minutes. Refreshes
of a board are serialised and rate-capped, so holding the button down
cannot amplify into Gerrit load.

New data updates the page in place, never reloading it: the page sends
the fingerprints of the rows, groups and sections it shows, and the server
answers with only the ones that changed (`board_diff.py`). Open rows,
the scroll position, the tab and the filters stay; rows that are new or
changed get a short highlight. Ages ("3h") are drawn by the browser and
are not part of a fingerprint.

Other commands:

```bash
gerrit-dashboard refresh [--user X]                  # one-shot fetch, no server
gerrit-dashboard snapshot -o out.html [--user X]     # static HTML export
gerrit-dashboard snapshot --cached -o out.html       # re-render without fetching
```

## What the sections mean

- **Timeline** (the default tab) — what happened on your changes, the
  way Gerrit's email would tell you, minus the bot churn, so it can
  replace those emails. It follows Gerrit's own notify rules, by your
  role on the change at the time (owner, reviewer, CC, star, watchlist):
  a person's reply reaches everyone on it, nothing on a WIP change before
  its review starts, nothing for hashtags or topics. Tools that post to
  the owner only are named by their message tag (`GD_OWNER_ONLY_TAGS`),
  since Gerrit does not record a poster's notify choice.

  On top of that: CI bots show their vote ("Maloo −1", "jenkins +1");
  a failure is an escalation on your own or a carried change until the
  same bot's later run says otherwise. A vote counts while it stands —
  the same person voting again replaces it, a new patch set drops what it
  does not copy — and is struck through when it no longer does. AI review
  and agent accounts are one folded line, the AI review's findings
  counted ("1 defect, 2 minor"). Patch-Lock and other labels that are not
  votes are grey marks. Messages without a vote are counted as "+N
  hidden"; opening that lists each with why it was left out.

  "What's new" groups what you have not read by how much it concerns you
  (mentions, replies in your threads, being added, your patches; then
  changes you review or are CC'd on); "By date" is one timeline, newest
  first, back to any day (a date picker and jump buttons in a sticky
  bar). A card is two lines and opens where someone wrote something; each
  comment opens its whole thread; "state" flips a card to the change's
  row from the board. Read/unread is a toggle. The filter box and the
  branch menu apply. Keys: `j`/`k` move, `e` expand, `o` open in Gerrit,
  `x` read/unread, `s` state, `X` mark all read.

  The page asks for a sync when it is opened: one query for the board's
  changes updated since the last sync (no options, a few KB), then the
  full change only for those whose `meta_rev_id` moved, and their
  comments only when the comment count moved — at most two requests at
  a time, and not more than once a minute per board. A new board starts
  5 days back; one opened again within 14 days catches up on the gap,
  after longer it starts afresh. What it learns is kept in
  `timeline.sqlite` in the data directory, shared by the boards. It is
  the dashboard's own record; Gerrit's event stream is not used.
- **History**, in every row of every section — the change's whole story
  since it was created, by day, with the Timeline's entries, including
  what happened before you joined. The change comes from the cache the
  refresh keeps; its comments are fetched once per version of the change.
- **Needs your action** — everything P0/P1, deduped across roles, one
  why-line each. Signals older than a week collapse into "longstanding" so
  fresh problems stay visible. P0: build failed, enforced tests failed,
  needs rebase (checkpatch "cannot be cherry-picked"), janitor "failures
  unique to this patch", a Code-Review -1 from any bot (with the bot's
  reason). P1: unresolved review threads where the last word
  isn't yours, a human -1 on your patch, a new patchset that wiped out your
  -1 on someone else's.
- **Watchlist** — a local list (add a change number or URL, plus a note)
  showing build/test state, failed enforced tests with Maloo session links,
  and retest status. Replaces keeping browser tabs open; merged entries say
  so, so you can prune them.
- **My patches** — grouped: Failed / Feedback / In CI / Needs reviewers /
  Waiting on reviewers / Landing queue / Parked (WIP or your own -1).
- **Carrying** — open changes owned by others where you are the current
  uploader, committer or author (you rebased or adopted them), so their CI
  is effectively yours to watch.
- **Reviews** — Re-review needed (new patchset since your vote; a lost
  **-1** ranks first, since Gerrit silently drops outdated votes), Awaiting
  your review (CI-green first), not-green-yet, and already-voted.

Status slots per row: `B` build (jenkins vote + message), `J` janitor
initial testing, `T` tests (the Maloo vote is the aggregate; per-session
detail is in the expanded row), `R n/m` non-owner +1/+2 count against the
review threshold. Gerrit's attention set is deliberately ignored — it only
works if everyone maintains it.

Times on the page (the header's "updated", the footer, the board index)
are shown in the viewer's own timezone, with the age next to them
("· 2h ago") kept current; without JavaScript they stay in UTC.

Whatever stops a change landing is shown on every row, not only on your
own patches: a red chip for a needed rebase, a bot's Code-Review -1, a
Verified veto or anyone's Code-Review -1 or -2 (build and test failures are the
`B`/`T` slots). On a change you review, are CC'd on or watch, it reads
"blocked on the owner: …", and a review request on such a change says
what has to happen first.

## Configuration (environment, all optional)

| Var | Default | Meaning |
|-----|---------|---------|
| `GD_HOST` / `GD_PORT` | 127.0.0.1 / 1055 | bind address |
| `GD_DATA_DIR` | `<pkg>/data` | snapshots, caches, watchlists |
| `GD_DEFAULT_USER` | `GERRIT_USER` | board the bare `/` redirects to |
| `GD_REFRESH_SECONDS` | 0 | auto-refresh interval; 0 = manual only |
| `GD_REFRESH_ON_OPEN_SECONDS` | 300 | opening a board refreshes it (and its Timeline) when its data is older than this; 0 = only the Refresh button |
| `GD_MIN_REFRESH_SECONDS` | 30 | floor between two refreshes of one board |
| `GD_MAX_WATCHLIST` / `GD_MAX_HIDDEN` | 200 / 2000 | per-board list caps |
| `GD_MAX_USERS` | 20 | live boards kept in memory (LRU) |
| `GD_BOARDS` | *(any user)* | restrict which usernames get a board |
| `GD_PROJECTS` | *(all visible)* | project allowlist |
| `GD_COMMUNITY` | 0 | shorthand for `GD_PROJECTS=fs/lustre-release` |
| `GD_SHOW_PRIVATE` | 0 | include private changes (marked "private"); off, they are never fetched |
| `GD_NEXT_QUEUES` | `fs/lustre-release:master` | `project:branch` pairs whose `<branch>-next` staging branch marks a change as queued to land |
| `GD_VERIFIED_OVERRIDE` | *(none)* | emails whose Verified +1 stands in for a missing test-bot vote |
| `GD_BRANCH_COLORS` | *(none)* | `branch:token` tinting, e.g. `b2_15:tag,b2_16:run` (tokens: tag, run, ok, bad, warn, muted) |
| `GD_REVIEW_THRESHOLD` | 2 | distinct non-owner +1s a change needs |
| `GD_BACKPORT_REVIEW_THRESHOLD` | 1 | same, for backports (`Lustre-change:` trailer) |
| `GD_ACTION_RECENT_DAYS` | 7 | P0/P1 older than this → "longstanding" |
| `GD_NUDGE_DAYS` | 3 | CI-green + unreviewed age before "nudge reviewers" |
| `GD_STALE_DAYS` | 100 | "stalled" badge threshold |
| `GD_DEFAULT_THEME` | auto | first-visit theme: `auto` (the viewer's system), `light` or `dark`; viewers change it under Display |
| `GD_SITE_NAME` / `GD_SITE_HOME` | *(none)* | a "back to the parent site" link in the header |
| `GD_TLC_BRANDING` | 0 | TLC branding: the design system's app mark in the header and as the favicon, and its fonts (no Font choice then); applies to both designs |
| `GD_TIMELINE_BACKFILL_DAYS` | 5 | how far back a new board's timeline starts |
| `GD_TIMELINE_CATCHUP_DAYS` | 14 | a board opened again within this many days catches up on the gap; after longer it starts afresh (backfill days, last day new) |
| `GD_TIMELINE_MAX_FETCH` | 400 | most changes one sync fetches in full (the rest come with the next) |
| `GD_TIMELINE_MIN_SYNC_SECONDS` | 60 | floor between two syncs of one board |
| `GD_OWNER_ONLY_TAGS` | *(none)* | message tags of tools that notify only the owner (Gerrit does not record a poster's notify choice); such replies are left out for reviewers and CCs |

Gerrit credentials come from the gerrit-cli environment layering
(`GERRIT_URL` / `GERRIT_USER` / `GERRIT_PASS`, e.g. via a shell profile or
`~/.config/gerrit-cli/.env`).

### Restricting to public projects

If the credentials can read projects the instance should not serve, set
`GD_PROJECTS` (or `GD_COMMUNITY=1`). The allowlist is applied to the Gerrit
**queries**, not just to the rendering, so restricted changes are never
fetched; anything that still arrives by another path (a watchlist entry) is
dropped before enrichment and unwatched, with a message that does not
distinguish "not allowed here" from "does not exist". Give such an instance
its own `GD_DATA_DIR`.

Private changes are handled the same way, since the credentials can read
them but anyone who can reach the instance can open its boards: they are
left out of the queries (`-is:private`) and dropped, and unwatched, if a
watchlist entry fetches one, unless `GD_SHOW_PRIVATE=1`.

## Deployment

`create_app()` is a plain Flask factory:

```bash
gunicorn -w 1 -b 127.0.0.1:1055 'gerrit_dashboard.app:create_app()'
```

Use **one worker** — the background refresher lives in the web process.
Behind a reverse proxy the app honours `X-Forwarded-Proto/Host/Prefix`, so
it can be mounted under a path prefix. Alternatively run
`gerrit-dashboard refresh` from cron and serve `snapshot` exports as static
files.

## Data files (under `GD_DATA_DIR`, gitignored)

Per board, in `users/<username>/`:

- `snapshot.json` — last rendered state; the page serves instantly from it
  on start and it is stamped with the project allowlist it was built under.
- `enrich_cache.json` — per-change comment threads keyed by `meta_rev_id`,
  so an unchanged change costs no requests.
- `watchlist.json`, `hidden.json`, `settings.json` — your lists and
  preferences; safe to edit by hand.

## Development

```bash
python -m pytest tests/ -q     # offline, no credentials needed
```

Fixtures use verbatim bot-message shapes (jenkins build results, Maloo
enforced/optional verdicts, Autotest retests, checkpatch rebase refusals,
janitor unique-failure blocks) — the parsers are grammar-sensitive, so the
tests are the specification of what those messages look like. Dates in
fixtures are relative: the classifier has freshness boundaries, and
absolute dates rot.

Layout: `fetcher.py` (bulk queries + cached `/comments` enrichment),
`ci_parse.py` (bot-message parsers), `review_rules.py` (Code-Review gate),
`classify.py` (attention rules → snapshot), `app.py` (Flask + per-board
refreshers), `store.py` (per-user JSON files), `templates/dashboard.html`
(one page, no CDN). The look is the TLC design system, vendored in
`static/tlc/` (stylesheets, fonts, the display-settings script, the icon);
the templates' own CSS uses only its `--tlc-*` tokens, so light, dark and
high contrast come from the tokens alone. The vendored files are never
edited: `templates/_display_extras.html` adds a "Smallest" text size, a
Font choice (Hyperlegible, or the classic system font) and a Design switch
to the Display panel from outside. The Design switch is per viewer (the
`gd-design` cookie): "Classic" serves the pre-TLC templates kept in
`templates/classic/`. Both designs use the same Display menu
(`templates/_display_head.html`) and the same saved settings; in classic
it drops the Font and Contrast groups (one font, no high-contrast
palette), maps the theme onto the classic dark and light palettes, and
scales the px-based page for text size. A `snapshot` export inlines all of it, fonts included,
so the file stands alone.

A saved snapshot is only rendered by the code that wrote it: its schema
(`SNAPSHOT_SCHEMA` in `store.py`) is the layout number `SNAPSHOT_LAYOUT`
plus a digest of the package's Python source. After an update the old
snapshots are discarded and each board refreshes when it is first opened,
instead of the template failing on a key the old rows lack -- which is what
happened once when the layout number was not bumped by hand. Bump
`SNAPSHOT_LAYOUT` still when the layout changes; the digest is the net.
