#!/bin/bash
#
# Unified installer for LLM Code and Review Tools
# Installs: jira, gerrit-cli, maloo, jenkins, lustre-crash, janitor, lreview, pw-cli,
# release-priority, patchmap, test-agent and gerrit-dashboard
#
# Run it either way:
#   ./install.sh [OPTIONS]          # normal run
#   source install.sh [OPTIONS]     # same, then activates the venv
#                                   # in your current shell (zsh/bash)

# When sourced, run the installer as a child process and then activate
# the venv it used in the *current* shell — the one thing a child
# process cannot do itself. The early `return` also stops the shell
# from parsing the rest of this bash script.
_lct_sourced=0
if [ -n "${ZSH_VERSION:-}" ]; then
    case "${ZSH_EVAL_CONTEXT:-}" in *:file*) _lct_sourced=1 ;; esac
elif [ -n "${BASH_VERSION:-}" ]; then
    [ "${BASH_SOURCE[0]}" != "$0" ] && _lct_sourced=1
fi
if [ "$_lct_sourced" = 1 ] && [ -z "${INSTALL_SH_NO_MAIN:-}" ]; then
    if [ -n "${ZSH_VERSION:-}" ]; then
        _lct_script="${(%):-%x}"
    else
        _lct_script="${BASH_SOURCE[0]}"
    fi
    _lct_state="$(mktemp)"
    INSTALL_SH_VENV_FILE="$_lct_state" bash "$_lct_script" "$@"
    _lct_rc=$?
    _lct_venv=""
    [ -r "$_lct_state" ] && _lct_venv="$(cat "$_lct_state")"
    rm -f "$_lct_state"
    if [ "$_lct_rc" -eq 0 ] && [ -n "$_lct_venv" ] \
        && [ -f "$_lct_venv/bin/activate" ]; then
        . "$_lct_venv/bin/activate"
        echo ""
        echo "venv activated in your current shell: $_lct_venv"
    fi
    unset _lct_sourced _lct_script _lct_state _lct_venv
    return $_lct_rc
fi
unset _lct_sourced

set -e

# Colors
GREEN='\033[0;32m'
RED='\033[0;31m'
YELLOW='\033[1;33m'
NC='\033[0m'

# Colors are for a terminal: a redirected install log should not be full of
# escape sequences.  NO_COLOR is honoured too (https://no-color.org).
if [ ! -t 1 ] || [ -n "${NO_COLOR:-}" ]; then
    GREEN=''
    RED=''
    YELLOW=''
    NC=''
fi

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

# Console scripts our packages install (used for ~/.local/bin symlinks
# when installing into a venv, and for cleanup on uninstall)
TOOL_BINS="jira gerrit gerrit-cli gc maloo jenkins janitor lustre-crash lreview pw-cli release-priority patchmap test-agent llm-tools-telemetry"

usage() {
    echo "Usage: $0 [OPTIONS]"
    echo "       source $0 [OPTIONS]   (activates the venv in your shell)"
    echo ""
    echo "Install LLM code and review tools (jira, gerrit-cli, maloo, jenkins, lustre-crash, janitor, lreview, pw-cli, release-priority, patchmap, test-agent, gerrit-dashboard)"
    echo ""
    echo "Options:"
    echo "  --help, -h     Show this help message"
    echo "  --uninstall    Uninstall all tools"
    echo "  --update       Pull the latest tools from GitHub (fast-forward"
    echo "                 of main), then install what changed. Refuses on"
    echo "                 another branch or with local changes. The tools"
    echo "                 offer this themselves once a day when GitHub is"
    echo "                 ahead (LLM_TOOLS_NO_UPDATE_CHECK=1 turns that off)"
    echo "  --configure    Walk through the credentials the tools need:"
    echo "                 what each one is for, where to get it, and"
    echo "                 \"not now\" as an answer. Writes only"
    echo "                 ~/.config/<tool>/.env, mode 0600. A first"
    echo "                 install walks through it by itself; later"
    echo "                 installs ask only about tools added since."
    echo "  --only TOOL    Configure just one tool (gerrit, jira,"
    echo "                 jira-cloud, maloo, jenkins); repeatable"
    echo "  --reconfigure  Prompt for values that are already set too"
    echo "  --no-verify    Do not check entered credentials against the"
    echo "                 server"
    echo "  --status       Show which tools have credentials configured"
    echo "  --no-configure Install without offering the credential walkthrough"
    echo "  --reinstall    Reinstall every tool, also those already up to date"
    echo "  --skills       Link this checkout's skills into ~/.claude/skills"
    echo "                 (and ~/.codex/skills if Codex is installed), then"
    echo "                 exit"
    echo "  --no-skills    Install without linking the skills"
    echo "  --with-ltvm    Also install ltvm from lustre-test-vms-v2, which"
    echo "                 Patch Watcher agents need to create test VMs"
    echo "  --doctor       Check whether this host can run Patch Watcher agents"
    echo "  --venv [PATH]  Install into a virtual environment (created if"
    echo "                 missing; default path: <repo>/.venv). Offered"
    echo "                 automatically when the system Python is"
    echo "                 externally managed (PEP 668, e.g. Homebrew)."
    echo ""
}

check_python() {
    for py in python3.12 python3.11 python3; do
        if command -v $py &> /dev/null; then
            version=$($py -c 'import sys; print(f"{sys.version_info.major}.{sys.version_info.minor}")')
            major=$(echo $version | cut -d. -f1)
            minor=$(echo $version | cut -d. -f2)
            if [ "$major" -ge 3 ] && [ "$minor" -ge 11 ]; then
                echo $py
                return 0
            fi
        fi
    done
    return 1
}

# True when pip installs with this interpreter would be refused by
# PEP 668 (marker file in the stdlib dir, and not already in a venv) —
# the "externally-managed-environment" error from Homebrew/Debian
# pythons.
is_externally_managed() {
    "$1" -c '
import os, sys, sysconfig
in_venv = sys.prefix != getattr(sys, "base_prefix", sys.prefix)
marker = os.path.join(sysconfig.get_path("stdlib"), "EXTERNALLY-MANAGED")
sys.exit(0 if (not in_venv and os.path.exists(marker)) else 1)'
}

# True when this interpreter can run pip. Rocky/RHEL ship pip as a
# separate package (python3.11-pip), so a new-enough python3.11 can have
# no pip at all; `python3.11 -m venv` still works and gives the venv a
# pip from the pip-wheel package python3.11-libs already depends on.
has_pip() {
    "$1" -m pip --version > /dev/null 2>&1
}

# Pick the interpreter for --configure and --doctor. Sets PYTHON.
#
# Those two called resolve_python with the still-unset $PYTHON, so the PEP 668
# probe ran the empty string ("line 99: : command not found") and the tool was
# then exec'd as `"" -m ...`, exiting 127. They do not want resolve_python
# either: it exists to decide where pip may install, and neither of these
# installs anything. Demanding a venv (which resolve_python does on any PEP 668
# host, and refuses to do without a tty) would make both documented setup
# commands unusable there. So: reuse a venv if one is already there, otherwise
# just take a new-enough python3.
require_runtime_python() {
    local venv="${VENV_PATH:-$SCRIPT_DIR/.venv}"
    if [ -x "$venv/bin/python" ]; then
        PYTHON="$venv/bin/python"
        return 0
    fi
    PYTHON=$(check_python) || {
        echo -e "${RED}Error: Python 3.11+ required${NC}"
        return 1
    }
}

# Resolve the interpreter to install with. Sets PYTHON and VENV_USED.
# An existing venv (default <repo>/.venv, or --venv PATH) is reused;
# otherwise, if the system Python is externally managed (or --venv was
# given), offer to create a venv — ssh-keygen style, with an editable
# path — and install into it.
resolve_python() {
    local base_py="$1"
    VENV_USED=""
    local venv="${VENV_PATH:-$SCRIPT_DIR/.venv}"

    if [ -x "$venv/bin/python" ]; then
        PYTHON="$venv/bin/python"
        VENV_USED="$venv"
        echo -e "${GREEN}✓${NC} Using existing virtual environment: $venv"
        return 0
    fi

    local needs_venv=""
    if ! has_pip "$base_py"; then
        needs_venv=nopip
    elif is_externally_managed "$base_py"; then
        needs_venv=pep668
    fi

    if [ "$VENV_FLAG" -eq 0 ] && [ -z "$needs_venv" ]; then
        PYTHON="$base_py"
        return 0
    fi

    if [ "$VENV_FLAG" -eq 0 ] && [ "$needs_venv" = nopip ]; then
        echo ""
        echo -e "${YELLOW}$base_py has no pip module${NC} (Rocky and RHEL ship it"
        echo "as a separate package). Installing into a virtual environment,"
        echo "which gets a pip of its own."
    elif [ "$VENV_FLAG" -eq 0 ]; then
        echo ""
        echo -e "${YELLOW}This Python is externally managed (PEP 668):${NC} pip refuses to"
        echo "install packages outside a virtual environment (typical for"
        echo "Homebrew Python on macOS and system Python on newer distros)."
        if [ ! -t 0 ]; then
            echo "Re-run interactively, or choose a venv up front:"
            echo "  ./install.sh --venv          # uses $venv"
            echo "  ./install.sh --venv PATH"
            return 1
        fi
        local answer
        read -r -p "Create a virtual environment for the tools? [Y/n] " answer || true
        case "$answer" in
            n|N|no|NO)
                echo "Aborted. To install manually into a venv of your choice:"
                echo "  $base_py -m venv $venv"
                echo "  $venv/bin/pip install -e <tool_dir>"
                return 1
                ;;
        esac
    fi

    if [ -z "$VENV_PATH" ] && [ -t 0 ]; then
        local answer
        read -r -p "Enter venv path [$venv]: " answer || true
        venv="${answer:-$venv}"
    fi

    echo "Creating virtual environment: $venv"
    "$base_py" -m venv "$venv" || {
        echo -e "${RED}Failed to create virtual environment at $venv${NC}"
        if [ "$needs_venv" = nopip ]; then
            local pkg
            pkg=$(basename "$base_py")
            echo "Give this Python a pip first, then re-run:"
            echo "  dnf install $pkg-pip    # or: apt install $pkg-venv"
        fi
        return 1
    }
    PYTHON="$venv/bin/python"
    VENV_USED="$venv"
    "$PYTHON" -m pip install -q --upgrade pip 2>/dev/null || true
}

# A child process can't activate a venv in the parent shell, so make
# activation unnecessary instead: symlink the tools' entry points into
# ~/.local/bin (the pipx approach) — they run from the venv without it
# being active.
link_venv_tools() {
    [ -n "$VENV_USED" ] || return 0
    local bin_dir="$HOME/.local/bin"
    mkdir -p "$bin_dir"
    local linked=""
    local t
    for t in $TOOL_BINS; do
        if [ -x "$VENV_USED/bin/$t" ]; then
            ln -sf "$VENV_USED/bin/$t" "$bin_dir/$t"
            linked="$linked $t"
        fi
    done
    # A command a package no longer installs leaves its link dangling.
    local link
    for link in "$bin_dir"/*; do
        [ -L "$link" ] && [ ! -e "$link" ] || continue
        case "$(readlink "$link")" in
            "$VENV_USED"/bin/*) rm -f "$link"; echo "  removed $link" ;;
        esac
    done
    [ -n "$linked" ] || return 0
    echo "Symlinked into $bin_dir (no venv activation needed):"
    echo " $linked"
    case ":$PATH:" in
        *":$bin_dir:"*) ;;
        *)
            echo -e "${YELLOW}note:${NC} $bin_dir is not on your PATH; add it:"
            echo "  export PATH=\"$bin_dir:\$PATH\""
            ;;
    esac
}

# Remove ~/.local/bin symlinks that point into the given venv
unlink_venv_tools() {
    local venv="$1"
    local bin_dir="$HOME/.local/bin"
    local t link target
    for t in $TOOL_BINS; do
        link="$bin_dir/$t"
        [ -L "$link" ] || continue
        target="$(readlink "$link")"
        case "$target" in
            "$venv"/*) rm -f "$link"; echo "  removed $link" ;;
        esac
    done
}

# Whether the tool in <dir> is already installed as the checkout declares
# it now: editable from this very directory, with the version, dependencies
# and commands of its pyproject.toml, and those dependencies present.  Any
# doubt answers "no", which only costs a reinstall.
tool_installed() {
    "$PYTHON" - "$1" <<'PY' 2>/dev/null
import json, re, sys, tomllib
from importlib import metadata
from pathlib import Path
from urllib.parse import unquote, urlparse

here = Path(sys.argv[1]).resolve()
project = tomllib.loads((here / "pyproject.toml").read_text())["project"]
dist = metadata.distribution(project["name"])

direct = json.loads(dist.read_text("direct_url.json") or "{}")
if not direct.get("dir_info", {}).get("editable"):
    sys.exit(1)
if Path(unquote(urlparse(direct.get("url", "")).path)).resolve() != here:
    sys.exit(1)
if dist.version != project.get("version"):
    sys.exit(1)

def norm(req):  # METADATA respells requirements: spacing, quoting
    return re.sub(r"[\s'\"]", "", req).lower()

wanted = sorted(norm(r) for r in project.get("dependencies", []))
have = sorted(r for r in map(norm, dist.requires or []) if ";extra==" not in r)
if wanted != have:
    sys.exit(1)
commands = {ep.name: ep.value for ep in dist.entry_points
            if ep.group == "console_scripts"}
if commands != project.get("scripts", {}):
    sys.exit(1)
for req in project.get("dependencies", []):
    metadata.distribution(re.split(r"[\s<>=!~;\[(]", req, maxsplit=1)[0])
PY
}

# Editable installs run from the source tree, and a pull leaves its bytecode
# stale until the first run rewrites it. Do that here, so the files a file
# integrity check sees after an update are the ones that stay.
precompile() {
    $PYTHON -m compileall -q "$1" > /dev/null 2>&1 || true
}

# install_tool <label> <dir>: pip-install the tool unless it is up to date.
install_tool() {
    local label="$1" dir="$2"
    echo ""
    if [ "${REINSTALL:-0}" != "1" ] && tool_installed "$dir"; then
        precompile "$dir"
        echo -e "${GREEN}✓${NC} $label up to date" \
            "($(sed -n 's/^version = "\(.*\)"/\1/p' "$dir/pyproject.toml" | head -1))"
        return 0
    fi
    echo "Installing $label..."
    $PYTHON -m pip install -q -e "$dir"
    precompile "$dir"
    echo -e "${GREEN}✓${NC} $label installed"
}

install_tools() {
    echo "========================================"
    echo "LLM Code and Review Tools - Installer"
    echo "========================================"
    echo ""

    # Check Python
    PYTHON=$(check_python) || {
        echo -e "${RED}Error: Python 3.11+ required${NC}"
        exit 1
    }
    resolve_python "$PYTHON" || exit 1
    echo -e "${GREEN}✓${NC} Found Python: $PYTHON"

    # Install llm_tool_common first (shared dependency)
    install_tool llm-tool-common "$SCRIPT_DIR/llm_tool_common"

    # Install jira_tool
    install_tool jira "$SCRIPT_DIR/jira_tool"

    # Install gerrit_cli
    # gerrit-cli's old name
    if "$PYTHON" -c 'import importlib.metadata as m; m.distribution("gerrit-comments")' \
            2>/dev/null; then
        $PYTHON -m pip uninstall -y gerrit-comments 2>/dev/null || true
    fi
    install_tool gerrit-cli "$SCRIPT_DIR/gerrit_cli"

    # Install gerrit_dashboard (needs gerrit_cli, installed just above)
    install_tool gerrit-dashboard "$SCRIPT_DIR/gerrit_dashboard"

    # Install maloo_tool
    install_tool maloo "$SCRIPT_DIR/maloo_tool"

    # Install jenkins_tool
    install_tool jenkins "$SCRIPT_DIR/jenkins_tool"

    # Initialize submodules
    echo ""
    echo "Initializing submodules..."
    (cd "$SCRIPT_DIR" && git submodule update --init --recursive 2>/dev/null || true)
    echo -e "${GREEN}✓${NC} submodules initialized"

    # Install lustre_crash
    install_tool lustre-crash "$SCRIPT_DIR/lustre_crash"

    # Install janitor_tool
    install_tool janitor "$SCRIPT_DIR/janitor_tool"

    # Install lreview
    install_tool lreview "$SCRIPT_DIR/lreview"
    # Seed the user's config once; never overwrite their edits.
    local lreview_cfg="${LREVIEW_CONFIG:-$HOME/.config/lreview/lreview-config.toml}"
    if [ -e "$lreview_cfg" ]; then
        echo "  Keeping existing $lreview_cfg (not overwritten)"
    else
        mkdir -p "$(dirname "$lreview_cfg")" &&
            cp "$SCRIPT_DIR/lreview/lreview-config.example.toml" "$lreview_cfg" &&
            echo "  Wrote $lreview_cfg (edit it to set lreview defaults)"
    fi

    # Install pw_cli
    # pw-cli's old name
    if "$PYTHON" -c 'import importlib.metadata as m; m.distribution("pw-retest")' \
            2>/dev/null; then
        $PYTHON -m pip uninstall -y pw-retest 2>/dev/null || true
    fi
    install_tool pw-cli "$SCRIPT_DIR/pw_cli"

    # Install release_priority (needs gerrit_cli)
    install_tool release-priority "$SCRIPT_DIR/release_priority"

    # Install patchmap (standard library only)
    install_tool patchmap "$SCRIPT_DIR/patchmap"

    # Install test-agent (runs a test hub's jobs on ltvm; needs ltvm to be useful)
    install_tool test-agent "$SCRIPT_DIR/test_agent"

    # Install drgn + lustre-drgn-tools
    if [[ "$(uname -s)" == "Darwin" && -z "${LLM_TOOLS_TRY_DRGN:-}" ]]; then
        # drgn ships no macOS wheels, its source build uses Linux-only
        # APIs (os.sched_getaffinity), and the required elfutils has no
        # Homebrew bottle — the install cannot succeed today.
        echo ""
        echo -e "${YELLOW}Skipping drgn/lustre-drgn-tools on macOS${NC} (drgn is effectively"
        echo "Linux-only: no macOS wheels, source build fails). It is only"
        echo "needed for vmcore analysis — use a Linux host for that, or"
        echo "set LLM_TOOLS_TRY_DRGN=1 to attempt the install anyway."
    elif [[ -d "$SCRIPT_DIR/lustre-drgn-tools" ]]; then
        echo ""
        echo "Installing drgn and lustre-drgn-tools..."
        if $PYTHON -c "import drgn" 2>/dev/null; then
            echo -e "${GREEN}✓${NC} drgn already installed"
        else
            echo "  Installing drgn..."
            if [[ -x "$SCRIPT_DIR/lustre-drgn-tools/install-drgn.sh" ]] \
                && "$SCRIPT_DIR/lustre-drgn-tools/install-drgn.sh"; then
                echo -e "${GREEN}✓${NC} drgn installed"
            elif $PYTHON -m pip install -q drgn; then
                echo -e "${GREEN}✓${NC} drgn installed via pip"
            else
                echo -e "${YELLOW}warning:${NC} drgn install failed" \
                    "(optional; only needed for lustre-drgn-tools)"
            fi
        fi
        echo -e "${GREEN}✓${NC} lustre-drgn-tools ready"
    fi

    echo ""
    echo "========================================"
    echo -e "${GREEN}Installation Complete!${NC}"
    echo "========================================"
    echo ""
    if [ -n "$VENV_USED" ]; then
        echo "Tools are installed in a virtual environment:"
        echo "  $VENV_USED"
        link_venv_tools
        if [ -n "${INSTALL_SH_VENV_FILE:-}" ]; then
            printf '%s\n' "$VENV_USED" > "$INSTALL_SH_VENV_FILE" \
                2>/dev/null || true
        else
            echo ""
            echo -e "${YELLOW}To activate the venv in this shell, run:${NC}"
            echo ""
            echo "  source $VENV_USED/bin/activate"
            echo ""
            echo "(or run 'source install.sh' next time to finish with it"
            echo "activated automatically; the ~/.local/bin symlinks above"
            echo "work without any activation)"
        fi
        echo ""
    fi
    echo "Installed tools:"
    echo "  jira            - JIRA issue tracking"
    echo "  gerrit          - Gerrit code review (also: gc)"
    echo "  maloo           - Maloo test results"
    echo "  jenkins         - Jenkins build server (no credentials needed to read)"
    echo "  lustre-crash    - Non-interactive crash dump analysis"
    echo "  janitor         - Gerrit Janitor test results"
    echo "  lreview         - Parallel AI patch reviews (kreview)"
    echo "  pw-cli          - Patch Watcher by Gerrit login: retest, shepherd, what a tag does"
    echo "  release-priority - A release's priority patches, and what is yours to do"
    echo "  patchmap        - Which agent session owns which patch and worktree"
    echo "  test-agent      - Lend this host's spare capacity to a Lustre test hub (ltvm)"
    echo ""
    echo "Verify installation:"
    echo "  jira --help"
    echo "  gerrit --help"
    echo "  maloo --help"
    echo "  jenkins --help"
    echo "  lustre-crash --help"
    echo "  janitor --help"
    echo "  lreview check"
    echo "  pw-cli whoami"
    echo "  release-priority whoami"
    echo "  patchmap show"
    echo "  test-agent --help"
    echo ""
    echo "See AGENTS.md for usage documentation."
}

uninstall_tools() {
    echo "========================================"
    echo "LLM Code and Review Tools - Uninstaller"
    echo "========================================"
    echo ""

    PYTHON=$(check_python) || {
        echo -e "${RED}Error: Python 3.11+ required${NC}"
        exit 1
    }

    # Uninstall from the venv the tools were installed into, if any
    local venv="${VENV_PATH:-$SCRIPT_DIR/.venv}"
    if [ -x "$venv/bin/python" ]; then
        PYTHON="$venv/bin/python"
        echo "Using virtual environment: $venv"
        echo "Removing ~/.local/bin symlinks into it..."
        unlink_venv_tools "$venv"
    fi

    echo "Uninstalling jira-tool..."
    $PYTHON -m pip uninstall -y jira-tool 2>/dev/null || true

    echo "Uninstalling gerrit-cli..."
    $PYTHON -m pip uninstall -y gerrit-cli 2>/dev/null || true
    $PYTHON -m pip uninstall -y gerrit-comments 2>/dev/null || true

    echo "Uninstalling maloo-tool..."
    $PYTHON -m pip uninstall -y maloo-tool 2>/dev/null || true

    echo "Uninstalling jenkins-tool..."
    $PYTHON -m pip uninstall -y jenkins-tool 2>/dev/null || true

    echo "Uninstalling janitor-tool..."
    $PYTHON -m pip uninstall -y janitor-tool 2>/dev/null || true

    echo "Uninstalling lreview..."
    $PYTHON -m pip uninstall -y lreview 2>/dev/null || true

    echo "Uninstalling pw-cli..."
    $PYTHON -m pip uninstall -y pw-cli 2>/dev/null || true
    $PYTHON -m pip uninstall -y pw-retest 2>/dev/null || true

    echo "Uninstalling release-priority..."
    $PYTHON -m pip uninstall -y release-priority 2>/dev/null || true

    echo "Uninstalling patchmap..."
    $PYTHON -m pip uninstall -y patchmap 2>/dev/null || true

    echo "Uninstalling test-agent..."
    $PYTHON -m pip uninstall -y test-agent 2>/dev/null || true

    echo "Uninstalling gerrit-dashboard..."
    $PYTHON -m pip uninstall -y gerrit-dashboard 2>/dev/null || true

    # Removing only the ~/.local/bin symlinks above left the editable install
    # itself in place: invisible, still importable, and dangling as soon as
    # the checkout it points at is deleted.
    echo "Uninstalling lustre-crash..."
    $PYTHON -m pip uninstall -y lustre-crash 2>/dev/null || true
    $PYTHON -m pip uninstall -y crash-tool 2>/dev/null || true

    echo "Uninstalling llm-tool-common..."
    $PYTHON -m pip uninstall -y llm-tool-common 2>/dev/null || true

    echo "Removing Claude skills..."
    uninstall_skills

    local lreview_cfg="${LREVIEW_CONFIG:-$HOME/.config/lreview/lreview-config.toml}"
    if [ -e "$lreview_cfg" ]; then
        echo ""
        echo "Kept your lreview config: $lreview_cfg"
        echo "  Remove it yourself if you no longer want it."
    fi

    echo ""
    echo -e "${GREEN}✓${NC} Python tools uninstalled"
    echo ""
}

install_ltvm() {
    # ltvm lives in its own repository; Patch Watcher agents shell out to it to
    # create the VMs they build and test in.
    local ltvm_repo="${LTVM_REPO:-$HOME/lustre-test-vms-v2}"
    echo ""
    echo "Installing ltvm..."
    if command -v ltvm >/dev/null 2>&1; then
        echo -e "${GREEN}\u2713${NC} ltvm already on PATH: $(command -v ltvm)"
        return 0
    fi
    if [ ! -d "$ltvm_repo" ]; then
        echo -e "${YELLOW}!${NC} lustre-test-vms-v2 not found at $ltvm_repo"
        echo "  Clone it, then re-run with --with-ltvm, or set LTVM_REPO."
        return 1
    fi
    # lustre-test-vms-v2 has no install.sh -- we looked for one that has never
    # existed, so --with-ltvm was a no-op on every host. Its documented
    # installer is `make install`, whose whole body is `sudo ./ltvm install`
    # (Makefile "install" target); calling that directly avoids also requiring
    # make.
    if [ ! -x "$ltvm_repo/ltvm" ]; then
        echo -e "${YELLOW}!${NC} $ltvm_repo/ltvm is missing or not executable"
        echo "  Check the clone is complete, or set LTVM_REPO."
        return 1
    fi
    # `ltvm install` writes /usr/local/bin and /etc, so it needs root.
    local elevate=""
    if [ "$(id -u)" -ne 0 ]; then
        if ! command -v sudo >/dev/null 2>&1; then
            echo -e "${YELLOW}!${NC} ltvm install needs root and sudo is not available"
            echo "  Run as root:  $ltvm_repo/ltvm install"
            return 1
        fi
        elevate="sudo"
    fi
    (cd "$ltvm_repo" && $elevate ./ltvm install) || return 1
    hash -r 2>/dev/null || true
    if ! command -v ltvm >/dev/null 2>&1; then
        echo -e "${YELLOW}!${NC} ltvm install finished but ltvm is still not on PATH"
        echo "  Expected /usr/local/bin/ltvm; check the output above."
        return 1
    fi
    echo -e "${GREEN}\u2713${NC} ltvm installed: $(command -v ltvm)"
}

install_cscope() {
    # Backs the lustre-cscope-nav skill: fast, non-semantic code
    # navigation with no build/compile step. Unlike some code-nav
    # tooling, cscope has no risky Recommends chain, so it's safe to
    # install unconditionally rather than gate behind a flag.
    if command -v cscope >/dev/null 2>&1; then
        return 0
    fi
    echo ""
    echo "Installing cscope (for the lustre-cscope-nav skill)..."
    if command -v apt-get >/dev/null 2>&1; then
        sudo apt-get install -y --no-install-recommends cscope \
            && echo -e "${GREEN}\u2713${NC} cscope installed" && return 0
    elif command -v dnf >/dev/null 2>&1; then
        sudo dnf install -y cscope \
            && echo -e "${GREEN}\u2713${NC} cscope installed" && return 0
    elif command -v brew >/dev/null 2>&1; then
        brew install cscope \
            && echo -e "${GREEN}\u2713${NC} cscope installed" && return 0
    fi
    echo -e "${YELLOW}!${NC} could not install cscope automatically" \
        "(no apt-get/dnf/brew found, or the install failed)"
    echo "  Install it by hand -- the lustre-cscope-nav skill needs it."
    return 1
}

# Credential setup is bash and needs no interpreter, no install and no
# network: it writes the same ~/.config/<tool>/.env files the CLIs already
# read, so it works on a host where nothing is installed yet.
run_configure() {
    if [ ! -t 0 ]; then
        configure_summary
        echo ""
        echo "Setting credentials needs a terminal; run it interactively:"
        echo "  ./install.sh --configure"
        return 2
    fi
    configure_tools "$ONLY_TOOLS"
}

run_doctor() {
    if command -v pw-doctor >/dev/null 2>&1; then
        pw-doctor "$@"
    else
        echo "pw-doctor is not installed; it ships with patch_watcher." >&2
        return 1
    fi
}

# ---------------------------------------------------------------------------
# Credential configuration
#
# jira, gerrit, maloo and jenkins each read a private KEY=VALUE file under
# ~/.config.  The walkthrough below takes one tool at a time: what it is for,
# what it needs, where that credential comes from, and "not now" as a
# first-class answer -- an unconfigured tool costs nothing until it is used.
# ---------------------------------------------------------------------------

CONFIG_TOOLS="gerrit jira jira-cloud maloo jenkins"

# Per-tool metadata, returned in SPEC_* globals.  SPEC_FIELDS is one
# "KEY|prompt|kind|default" record per line; kind is url, text or secret.
tool_spec() {
    SPEC_LABEL=""
    SPEC_FILE=""
    SPEC_USED_BY=""
    SPEC_FIELDS=""
    SPEC_REQUIRED=""
    SPEC_WHERE=""
    SPEC_NOTE=""
    SPEC_OPTIONAL=""
    SPEC_OPT_PROMPT=""
    SPEC_UNSET_OK=""
    SPEC_CMD=""
    SPEC_USER_KEY=""
    SPEC_ANON_READS=""
    SPEC_READ_KEYS=""
    case "$1" in
        gerrit)
            SPEC_LABEL="Gerrit"
            SPEC_USED_BY="gerrit (gc), lreview, pw-cli, release-priority"
            SPEC_CMD="gerrit"
            SPEC_USER_KEY="GERRIT_USER"
            SPEC_FILE="$HOME/.config/gerrit-cli/.env"
            SPEC_REQUIRED="GERRIT_URL GERRIT_USER GERRIT_PASS"
            SPEC_FIELDS="GERRIT_URL|Gerrit URL|url|https://review.whamcloud.com
GERRIT_USER|Gerrit username|text|
GERRIT_PASS|Gerrit HTTP password|secret|"
            SPEC_WHERE="Log in to Gerrit, then Settings > HTTP Credentials >
    Generate Password.  It is that generated password, not the one
    you log into the web UI with."
            SPEC_ANON_READS=1
            SPEC_READ_KEYS="GERRIT_URL"
            SPEC_NOTE="Reading -- comments, info, search, diff -- works
        without credentials.  They are needed to reply, vote, push or
        change a patch."
            ;;
        jira)
            SPEC_LABEL="Jira Server (Whamcloud)"
            SPEC_USED_BY="jira"
            SPEC_CMD="jira"
            SPEC_USER_KEY="JIRA_USER"
            SPEC_FILE="$HOME/.config/jira-tool/.env"
            SPEC_REQUIRED="JIRA_SERVER JIRA_TOKEN"
            SPEC_FIELDS="JIRA_SERVER|Jira URL|url|https://jira.whamcloud.com
JIRA_TOKEN|Jira personal access token|secret|"
            SPEC_WHERE="Jira > your avatar > Profile > Personal Access Tokens >
    Create token."
            SPEC_ANON_READS=1
            SPEC_READ_KEYS="JIRA_SERVER"
            SPEC_NOTE="This is the Whamcloud JIRA for LU tickets.
        Reading works without credentials, writing requires them."
            ;;
        jira-cloud)
            SPEC_LABEL="Jira Cloud (Atlassian)"
            SPEC_USED_BY="jira, for the projects you name below"
            SPEC_CMD="jira"
            SPEC_USER_KEY="JIRA_CLOUD_EMAIL"
            SPEC_FILE="$HOME/.config/jira-tool/.env"
            SPEC_REQUIRED="JIRA_CLOUD_SERVER JIRA_CLOUD_EMAIL JIRA_CLOUD_TOKEN"
            SPEC_FIELDS="JIRA_CLOUD_SERVER|Cloud site URL|url|https://yourorg.atlassian.net
JIRA_CLOUD_EMAIL|Atlassian account email|text|
JIRA_CLOUD_TOKEN|Atlassian API token|secret|
JIRA_CLOUD_PROJECTS|Project keys on this site, comma-separated|text|"
            SPEC_WHERE="https://id.atlassian.com/manage-profile/security/api-tokens
    > Create API token.  The site URL is your own organisation's --
    https://<yourorg>.atlassian.net, the host you sign in to -- and
    the email is the account the token was created under."
            SPEC_OPTIONAL=1
            SPEC_OPT_PROMPT="  Set up Jira Cloud as well? (skip if you only use Whamcloud Jira)"
            SPEC_UNSET_OK="no Cloud site -- Whamcloud Jira is unaffected"
            SPEC_NOTE="A second Jira alongside the one above, for an
        organisation's own Atlassian Cloud site.  Cloud needs the email
        as well as the token: together they are the credential.  jira
        routes by project key: a ticket in one of the projects you list
        here goes to this Cloud site, anything else to Whamcloud Jira."
            ;;
        maloo)
            SPEC_LABEL="Maloo"
            SPEC_USED_BY="maloo"
            SPEC_CMD="maloo"
            SPEC_USER_KEY="MALOO_USER"
            SPEC_FILE="$HOME/.config/maloo-tool/.env"
            SPEC_REQUIRED="MALOO_USER MALOO_PASS"
            SPEC_FIELDS="MALOO_URL|Maloo URL|url|https://testing.whamcloud.com
MALOO_USER|Maloo username|text|
MALOO_PASS|Maloo password|secret|"
            SPEC_WHERE="The account you sign in to https://testing.whamcloud.com
    with -- there is no separate token.  Ask Whamcloud for an
    account if you do not have one."
            ;;
        jenkins)
            SPEC_LABEL="Jenkins"
            SPEC_USED_BY="jenkins"
            SPEC_CMD="jenkins"
            SPEC_USER_KEY="JENKINS_USER"
            SPEC_FILE="$HOME/.config/jenkins-tool/.env"
            SPEC_REQUIRED="JENKINS_USER JENKINS_TOKEN"
            SPEC_FIELDS="JENKINS_URL|Jenkins URL|url|https://build.whamcloud.com
JENKINS_USER|Jenkins username|text|
JENKINS_TOKEN|Jenkins API token|secret|"
            SPEC_WHERE="Log in to Jenkins, then your name (top right) >
    Configure > API Token > Add new Token.  Copy it before
    leaving the page; Jenkins shows it once."
            SPEC_OPTIONAL=1
            SPEC_OPT_PROMPT="  Add Jenkins credentials? (not needed for reads)"
            SPEC_UNSET_OK="no credentials -- reads work anonymously"
            SPEC_ANON_READS=1
            SPEC_NOTE="Optional -- the tool works without it.  Reads
        (jobs, builds, console, review) are served anonymously by
        build.whamcloud.com.  A token adds what your Jenkins account
        is permitted to do: retrigger and abort builds."
            ;;
        *)
            return 1
            ;;
    esac
}

# Shorten $HOME to ~ for display.  These paths are printed a dozen times and
# the full home directory buries the part that matters.
tilde_path() {
    case "$1" in
        "$HOME"/*) printf '~%s' "${1#$HOME}" ;;
        *) printf '%s' "$1" ;;
    esac
}

# The credential set being worked on: empty for the default one, an alias
# for a [section].  Every read and write below goes through it, so a second
# account is prompted for, written and checked exactly like the first.
CONFIG_SECTION=""

# Print the value of KEY in the current credential set, or nothing.
#
# A named set inherits the default one, so a key it does not define falls
# back -- the same merge the tools do at runtime.  Without it tool_probe
# builds its URL from a section that only carries a login, and checks a
# second account against no server at all.
env_file_get() {
    local file="$1" key="$2" value
    value=$(env_file_get_raw "$file" "$key" "${CONFIG_SECTION:-}")
    if [ -z "$value" ] && [ -n "${CONFIG_SECTION:-}" ]; then
        value=$(env_file_get_raw "$file" "$key" "")
    fi
    printf '%s' "$value"
}

# Print the value of KEY inside exactly one section, with no inheritance.
# Always succeeds: under `set -e` a failing command substitution in an
# assignment would end the script.
env_file_get_raw() {
    local file="$1" key="$2" section="$3" value
    [ -f "$file" ] || return 0
    value=$(awk -v key="$key" -v want="$section" '
        function name_of(line,   s) {
            s = line
            sub(/^[[:space:]]*\[[[:space:]]*/, "", s)
            sub(/[[:space:]]*\][[:space:]]*$/, "", s)
            if (tolower(s) == "default")
                return ""
            return s
        }
        /^[[:space:]]*\[[^]]*\][[:space:]]*$/ { section = name_of($0); next }
        {
            line = $0
            sub(/^[[:space:]]*/, "", line)
            if (section == want && line ~ "^" key "[[:space:]]*=")
                found = substr(line, index(line, "=") + 1)
        }
        END { if (length(found)) print found }
    ' "$file" 2>/dev/null) || true
    [ -n "$value" ] || return 0
    printf '%s' "$value" | sed -e 's/^[[:space:]]*//' -e 's/[[:space:]]*$//' \
        -e 's/^"\(.*\)"$/\1/' -e "s/^'\(.*\)'\$/\1/"
}

# The aliases of every named set in a file, one per line.
env_file_sections() {
    local file="$1"
    [ -f "$file" ] || return 0
    awk '
        /^[[:space:]]*\[[^]]*\][[:space:]]*$/ {
            s = $0
            sub(/^[[:space:]]*\[[[:space:]]*/, "", s)
            sub(/[[:space:]]*\][[:space:]]*$/, "", s)
            if (tolower(s) != "default" && !(s in seen)) {
                seen[s] = 1
                print s
            }
        }
    ' "$file" 2>/dev/null || true
}

# Merge the KEY=VALUE lines in $2 into the file at $1, leaving comments and
# any keys we do not manage untouched.  Written to a temp file in the same
# (0700) directory and renamed, so an interrupted write cannot leave a
# truncated credential file behind.
env_file_write() {
    local file="$1" pairs="$2" dir source tmp pairfile
    dir=$(dirname "$file")
    mkdir -p "$dir"
    chmod 700 "$dir" 2>/dev/null || true
    pairfile=$(mktemp "$dir/.pairs.XXXXXX") || return 1
    chmod 600 "$pairfile"
    printf '%s' "$pairs" > "$pairfile"
    tmp=$(mktemp "$dir/.env.XXXXXX") || { rm -f "$pairfile"; return 1; }
    chmod 600 "$tmp"
    source="$file"
    [ -f "$source" ] || source="/dev/null"
    # Keys are merged into $CONFIG_SECTION only: the default set is
    # everything before the first [alias] header, a named set is the run of
    # lines under its own.  A named set that is not there yet is appended.
    awk -v want="${CONFIG_SECTION:-}" '
        function name_of(line,   s) {
            s = line
            sub(/^[[:space:]]*\[[[:space:]]*/, "", s)
            sub(/[[:space:]]*\][[:space:]]*$/, "", s)
            if (tolower(s) == "default")
                return ""
            return s
        }
        function flush(   i) {
            for (i = 1; i <= n; i++)
                if (!(order[i] in done)) {
                    print value[order[i]]
                    done[order[i]] = 1
                }
        }
        BEGIN { insection = (want == "") }
        NR == FNR {
            if (match($0, /^[A-Za-z_][A-Za-z0-9_]*=/)) {
                k = substr($0, 1, RLENGTH - 1)
                value[k] = $0
                order[++n] = k
            }
            next
        }
        /^[[:space:]]*\[[^]]*\][[:space:]]*$/ {
            if (insection)
                flush()
            insection = (name_of($0) == want)
            if (insection)
                seen = 1
            print $0
            next
        }
        {
            if (insection) {
                k = $0
                sub(/[[:space:]]*=.*$/, "", k)
                sub(/^[[:space:]]*/, "", k)
                if (k in value) {
                    if (!(k in done)) {
                        print value[k]
                        done[k] = 1
                    }
                    next
                }
            }
            print $0
        }
        END {
            if (want != "" && !seen) {
                print ""
                print "[" want "]"
            }
            flush()
        }
    ' "$pairfile" "$source" > "$tmp" || { rm -f "$pairfile" "$tmp"; return 1; }
    rm -f "$pairfile"
    mv "$tmp" "$file" || { rm -f "$tmp"; return 1; }
    chmod 600 "$file"
}

# Required keys of $1 that are absent or empty.
tool_missing_keys() {
    local tool="$1" key out=""
    tool_spec "$tool" || return 0
    for key in $SPEC_REQUIRED; do
        [ -n "$(env_file_get "$SPEC_FILE" "$key")" ] || out="$out $key"
    done
    printf '%s' "${out# }"
}

# True when a tool has everything it needs to read, credentials aside.
# jenkins needs nothing (its URL has a built-in default); gerrit and jira
# need to know which server to ask.
tool_can_read() {
    local tool="$1" key
    tool_spec "$tool" || return 1
    [ -n "$SPEC_ANON_READS" ] || return 1
    for key in $SPEC_READ_KEYS; do
        [ -n "$(env_file_get "$SPEC_FILE" "$key")" ] || return 1
    done
    return 0
}

# configured | partial | missing
tool_status() {
    local tool="$1" missing
    tool_spec "$tool" || return 0
    missing=$(tool_missing_keys "$tool")
    if [ -z "$missing" ]; then
        echo configured
    elif [ ! -f "$SPEC_FILE" ] || [ "$missing" = "$SPEC_REQUIRED" ]; then
        echo missing
    else
        echo partial
    fi
}

# Where else the tools would find this credential.  llm_tool_common's loader
# also reads the environment, /etc/<tool>/.env, /shared/support_files/.env and
# ./.env, and jira keeps multi-instance config in ~/.jira-tool.json -- so a
# host can be working perfectly with nothing in the file this script writes.
# Reporting that as "not configured" would be a lie.
tool_external_source() {
    local tool="$1" key dir alt complete
    tool_spec "$tool" || return 0
    complete=1
    for key in $SPEC_REQUIRED; do
        [ -n "${!key:-}" ] || complete=0
    done
    if [ "$complete" = "1" ]; then
        printf '%s' "your environment"
        return 0
    fi
    dir=$(basename "$(dirname "$SPEC_FILE")")
    for alt in "/etc/$dir/.env" "/shared/support_files/.env" "$PWD/.env"; do
        [ -f "$alt" ] || continue
        complete=1
        for key in $SPEC_REQUIRED; do
            [ -n "$(env_file_get "$alt" "$key")" ] || complete=0
        done
        if [ "$complete" = "1" ]; then
            printf '%s' "$alt"
            return 0
        fi
    done
    if [ "$tool" = "jira" ] && [ -f "$HOME/.jira-tool.json" ] &&
        grep -q '"token"' "$HOME/.jira-tool.json" 2>/dev/null; then
        printf '%s' "$HOME/.jira-tool.json"
    fi
    return 0
}

curl_escape() {
    printf '%s' "$1" | sed -e 's/\\/\\\\/g' -e 's/"/\\"/g'
}

# Check a credential against the server it is for.  Prints the HTTP status
# (or no-curl), and succeeds only on 200.  The secret reaches curl through a
# config file on stdin, never on the command line, where ps would show it.
tool_probe() {
    local tool="$1" url user pass token email config code
    if ! command -v curl >/dev/null 2>&1; then
        echo "no-curl"
        return 2
    fi
    tool_spec "$tool" || return 2
    case "$tool" in
        gerrit)
            url=$(env_file_get "$SPEC_FILE" GERRIT_URL)
            user=$(env_file_get "$SPEC_FILE" GERRIT_USER)
            pass=$(env_file_get "$SPEC_FILE" GERRIT_PASS)
            config="url = \"$(curl_escape "${url%/}/a/accounts/self")\"
user = \"$(curl_escape "$user:$pass")\""
            ;;
        jira)
            url=$(env_file_get "$SPEC_FILE" JIRA_SERVER)
            token=$(env_file_get "$SPEC_FILE" JIRA_TOKEN)
            config="url = \"$(curl_escape "${url%/}/rest/api/2/myself")\"
header = \"Authorization: Bearer $(curl_escape "$token")\""
            ;;
        jira-cloud)
            url=$(env_file_get "$SPEC_FILE" JIRA_CLOUD_SERVER)
            email=$(env_file_get "$SPEC_FILE" JIRA_CLOUD_EMAIL)
            token=$(env_file_get "$SPEC_FILE" JIRA_CLOUD_TOKEN)
            config="url = \"$(curl_escape "${url%/}/rest/api/3/myself")\"
user = \"$(curl_escape "$email:$token")\""
            ;;
        maloo)
            url=$(env_file_get "$SPEC_FILE" MALOO_URL)
            [ -n "$url" ] || url="https://testing.whamcloud.com"
            user=$(env_file_get "$SPEC_FILE" MALOO_USER)
            pass=$(env_file_get "$SPEC_FILE" MALOO_PASS)
            config="url = \"$(curl_escape "${url%/}/api/test_sessions?limit=1")\"
user = \"$(curl_escape "$user:$pass")\""
            ;;
        jenkins)
            url=$(env_file_get "$SPEC_FILE" JENKINS_URL)
            [ -n "$url" ] || url="https://build.whamcloud.com"
            user=$(env_file_get "$SPEC_FILE" JENKINS_USER)
            token=$(env_file_get "$SPEC_FILE" JENKINS_TOKEN)
            config="url = \"$(curl_escape "${url%/}/api/json?tree=nodeName")\"
user = \"$(curl_escape "$user:$token")\""
            ;;
        *)
            echo "no-probe"
            return 2
            ;;
    esac
    code=$(printf '%s\n' "$config" |
        curl -sS -m 20 -o /dev/null -w '%{http_code}' -K - 2>/dev/null) || code="000"
    echo "$code"
    [ "$code" = "200" ]
}

ask_yes() {
    local prompt="$1" default="$2" answer suffix
    if [ "$default" = "y" ]; then suffix="[Y/n]"; else suffix="[y/N]"; fi
    printf '%s %s ' "$prompt" "$suffix" >&2
    read -r answer || answer=""
    answer=$(printf '%s' "$answer" | tr '[:upper:]' '[:lower:]' | tr -d '[:space:]')
    [ -n "$answer" ] || answer="$default"
    case "$answer" in
        y|yes) return 0 ;;
        *) return 1 ;;
    esac
}

# Ask for one field.  Prints the answer; returns 2 if the operator typed
# "skip", which abandons the whole tool without writing anything.
#
# The prompt is printed here rather than passed to `read -p`, which bash
# suppresses whenever stdin is not a terminal -- that silently swallows every
# prompt under a pipe.  stderr keeps it clear of the answer on stdout.
prompt_field() {
    local prompt="$1" kind="$2" shown="$3" answer="" suffix=""
    [ -z "$shown" ] || suffix=" [$shown]"
    printf '%s%s: ' "$prompt" "$suffix" >&2
    if [ "$kind" = "secret" ]; then
        read -r -s answer || answer=""
        echo "" >&2
    else
        read -r answer || answer=""
    fi
    case "$answer" in
        skip|SKIP|Skip) return 2 ;;
    esac
    printf '%s' "$answer" | sed -e 's/^[[:space:]]*//' -e 's/[[:space:]]*$//'
}

# Write only the non-secret keys a tool needs to read.  Declining to
# give credentials should leave a tool that works for reading, not an
# empty file and a tool that cannot find its server.
write_read_only_keys() {
    local tool="$1" key prompt kind default pairs="" current
    tool_spec "$tool" || return 0
    [ -n "$SPEC_READ_KEYS" ] || return 0
    while IFS='|' read -r key prompt kind default <&3; do
        [ -n "$key" ] || continue
        [ "$kind" = "url" ] || continue
        case " $SPEC_READ_KEYS " in
            *" $key "*) ;;
            *) continue ;;
        esac
        current=$(env_file_get "$SPEC_FILE" "$key")
        [ -n "$current" ] || current="$default"
        [ -z "$current" ] || pairs="$pairs$key=$current
"
    done 3<<EOF
$SPEC_FIELDS
EOF
    [ -n "$pairs" ] || return 0
    env_file_write "$SPEC_FILE" "$pairs" || return 0
    echo "  wrote $(tilde_path "$SPEC_FILE") with the server only"
}

# Cloud credentials with no project keys are never reached: jira picks the
# Cloud site by the project prefix of the issue it was given, and by nothing
# else, so an empty JIRA_CLOUD_PROJECTS leaves them inert.
warn_unrouted_cloud() {
    [ "$1" = "jira-cloud" ] || return 0
    [ -z "$(env_file_get "$SPEC_FILE" JIRA_CLOUD_PROJECTS)" ] || return 0
    echo -e "  ${YELLOW}no project keys given${NC} -- nothing reaches the Cloud"
    echo "    site until JIRA_CLOUD_PROJECTS names some."
}

configure_one_tool() {
    local tool="$1" status key prompt kind default current shown answer rc
    local pairs code attempt=0 last_code="" from_env external
    status=$(tool_status "$tool")
    tool_spec "$tool" || return 0

    echo ""
    echo "--------------------------------------------------------------"
    echo " $SPEC_LABEL   (used by: $SPEC_USED_BY)"
    echo "--------------------------------------------------------------"
    echo "  file:  $(tilde_path "$SPEC_FILE")"
    echo "  where to get it:"
    echo "    $SPEC_WHERE"
    [ -z "$SPEC_NOTE" ] || echo "  note: $SPEC_NOTE"
    echo ""

    if [ "$status" != "configured" ]; then
        external=$(tool_external_source "$tool")
        if [ -n "$external" ]; then
            echo -e "  ${GREEN}already working${NC} via $(tilde_path "$external")"
            echo "  Setting it up here as well puts it where a tool started"
            echo "  outside your shell -- an agent, a cron job -- also finds it."
        fi
    fi

    case "$status" in
        configured)
            echo -e "  ${GREEN}already configured${NC}"
            if [ "${RECONFIGURE:-0}" != "1" ]; then
                echo "  (re-enter it with: ./install.sh --configure --only $tool --reconfigure)"
                return 0
            fi
            ;;
        partial)
            if [ -n "$SPEC_OPTIONAL" ]; then
                echo "  partly set up -- missing: $(tool_missing_keys "$tool")"
            else
                echo -e "  ${YELLOW}incomplete${NC} -- missing: $(tool_missing_keys "$tool")"
            fi
            ;;
    esac

    local default_answer=y
    local prompt="  Set up $SPEC_LABEL now?"
    if [ -n "$SPEC_OPTIONAL" ]; then
        default_answer=n
        prompt="${SPEC_OPT_PROMPT:-  Add $SPEC_LABEL credentials?}"
    fi
    if ! ask_yes "$prompt" "$default_answer"; then
        if [ -n "$SPEC_ANON_READS" ]; then
            write_read_only_keys "$tool"
            echo "  Left read-only -- reads work, writes need credentials."
            echo "  Add them later:  ./install.sh --configure --only $tool"
        else
            echo "  Left for later:  ./install.sh --configure --only $tool"
        fi
        return 0
    fi

    while :; do
        attempt=$((attempt + 1))
        pairs=""
        # The field list comes in on fd 3: on stdin it would be what the
        # prompts below read from, and the operator would answer nothing.
        while IFS='|' read -r key prompt kind default <&3; do
            [ -n "$key" ] || continue
            current=$(env_file_get "$SPEC_FILE" "$key")
            from_env=""
            if [ -z "$current" ] && [ -n "${!key:-}" ]; then
                # Already exported in the operator's shell.  The CLIs read the
                # environment first, so offering it here just writes down what
                # they are already using -- which is what an agent running
                # without that shell needs.
                current="${!key}"
                from_env=" from environment"
            fi
            [ -n "$current" ] || current="$default"
            shown="$current$from_env"
            if [ "$kind" = "secret" ] && [ -n "$current" ]; then
                # After a rejection the stored secret is the one that just
                # failed; offering it as a bare "****" invites the operator
                # to press Enter and retry the same wrong value.  An
                # unreachable server says nothing about the secret, so only a
                # real rejection is labelled one.
                case "$last_code" in
                    401|403) shown="**** rejected" ;;
                    *) shown="****$from_env" ;;
                esac
            fi
            answer=$(prompt_field "    $prompt" "$kind" "$shown") && rc=0 || rc=$?
            if [ "$rc" = "2" ]; then
                echo "  Skipped $SPEC_LABEL -- nothing written."
                echo "  Later:  ./install.sh --configure --only $tool"
                return 0
            fi
            [ -n "$answer" ] || answer="$current"
            case " $SPEC_REQUIRED " in
                *" $key "*)
                    if [ -z "$answer" ]; then
                        if [ -n "$SPEC_ANON_READS" ]; then
                            write_read_only_keys "$tool"
                            echo "  No $key given -- leaving $SPEC_LABEL read-only."
                            echo "  Reads work; credentials add what your account"
                            echo "  is permitted to change."
                        else
                            echo -e "  ${YELLOW}$key is required${NC} -- leaving $SPEC_LABEL unconfigured."
                            echo "  Later:  ./install.sh --configure --only $tool"
                        fi
                        return 0
                    fi
                    ;;
            esac
            [ -z "$answer" ] || pairs="$pairs$key=$answer
"
        done 3<<EOF
$SPEC_FIELDS
EOF

        if ! env_file_write "$SPEC_FILE" "$pairs"; then
            echo -e "  ${RED}could not write $(tilde_path "$SPEC_FILE")${NC}"
            return 0
        fi
        echo -e "  ${GREEN}wrote $(tilde_path "$SPEC_FILE")${NC} (mode 0600)"
        warn_unrouted_cloud "$tool"

        [ "${VERIFY:-1}" = "1" ] || return 0
        printf '  checking against the server... '
        if code=$(tool_probe "$tool"); then
            echo -e "${GREEN}ok${NC}"
            return 0
        fi
        last_code="$code"
        case "$code" in
            no-curl|no-probe)
                echo "skipped (curl not installed)"
                return 0
                ;;
            000)
                echo -e "${YELLOW}could not reach the server${NC} -- check the URL,"
                echo "    your network or VPN.  The values are saved either way."
                ;;
            401|403)
                echo -e "${RED}rejected (HTTP $code)${NC} -- the username or secret is wrong."
                ;;
            *)
                echo -e "${YELLOW}unexpected HTTP $code${NC} -- saved, but unverified."
                ;;
        esac
        ask_yes "  Enter $SPEC_LABEL again?" n || return 0
    done
}

# Walk one tool's fields again, writing them into [alias] rather than the
# default set.  Deliberately not configure_one_tool: that one is about a
# host's first credential, where "not now" and read-only are real answers.
# A second account is asked for on purpose, and every field matters.
configure_named_set() {
    local tool="$1" alias="$2" key prompt kind default current shown answer rc
    local pairs code last_code="" inherited

    tool_spec "$tool" || return 0
    CONFIG_SECTION="$alias"

    echo ""
    echo "  $SPEC_LABEL, credential set [$alias]"
    echo "  Enter accepts the value in [brackets].  A key left blank is left"
    echo "  out of the set, which then inherits it from the default one --"
    echo "  so a second account on the same server needs only the login."

    while :; do
        pairs=""
        while IFS='|' read -r key prompt kind default <&3; do
            [ -n "$key" ] || continue
            # Raw reads here: the prompt has to tell a value this set owns
            # from one it would inherit, which the merging reader cannot.
            current=$(env_file_get_raw "$SPEC_FILE" "$key" "$alias")
            inherited=""
            if [ -z "$current" ]; then
                inherited=$(env_file_get_raw "$SPEC_FILE" "$key" "")
            fi
            if [ -n "$current" ]; then
                shown="$current"
            elif [ -n "$inherited" ]; then
                # Enter here writes nothing and lets the default set
                # supply it, which is the point of the suffix.
                shown="$inherited -- inherited"
            else
                shown="$default"
                current="$default"
            fi
            # Mask before showing, in every branch.  The inherited value of
            # a secret is still a secret: printing the default account's
            # password to explain what Enter would do would be worse than
            # explaining nothing.
            if [ "$kind" = "secret" ]; then
                if [ -n "$current" ]; then
                    case "$last_code" in
                        401|403) shown="**** rejected" ;;
                        *) shown="****" ;;
                    esac
                elif [ -n "$inherited" ]; then
                    shown="**** -- inherited"
                else
                    shown=""
                fi
            fi
            answer=$(prompt_field "    $prompt" "$kind" "$shown") && rc=0 || rc=$?
            if [ "$rc" = "2" ]; then
                echo "  Skipped [$alias] -- nothing written."
                CONFIG_SECTION=""
                return 0
            fi
            [ -n "$answer" ] || answer="$current"
            [ -z "$answer" ] || pairs="$pairs$key=$answer
"
        done 3<<EOF
$SPEC_FIELDS
EOF

        if [ -z "$pairs" ]; then
            echo "  Nothing entered -- [$alias] not created."
            CONFIG_SECTION=""
            return 0
        fi

        if ! env_file_write "$SPEC_FILE" "$pairs"; then
            echo -e "  ${RED}could not write $(tilde_path "$SPEC_FILE")${NC}"
            CONFIG_SECTION=""
            return 0
        fi
        echo -e "  ${GREEN}wrote [$alias] into $(tilde_path "$SPEC_FILE")${NC}"
        echo "  Use it with:  $SPEC_CMD --user $alias ..."

        [ "${VERIFY:-1}" = "1" ] || break
        printf '  checking against the server... '
        if code=$(tool_probe "$tool"); then
            echo -e "${GREEN}ok${NC}"
            break
        fi
        last_code="$code"
        case "$code" in
            no-curl|no-probe)
                echo "skipped (curl not installed)"
                break
                ;;
            000)
                echo -e "${YELLOW}could not reach the server${NC} -- saved either way."
                ;;
            401|403)
                echo -e "${RED}rejected (HTTP $code)${NC} -- the username or secret is wrong."
                ;;
            *)
                echo -e "${YELLOW}unexpected HTTP $code${NC} -- saved, but unverified."
                ;;
        esac
        ask_yes "  Enter [$alias] again?" n || break
    done
    CONFIG_SECTION=""
}

# Offered once, at the end, because almost nobody needs it: the tools take
# one account each and that is the whole story for most hosts.
configure_extra_users() {
    local tool alias

    echo ""
    echo "--------------------------------------------------------------"
    echo " A second account"
    echo "--------------------------------------------------------------"
    echo "  Each tool above holds one set of credentials.  A second set --"
    echo "  another Gerrit login, a bot account, a Jira somewhere else --"
    echo "  goes in the same file under an [alias], and every tool reaches"
    echo "  it the same way:"
    echo ""
    echo "      gerrit --user bot comments 12345"
    echo "      jira --user bot get LU-1"
    echo "      maloo --user bot queue"
    echo ""
    echo "  --user takes the alias or the username in the set.  Most hosts"
    echo "  never need this."

    while ask_yes "  Add another credential set?" n; do
        printf '    Which tool? (%s) [none]: ' "$CONFIG_TOOLS" >&2
        read -r tool || tool=""
        tool=$(printf '%s' "$tool" | tr -d '[:space:]')
        [ -n "$tool" ] || break
        case " $CONFIG_TOOLS " in
            *" $tool "*) ;;
            *)
                echo -e "    ${YELLOW}unknown tool: $tool${NC} (known: $CONFIG_TOOLS)"
                continue
                ;;
        esac

        alias=$(prompt_field "    Alias for this set (e.g. bot, exa)" text "") || continue
        alias=$(printf '%s' "$alias" | tr -d '[:space:]')
        case "$alias" in
            "")
                echo "    No alias given -- nothing written."
                continue
                ;;
            default|DEFAULT|Default)
                echo -e "    ${YELLOW}'default' is the set configured above${NC}"
                continue
                ;;
            *[!A-Za-z0-9._@+-]*)
                echo -e "    ${YELLOW}alias may use letters, digits and . _ @ + -${NC}"
                continue
                ;;
        esac
        configure_named_set "$tool" "$alias"
    done
}

# List a tool's extra credential sets under its row.  They are invisible
# otherwise: the status line reports the default set, and a second account
# written into the same file would go unmentioned.
summarize_named_sets() {
    local tool="$1" alias username key owns
    tool_spec "$tool" || return 0
    while read -r alias; do
        [ -n "$alias" ] || continue
        # jira and jira-cloud share one file, so a section has to be
        # attributed by the keys it actually carries; without this a
        # Jira Server account is reported as a second Cloud site.
        owns=""
        for key in $SPEC_REQUIRED; do
            [ -n "$(env_file_get_raw "$SPEC_FILE" "$key" "$alias")" ] || continue
            owns=1
            break
        done
        [ -n "$owns" ] || continue
        username=""
        if [ -n "$SPEC_USER_KEY" ]; then
            CONFIG_SECTION="$alias"
            username=$(env_file_get "$SPEC_FILE" "$SPEC_USER_KEY")
            CONFIG_SECTION=""
        fi
        if [ -n "$username" ]; then
            echo "          --user $alias  ($username)"
        else
            echo "          --user $alias"
        fi
    done <<EOF
$(env_file_sections "$SPEC_FILE")
EOF
}

configure_summary() {
    local tool status pad external
    echo ""
    echo "Credential status:"
    for tool in $CONFIG_TOOLS; do
        status=$(tool_status "$tool")
        tool_spec "$tool" || continue
        pad=$(printf '%-10s' "$tool")
        case "$status" in
            configured)
                echo -e "  ${GREEN}ok${NC}    $pad $(tilde_path "$SPEC_FILE")"
                ;;
            *)
                external=$(tool_external_source "$tool")
                if [ -n "$external" ]; then
                    echo -e "  ${GREEN}ok${NC}    $pad via $(tilde_path "$external")"
                elif [ -n "$SPEC_ANON_READS" ] && tool_can_read "$tool"; then
                    echo -e "  ${GREEN}read${NC}  $pad reads work" \
                        "-- add credentials to write:" \
                        "./install.sh --configure --only $tool"
                elif [ "$status" = "partial" ]; then
                    echo -e "  ${YELLOW}part${NC}  $pad missing $(tool_missing_keys "$tool")" \
                        "-- ./install.sh --configure --only $tool"
                elif [ -n "$SPEC_OPTIONAL" ]; then
                    echo -e "  ${GREEN}ok${NC}    $pad ${SPEC_UNSET_OK:-not configured}"
                else
                    echo -e "  ${YELLOW}--${NC}    $pad not configured" \
                        "-- ./install.sh --configure --only $tool"
                fi
                ;;
        esac
        summarize_named_sets "$tool"
    done
    echo ""
    echo "  janitor and lustre-crash need no credentials."
    echo "  pw-cli: uses the Gerrit credentials above; 'pw-cli whoami' checks them."
    echo "  release-priority: uses them too; 'release-priority whoami' checks them."
    echo "  lreview: run 'lreview setup' -- it reuses the Gerrit credentials"
    echo "           above and walks through the agent CLI and review prompts."
    echo ""
    echo "Check by hand:  gerrit info <change-url>   jira get LU-1"
    echo "                maloo queue                jenkins jobs"
}

# The tools a plain install has already asked about.  A first install walks
# through all of them; later installs ask only about a tool added since, so
# re-running the installer to update does not re-ask what was turned down.
ASKED_FILE="$HOME/.config/llm-tools/asked"

tool_asked() {
    grep -qxF "$1" "$ASKED_FILE" 2>/dev/null
}

record_asked() {
    local tool
    mkdir -p "$(dirname "$ASKED_FILE")" || return 0
    for tool in "$@"; do
        tool_asked "$tool" || echo "$tool" 2>/dev/null >> "$ASKED_FILE" || return 0
    done
}

show_credential_status() {
    configure_summary
    echo ""
    echo "Set them up any time with:  ./install.sh --configure"
}

offer_credentials() {
    local tool new=""
    if [ ! -f "$ASKED_FILE" ]; then
        for tool in $CONFIG_TOOLS; do
            # credentials written before the installer kept this list: not
            # a first install
            if [ "$(tool_status "$tool")" != "missing" ]; then
                record_asked $CONFIG_TOOLS
                break
            fi
        done
    fi
    for tool in $CONFIG_TOOLS; do
        tool_asked "$tool" || new="$new $tool"
    done
    new="${new# }"
    if [ -z "$new" ]; then
        show_credential_status
    elif [ "$new" = "$CONFIG_TOOLS" ]; then
        configure_tools ""
    else
        echo ""
        echo "Not asked about before: $new"
        configure_tools "$new" no-extra-users
    fi
}

credentials_after_install() {
    if [ "${CONFIGURE_AFTER_INSTALL:-1}" = "1" ] && [ -t 0 ]; then
        offer_credentials
    else
        show_credential_status
    fi
}

configure_tools() {
    local only="$1" extra_users="${2:-}" tool
    echo ""
    echo "========================================"
    echo "Credentials"
    echo "========================================"
    echo ""
    echo "Credentials are stored under ~/.config"
    for tool in $CONFIG_TOOLS; do
        if [ -n "$only" ]; then
            case " $only " in
                *" $tool "*) ;;
                *) continue ;;
            esac
        fi
        configure_one_tool "$tool" || true
        record_asked "$tool"
    done
    [ "$extra_users" = "no-extra-users" ] || configure_extra_users || true
    configure_summary
}

# ---------------------------------------------------------------------------
# Claude skills
#
# The skills under .claude/skills/ are task-shaped guides to these tools --
# CI triage, Gerrit workflow, the lreview spin cycle, crash triage, JIRA
# research.  They are linked rather than copied into ~/.claude/skills so a
# `git pull` in this checkout updates them with the tools they describe.
# ---------------------------------------------------------------------------

SKILLS_SRC="$SCRIPT_DIR/skills"

# Claude Code and Codex read the same SKILL.md format out of their own
# directory: ~/.claude/skills and $CODEX_HOME/skills.  Claude's is always
# written; Codex's only when that installation exists, so a host without
# codex does not grow an empty ~/.codex.
skill_dests() {
    printf '%s\n' "$HOME/.claude/skills"
    local codex_home="${CODEX_HOME:-$HOME/.codex}"
    [ -d "$codex_home" ] && printf '%s\n' "$codex_home/skills"
    return 0
}

link_skills_into() {
    local dest_dir="$1" skill name dest linked="" skipped=""
    mkdir -p "$dest_dir"
    for skill in "$SKILLS_SRC"/*/; do
        [ -f "$skill/SKILL.md" ] || continue
        name=$(basename "$skill")
        dest="$dest_dir/$name"
        if [ -e "$dest" ] && [ ! -L "$dest" ]; then
            # Someone's own skill of the same name.  Replacing it with a
            # link would delete work this installer did not create.
            skipped="$skipped $name"
            continue
        fi
        ln -sfn "${skill%/}" "$dest"
        linked="$linked $name"
    done
    # A link to a skill this checkout no longer has: renamed or removed.
    for dest in "$dest_dir"/*; do
        [ -L "$dest" ] && [ ! -e "$dest" ] || continue
        case "$(readlink "$dest")" in
            "$SKILLS_SRC"/*) rm -f "$dest" ;;
        esac
    done
    if [ -n "$linked" ]; then
        echo "Skills linked into $(tilde_path "$dest_dir"):"
        echo " $linked"
    fi
    if [ -n "$skipped" ]; then
        echo -e "${YELLOW}not linked${NC} into $(tilde_path "$dest_dir")" \
            "(a real directory is already there):$skipped"
        echo "  Move it aside and re-run with --skills to use this checkout's version."
    fi
}

# Claude Code discovers project skills at <repo>/.claude/skills.  The
# skills themselves live in the visible skills/ directory; this is the
# pointer that makes a session started inside this checkout find them,
# and it is local state, not something to commit.
link_project_skills() {
    local dot="$SCRIPT_DIR/.claude"
    if [ -e "$dot/skills" ] && [ ! -L "$dot/skills" ]; then
        rmdir "$dot/skills" 2>/dev/null || return 0
    fi
    mkdir -p "$dot"
    ln -sfn "$SKILLS_SRC" "$dot/skills"
}

install_skills() {
    local dest_dir
    if [ ! -d "$SKILLS_SRC" ]; then
        echo -e "${YELLOW}note:${NC} no skills in this checkout ($SKILLS_SRC)"
        return 0
    fi
    link_project_skills
    while read -r dest_dir; do
        [ -n "$dest_dir" ] || continue
        link_skills_into "$dest_dir"
    done <<EOF
$(skill_dests)
EOF
    echo "  (a running session does not see new skills; start a new one)"
}

uninstall_skills() {
    local dest_dir dest name target
    while read -r dest_dir; do
        [ -n "$dest_dir" ] || continue
        [ -d "$dest_dir" ] || continue
        for dest in "$dest_dir"/*; do
            [ -L "$dest" ] || continue
            target=$(readlink "$dest")
            case "$target" in
                "$SKILLS_SRC"/*)
                    name=$(basename "$dest")
                    rm -f "$dest"
                    echo "  removed skill $name from $(tilde_path "$dest_dir")"
                    ;;
            esac
        done
    done <<EOF
$(skill_dests)
EOF
}

# --update, first half: fast-forward this checkout to its upstream main.
# The caller then runs the pulled installer, which reinstalls only the
# tools whose pyproject.toml changed.  A checkout on a branch, or with
# local changes, belongs to someone working on the tools: leave it be.
update_checkout() {
    cd "$SCRIPT_DIR" || return 1
    if [ ! -e .git ]; then
        echo -e "${RED}$SCRIPT_DIR is not a git checkout${NC} -- re-clone to update:"
        echo "  git clone https://github.com/lustre-tools/llm_code_and_review_tools"
        return 1
    fi
    local branch
    branch=$(git symbolic-ref --short -q HEAD) || branch=""
    if [ "$branch" != "main" ]; then
        echo -e "${RED}Not updating:${NC} $SCRIPT_DIR is on ${branch:-a detached HEAD}, not main."
        echo "  Switch to main (git switch main) or update it by hand."
        return 1
    fi
    if [ -n "$(git status --porcelain --untracked-files=no)" ]; then
        echo -e "${RED}Not updating:${NC} $SCRIPT_DIR has local changes."
        echo "  Commit or stash them, then re-run: $SCRIPT_DIR/install.sh --update"
        return 1
    fi
    local before after
    before=$(git rev-parse --short HEAD)
    echo "Pulling the latest tools into $SCRIPT_DIR..."
    if ! git pull --ff-only; then
        echo -e "${RED}git pull --ff-only failed${NC} -- main has diverged from"             "its upstream; resolve that with git."
        return 1
    fi
    after=$(git rev-parse --short HEAD)
    if [ "$before" = "$after" ]; then
        echo -e "${GREEN}✓${NC} already up to date ($after)"
    else
        echo -e "${GREEN}✓${NC} updated $before -> $after"             "($(git rev-list --count "$before..$after") commits)"
    fi
    echo ""
}

# Allow sourcing the functions without running the installer (tests).  This
# guard sat above install_ltvm/run_configure/run_doctor, so the three
# functions that carried the --configure, --doctor and --with-ltvm bugs were
# exactly the three no test could reach.
if [ -n "${INSTALL_SH_NO_MAIN:-}" ]; then return 0 2>/dev/null || exit 0; fi

# Parse arguments
# --update re-runs the installer with everything else it was given.
PASS_ARGS=()
for _arg in "$@"; do
    [ "$_arg" = "--update" ] || PASS_ARGS+=("$_arg")
done
unset _arg
ACTION="install"
WITH_LTVM=0
VENV_FLAG=0
VENV_PATH=""
ONLY_TOOLS=""
RECONFIGURE=0
VERIFY=1
CONFIGURE_AFTER_INSTALL=1
REINSTALL=0
INSTALL_SKILLS=1
while [ $# -gt 0 ]; do
    case "$1" in
        --help|-h)
            usage
            exit 0
            ;;
        --uninstall)
            ACTION="uninstall"
            ;;
        --update)
            ACTION="update"
            ;;
        --configure)
            ACTION="configure"
            ;;
        --status)
            ACTION="status"
            ;;
        --only)
            if [ -z "${2:-}" ]; then
                echo -e "${RED}--only needs a tool name${NC} ($CONFIG_TOOLS)"
                exit 1
            fi
            case " $CONFIG_TOOLS " in
                *" $2 "*) ONLY_TOOLS="$ONLY_TOOLS $2" ;;
                *)
                    echo -e "${RED}Unknown tool: $2${NC} (known: $CONFIG_TOOLS)"
                    exit 1
                    ;;
            esac
            shift
            ;;
        --reconfigure)
            RECONFIGURE=1
            ;;
        --no-verify)
            VERIFY=0
            ;;
        --no-configure)
            CONFIGURE_AFTER_INSTALL=0
            ;;
        --reinstall)
            REINSTALL=1
            ;;
        --skills)
            ACTION="skills"
            ;;
        --no-skills)
            INSTALL_SKILLS=0
            ;;
        --doctor)
            ACTION="doctor"
            ;;
        --with-ltvm)
            WITH_LTVM=1
            ;;
        --venv)
            VENV_FLAG=1
            if [ -n "${2:-}" ] && [ "${2#--}" = "$2" ]; then
                VENV_PATH="$2"
                shift
            fi
            ;;
        *)
            echo -e "${RED}Unknown option: $1${NC}"
            usage
            exit 1
            ;;
    esac
    shift
done

ONLY_TOOLS="${ONLY_TOOLS# }"
# --only/--reconfigure on their own mean "configure that": asking for one
# tool and silently getting a full reinstall would be a nasty surprise.
if [ "$ACTION" = "install" ] && { [ -n "$ONLY_TOOLS" ] || [ "$RECONFIGURE" = "1" ]; }; then
    ACTION="configure"
fi

case "$ACTION" in
    uninstall)
        uninstall_tools
        ;;
    update)
        update_checkout || exit 1
        # The pull may have replaced this very script: install with the new
        # one, so new tools and new install steps take effect now.
        exec bash "$SCRIPT_DIR/install.sh" ${PASS_ARGS[@]+"${PASS_ARGS[@]}"}
        ;;
    configure)
        configure_rc=0
        run_configure || configure_rc=$?
        exit $configure_rc
        ;;
    status)
        configure_summary
        ;;
    skills)
        install_skills
        ;;
    doctor)
        require_runtime_python || exit 1
        run_doctor
        ;;
    *)
        install_tools
        ltvm_failed=0
        if [ "$WITH_LTVM" = "1" ]; then
            install_ltvm || ltvm_failed=1
        fi
        install_cscope || true
        if [ "$INSTALL_SKILLS" = "1" ]; then
            echo ""
            install_skills
        fi
        credentials_after_install
        # The Python tools are installed either way, but the operator asked
        # for ltvm and agents cannot create VMs without it, so do not report
        # success.
        if [ "$ltvm_failed" = "1" ]; then
            echo ""
            echo -e "${RED}--with-ltvm was requested but ltvm was not installed${NC} (see above)."
            exit 1
        fi
        ;;
esac
