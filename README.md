# LLM Code and Review Tools

CLI tools designed for LLM agents to interact with code review,
CI, issue tracking, and crash analysis systems.

## Tools

| Tool | Command | Purpose |
|------|---------|---------|
| **Gerrit CLI** | `gerrit` / `gc` | Gerrit code review -- comments, replies, reviewer management, patch series, Maloo triage |
| **lreview** | `lreview` | Parallel AI patch reviews -- runs the review-prompts analysis headless on N Gerrit changes, posts results |
| **JIRA** | `jira` | JIRA issue tracking -- get, search, comment, create, transition |
| **Maloo** | `maloo` | Lustre CI test results -- failures, retests, bug linking |
| **Jenkins** | `jenkins` | Jenkins build server -- build status, console logs, retriggers |
| **Janitor** | `janitor` | Gerrit Janitor test results (separate from Maloo/enforced CI) |
| **Lustre Crash** | `lustre-crash` | Crash dump analysis using drgn, with structured JSON output |
| **Gerrit Dashboard** | `gerrit-dashboard` | Per-user "what needs my attention?" web dashboard -- ranked triage, @-mention tracking, watchlist with CI state ([details](gerrit_dashboard/README.md)) |

Shared utilities live in `llm_tool_common/`.

### lreview in one minute

`lreview` reviews Gerrit changes with AI and posts the findings as
inline review comments. Each change is reviewed by a headless agent
process — Claude Code by default; codex, auggie, cursor, gemini, and
opencode are also
supported (`--agent`; currently only claude is verified as working,
the others are best-effort) — running the
[review-prompts](https://github.com/verygreen/review-prompts/)
`review-core.md` deep-dive regression analysis in its own git
worktree, pinned to the change's current patchset; results (`gerrit-review-*.json`, logs, `summary.json`) land
in `lreview-results/` inside this checkout (`--results-dir` /
`$LREVIEW_RESULTS_DIR` to change), and posting goes through gerrit-cli with an
`[AI review - <model>]` prefix, guarded against double-posting.

```bash
lreview setup                                    # guided first-time setup
lreview run --repo lustre-release 64086 64087    # review (5 parallel, opus)
lreview post                                     # post findings after inspection
lreview run --repo lustre-release --post 64086   # or review + post in one go
lreview run --mode light --repo lustre-release 64086  # cheap single-pass review
lreview run --repo lustre-release --last 3      # or review the newest 3
                                                # local commits, no Gerrit
lreview run --chat 64086                        # review, then discuss it
lreview chat 64086                              # discuss an earlier review
```

Live colored status with per-review token counter while running;
`-j N` for concurrency, `--model sonnet|fable` to switch models,
`--mode light` for a cheap single-pass review (light artifacts are
`-light`-suffixed and never overwrite full-review results).
Details: [lreview/README.md](lreview/README.md).

### Bundled submodules

- **review-prompts** -- the AI review prompts lreview runs
  (verygreen/review-prompts, `lustre-dev` branch). Initialized by
  `./install.sh`; lreview finds it automatically.
- **lustre-drgn-tools** -- drgn-based Lustre vmcore analysis
  (`lustre_triage.py`, `obd_devs.py`, `ldlm_dumplocks.py`, etc.).
  Separate repo bundled as a git submodule. Requires drgn;
  `./install.sh` sets it up automatically, or run
  `lustre-drgn-tools/install-drgn.sh` manually.

### Beta / experimental

- **patch_shepherd** -- automated patch series monitoring
  (`gerrit watch`). Not yet suitable for general use.

## Releases

Each GitHub release ships **one wheel for the entire toolkit**. The
wheel version matches the release tag. Each tool keeps its own
`--version` and `CHANGELOG.md`, so a Jira fix leaves Gerrit's version
unchanged. In a git checkout every commit to a tool counts as a patch
step (`gerrit-dashboard 0.7.5_g<sha>`); a release moves each changed tool
one minor step (`0.8.0`). The release includes a `versions.json`
inventory and SHA-256 checksums.

Maintainers can publish at any time with `make release` or **Actions →
Release → Run workflow** on `main`. Set `VERSION=1.0.0` to choose the
bundle version. Only an explicit step such as `STEPS="lreview:major"`
raises a tool's major version.

Set the repository variable `RELEASE_INTERVAL_DAYS` to enable periodic
snapshots. Each snapshot updates the changed tools' versions and
changelogs in `main` and saves the tested wheel in Actions without a tag.
The next public release includes the notes from all pending snapshots.
See [Releasing the tools](RELEASING.md) for setup and version rules.

## Install

### Fixed release

Download the wheel from [GitHub Releases](https://github.com/lustre-tools/llm_code_and_review_tools/releases).
Use a separate virtual environment with Python 3.11 or newer. For example,
to install the entire toolkit from release `v1.0.0`, run

```bash
python3 -m venv ~/.venvs/llm-tools
source ~/.venvs/llm-tools/bin/activate
python -m pip install ./llm_code_and_review_tools-1.0.0-py3-none-any.whl
gerrit --version
jira --version
lreview --version
```

Pip resolves the external Python dependencies. For vmcore analysis on
Linux, append `[drgn]` to the wheel filename and quote the argument.
Use `lreview setup` to configure the agent and review prompts. This
installation stays at the selected release until you install another wheel.

### Git checkout with updates

```bash
./install.sh            # install all tools, or update them
./install.sh --update   # pull the latest from GitHub, then install
./install.sh --reinstall  # reinstall every tool, changed or not
./install.sh --uninstall
```

Running it again updates: a tool already installed from this checkout
with the version, dependencies and commands its `pyproject.toml`
declares is left alone, so only tools that changed go through pip.

**Staying up to date.** The core tools (`gerrit`/`gc`, `jira`,
`maloo`, `jenkins`, `janitor`, `lreview`, `pw-cli`, `release-priority`) check GitHub once a
day.
When `main` there is ahead of this checkout, a command run at a
terminal asks once a day:

```
A newer version of the LLM tools is available (local=3507cba, remote=8c1f2e4).

  [y] yes, update now
  [a] auto-update from now on (still checks daily)
  [n] not right now (asks again tomorrow)
  [x] don't ask again (stops checking for updates)
```

"y" runs `./install.sh --update`, then runs your command again on the
updated tools.
Scripts and agents (no terminal) are never prompted and never
updated: they get one line on stderr, at most daily, and stdout stays
clean JSON. `--update` refuses a checkout that is on another branch or
has local changes, so working on the tools themselves is never
disturbed, and the check stays quiet there too. The choice is kept in
`~/.config/llm-tools/config.json` (delete it to be asked again);
`LLM_TOOLS_NO_UPDATE_CHECK=1` turns the check off for a process.

Besides the Python tools, `./install.sh` also initializes git
submodules and installs drgn if missing (via
`lustre-drgn-tools/install-drgn.sh`, falling back to
`pip install drgn`).

On macOS the drgn/lustre-drgn-tools step is skipped: drgn ships no
macOS wheels, its source build uses Linux-only APIs, and the
required elfutils has no Homebrew bottle. vmcore analysis needs a
Linux host; `LLM_TOOLS_TRY_DRGN=1` forces the attempt anyway.

Per-tool: `cd <tool_dir> && pip install -e .`

Requires Python 3.11+.

**Externally managed Python (macOS Homebrew, newer distros):** when
the system Python refuses pip installs (PEP 668's
`externally-managed-environment` error), `./install.sh` offers to
create a virtual environment (default `<repo>/.venv`, path editable
at the prompt) and installs the tools into it. `./install.sh --venv
[PATH]` selects that non-interactively, and an existing `.venv` in
the repo is reused automatically on later runs (including
`--uninstall`). The tools' executables are then symlinked into
`~/.local/bin` (pipx-style), so they work from any shell **without
activating the venv** — activation is only needed for python-level
use. `--uninstall` removes those symlinks again.

To end up with the venv activated in your current shell, run the
installer sourced (works in zsh and bash):

```bash
source install.sh            # install + activate in this shell
```

(A normally-executed `./install.sh` is a child process and cannot
change your shell's environment; sourcing is what makes activation
possible.)

## Claude skills

This repo ships task-shaped Claude skills for the tools, in
`skills/`. `./install.sh` links them into `~/.claude/skills`
(a symlink each, so `git pull` updates them with the tools they
describe); `--skills` links them on their own and `--no-skills`
installs without them. A skill directory you wrote yourself is never
replaced -- the installer says so and skips it.

| Skill | Loads when |
|-------|------------|
| `lustre-ci-triage` | a change fails CI: maloo, jenkins, janitor, and what to retest |
| `gerrit-patch-workflow` | review comments, staged replies, series sessions, commit rules, deconflicting |
| `lreview-spin-cycle` | the local AI review pass before pushing, and when to stop |
| `lustre-crash-triage` | vmcore and LBUG analysis with lustre-crash and drgn |
| `jira-bug-research` | finding, filing and linking LU tickets |
| `lustre-debug-logs` | lctl debug masks, capturing and reading a dk log |

## Configuration

The installer sets all of this up for you. A first install walks through
every tool as soon as it finishes; later installs, run to update the
tools and skills, only show what is set up and ask about a tool only if
it was added since (the tools already asked about are listed in
`~/.config/llm-tools/asked`). To go through them again:

```bash
./install.sh --configure                      # every tool, one at a time
./install.sh --configure --only jira          # just one
./install.sh --configure --only jira-cloud    # the Atlassian Cloud one
./install.sh --status                         # what is set up, what is not
```

It says what each tool needs and where that credential comes from, then
takes an answer: Enter accepts the value in [brackets], `n` at the first
question leaves a tool for later, and `skip` at any prompt abandons just
that one. A tool you skip costs nothing until you use it. Answers are
written to `~/.config/<tool>/.env` at mode 0600 -- the same files
described below -- and each one is checked against its server as you
enter it, so a mistyped token is caught immediately rather than at the
first command.

Values you already have exported in your shell are offered as the
defaults, so pressing Enter writes down what you are already using --
which is what an agent, running without your shell, needs.

### More than one account

Each tool normally holds one set of credentials. A second set -- another
Gerrit login, a bot account, a Jira somewhere else -- goes in the same
file under an `[alias]` header, and `--user` selects it:

```bash
gerrit --user bot comments 12345
jira --user bot get LU-20002
maloo --user bot queue --status FAIL
jenkins --user bot jobs
```

`--user` takes either the alias or the account name inside the set, and
works before or after the subcommand. The installer offers to add one at
the end of `--configure`; `--status` lists what each tool has.

```ini
# ~/.config/gerrit-cli/.env

# the default set: what every command uses unless --user says otherwise
GERRIT_URL=https://review.whamcloud.com
GERRIT_USER=alice
GERRIT_PASS=her-http-password

[bot]
GERRIT_USER=lustre-bot
GERRIT_PASS=its-http-password
```

A named set inherits every key it does not repeat, so a second account on
the same server needs only the login -- `[bot]` above reaches the same
Gerrit as the default set. Files without any `[alias]` header are read
exactly as before.

Two details worth knowing:

- **jira** has no username of its own on a Server instance: the token is
  the whole login. Reach such a set by its alias, or give it a
  `JIRA_USER=` line, which is read only to make `--user` match. Cloud
  sets also match on `JIRA_CLOUD_EMAIL`. `--user` searches the
  `~/.jira-tool.json` instances too, so it reaches both stores; `-I` is
  unchanged.
- **jira** already used `--user` after a subcommand to mean something
  else -- `jira watch LU-1 --user alice` adds alice as a watcher -- so on
  that tool the credential flag must come before the subcommand, or be
  spelled `-U`, which works anywhere.

The rest of this section is the same configuration by hand.

### Gerrit

Credentials are optional for reading. `gc comments`, `info`, `search`,
`diff` and `series-status` work against a public Gerrit with only
`GERRIT_URL` set; replying, voting, pushing and anything else that
changes a patch needs `GERRIT_USER` and `GERRIT_PASS`.

Set environment variables directly or in a `.env` file. Variables
already in the environment always win, and only one file is read: the
first that exists of `$GERRIT_CLI_ENV_FILE`,
`~/.config/gerrit-cli/.env`, `/etc/gerrit-cli/.env`,
`/shared/support_files/.env` and `./.env`:

```bash
GERRIT_URL=https://review.whamcloud.com
GERRIT_USER=your-username
GERRIT_PASS=your-http-password
```

To get your HTTP password: log into Gerrit, go to
Settings > HTTP Credentials > Generate Password.

Optional: `GERRIT_SSH_USER` for SSH operations. If unset, the SSH
user is auto-discovered from `ssh://user@<gerrit-host>` URLs in
`git remote -v`, then from shell alias definitions, then from the
`GERRIT_USER=` entry in `~/.config/gerrit-cli/.env`; the
`GERRIT_USER` environment variable itself is not used. Under `--user`,
SSH operations log in as that set's `GERRIT_USER` instead, so a
fallback never acts as another account.

Verify: `gerrit info <any-change-url>`

### JIRA

There are two of these, and the installer asks for both in turn:
Whamcloud's Jira Server, where the LU tickets are, and then an
organisation's own Atlassian Cloud site, which is optional. They share
one `~/.config/jira-tool/.env` and differ in how they authenticate.

**Whamcloud (or any Jira Server / Data Center)** -- a bearer Personal
Access Token, no username:

```bash
JIRA_SERVER=https://jira.whamcloud.com
JIRA_TOKEN=your-personal-access-token
```

Create it under Jira > your avatar > Profile > Personal Access Tokens.
The token is optional for reading: `jira get`, `jira search` and
`jira comments` work against a public Jira with only `JIRA_SERVER` set.
Filing, commenting, linking and transitioning need it.

**Atlassian Cloud alongside it** -- basic auth, where the email is half
the credential, and the project keys say which issues live there:

```bash
JIRA_CLOUD_SERVER=https://yourorg.atlassian.net
JIRA_CLOUD_EMAIL=you@yourorg.com
JIRA_CLOUD_TOKEN=your-api-token
JIRA_CLOUD_PROJECTS=ACME,PROJ
```

Create the token at
https://id.atlassian.com/manage-profile/security/api-tokens. `jira`
picks the site from the project prefix of the issue key it is given:
`jira get ACME-12` goes to the Cloud site, `jira get LU-19740` to the
server above. Without `JIRA_CLOUD_PROJECTS` nothing ever routes and the
other three are inert.

**Multiple instances** -- `~/.jira-tool.json`:

```json
{
  "instances": {
    "onprem": {
      "server": "https://jira.example.com",
      "auth": {"type": "bearer", "token": "..."}
    },
    "cloud": {
      "server": "https://yourorg.atlassian.net",
      "auth": {"type": "basic", "email": "you@co.com", "token": "..."}
    }
  },
  "default": "onprem"
}
```

Auth types:
- **bearer** -- for on-prem JIRA Server/Data Center. Create a
  Personal Access Token in your JIRA profile settings.
- **basic** -- for Atlassian Cloud. Uses your email + an API
  token created at https://id.atlassian.com/manage-profile/security/api-tokens

Select instance with `jira -I cloud get EX-1234`, which always wins
over the `JIRA_CLOUD_PROJECTS` routing above. The two mechanisms are
separate: a project routed by prefix is served by a client built from
the `JIRA_CLOUD_*` variables, never from an instance in this file.

Verify: `jira get <any-issue-key>`

### Maloo

Maloo is the Lustre CI test results system at
testing.whamcloud.com.

```bash
MALOO_USER=your-username
MALOO_PASS=your-password
```

Verify: `maloo queue`

### Jenkins

Optional. Every read works anonymously against a Jenkins that allows
anonymous read (build.whamcloud.com does); credentials are needed only
by `jenkins abort` and `jenkins retrigger`.

```bash
JENKINS_URL=https://build.whamcloud.com
JENKINS_USER=your-username
JENKINS_TOKEN=your-api-token
```

To get your API token: log into Jenkins, go to your user
profile > Configure > API Token > Add new Token.

Verify: `jenkins jobs`

### lreview

Run `lreview setup` — it walks through the three prerequisites
(agent CLI on PATH, a clone of the review-prompts repo, the Gerrit
credentials above), offers to clone the prompts, and verifies the
credentials with a live read-only call. `lreview check` is the
non-interactive equivalent. Optional environment variables:

```bash
LREVIEW_MODEL='sonnet'                            # default model (default: opus)
LREVIEW_AGENT='claude'                            # agent backend: claude/codex/
                                                  # gemini/opencode (only claude
                                                  # verified)
LREVIEW_PREFIX='[Marc Bot - AI review - <model>]' # posted-message prefix;
                                                  # <model> is substituted
REVIEW_PROMPTS_DIR=~/review-prompts               # path to review-prompts clone
NO_COLOR=1                                        # disable colored output
```

### Other Tools

| Tool | Notes |
|------|-------|
| Janitor | No auth required; optional `JANITOR_URL` (default `https://testing.whamcloud.com/gerrit-janitor`) |
| Lustre Crash | No auth required |

## Telemetry

jira, gerrit, maloo, jenkins and lreview send an anonymous check-in
once a week to <https://llm-tools.mulberrytree.cc>, so we can tell
which tools and commands are used, how often they fail, and whether
people or AI agents run them. It carries:

| | |
|---|---|
| a random install ID | minted once, not derived from anything about the host |
| host facts | OS and version, architecture, WSL or not, Python |
| per tool used that week | its version, each command's run count split ok/fail, and how many runs came from a terminal (`human`), an AI coding agent (`agent`) or neither (`script`) |

Never sent: arguments, change numbers, issue keys, URLs, server or
user names, hostnames, paths, environment values or error messages.
A command is counted under its registered name; a mistyped one is just
a failed `invalid`. The server keeps a keyed hash of the source
address, never the address. The other tools send nothing.

```bash
llm-tools-telemetry show     # the exact JSON a check-in would send
llm-tools-telemetry status   # on/off, install ID, last send
llm-tools-telemetry off      # opt out
```

Off switches, in precedence order: `LLM_TOOLS_TELEMETRY=0` in the
environment (one command or CI job); `[telemetry]` `enabled = false` in
`/etc/llm-tools.conf` (every user on the host, and a user cannot undo
it); `llm-tools-telemetry off` (you). A host whose runs each start from
an empty home can make them one install by setting `install_id` (a
uuid4) and `state_dir` under `[telemetry]` in `/etc/llm-tools.conf`,
as with ltvm's `/etc/ltvm.conf`. The client is
`llm_tool_common/telemetry.py`.

## Timing

Separate from telemetry, and off by default: each run of a tool can
append one JSON line to a local file saying where its time went --
wall time, time spent waiting on each HTTP request and child process,
the tool's own time, request counts and bytes. Nothing is printed (an
agent reading the output never sees it) and nothing is sent. The line
keeps the command line so a slow run can be replayed; values of
secret-looking options (`--token`, `--password`) are replaced.

```bash
llm-tools-timing on                  # record every run (or LLM_TOOLS_TIMING=1)
LLM_TOOLS_TIMING=/path/runs.jsonl gc comments 12345   # one run, own file
llm-tools-timing summary --since 1d  # per command: runs, wall p50/p90, wait vs self
llm-tools-timing slowest -n 20       # the slowest runs and their command lines
llm-tools-timing endpoints           # per HTTP endpoint: calls, latency, size
llm-tools-timing off
```

`LLM_TOOLS_TIMING` wins over the setting: `0` off, `1` the default file
(`~/.local/state/llm-tools/timing.jsonl`, rotated at 20 MB), anything
else a file path. The client is `llm_tool_common/timing.py`, hooked in
where telemetry is, so every tool that counts in telemetry can be timed.

## Output Format

All tools output raw JSON by default (no envelope). Use `--envelope`
for the full `{ok, data, meta}` wrapper. Use `--pretty` for
human-readable formatted output. Exception: `lreview` is an
operator-facing orchestrator and prints human-readable colored output.

```json
{"ok": true, "data": {...}, "meta": {"tool": "jira", "command": "issue.get"}}
```

Exit codes: 0=success, 1=general error, 2=auth, 3=not found,
4=invalid input, 5=network.

## Project Structure

```
llm_code_and_review_tools/
├── gerrit_cli/          # Gerrit code review CLI
├── lreview/             # Parallel AI patch reviews (review-prompts)
├── review-prompts/      # AI review prompts (submodule)
├── jira_tool/           # JIRA issue tracking CLI
├── maloo_tool/          # Maloo CI results CLI
├── jenkins_tool/        # Jenkins build server CLI
├── janitor_tool/        # Gerrit Janitor results CLI
├── lustre_crash/        # Crash dump analysis CLI (lustre-crash)
├── patch_shepherd/      # Patch series monitoring (beta)
├── lustre-drgn-tools/   # drgn vmcore analysis (submodule)
├── llm_tool_common/     # Shared utilities
├── install.sh           # Unified installer
└── pyproject.toml       # Test configuration
```

## Development

```bash
./install.sh                       # Install all tools (editable/dev mode)
cd <tool_dir> && pip install -e .  # Or install a single tool in dev mode
make unit-test                     # Run every tool's offline tests
cd <tool_dir> && pytest            # Or one tool's
```

Code style: dataclasses, type hints, functions under ~60 lines,
tests for new functionality. See CLAUDE.md for agent instructions.

## License

BSD 2-Clause. See [LICENSE](LICENSE).
