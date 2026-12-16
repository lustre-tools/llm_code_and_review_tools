"""Read each tool's release version from its own checkout or wheel."""

from __future__ import annotations

import argparse
import json
import re
import subprocess
from collections.abc import Callable
from importlib import metadata
from pathlib import Path
from typing import Any

from . import update_check

# Names that differ from the command. The rest use the command name.
_DISTRIBUTIONS = {
    "gerrit": "gerrit-cli",
    "gc": "gerrit-cli",
    "jira": "jira-tool",
    "maloo": "maloo-tool",
    "jenkins": "jenkins-tool",
    "janitor": "janitor-tool",
    "llm-tools-telemetry": "llm-tool-common",
    "llm-tools-timing": "llm-tool-common",
}

# Keep the existing git build numbers until the first release.
_ANCHOR = "llm_tool_common/pyproject.toml"
_MANIFEST = Path(__file__).with_name("versions.json")


def bundled_version(distribution: str, default: str = "unknown") -> str:
    """Only the combined release wheel has this inventory."""
    if not _MANIFEST.is_file():
        return default
    return json.loads(_MANIFEST.read_text())["tools"].get(distribution, default)


def _git(*args: str) -> str | None:
    try:
        r = update_check._git("-C", str(update_check._REPO), *args, timeout=3)
    except (subprocess.SubprocessError, OSError):
        return None
    return r.stdout.strip() if r.returncode == 0 else None


def _legacy_checkout() -> bool:
    """The first tag writes the common changelog even for 0.x packages."""
    repo = update_check._REPO
    return ((repo / ".git").exists() and (repo / "install.sh").is_file()
            and not (repo / "llm_tool_common/CHANGELOG.md").is_file())


def _base(tool: str) -> str:
    """Editable metadata can be stale after a plain git pull."""
    distribution = _DISTRIBUTIONS.get(tool, tool)
    if (update_check._REPO / "install.sh").is_file():
        project = distribution.replace("-", "_") + "/pyproject.toml"
        try:
            text = (update_check._REPO / project).read_text()
        except OSError:
            text = ""
        match = re.search(r'^version = "([^"]+)"$', text, re.M)
        if match:
            return match.group(1)
    # A third-party distribution on PyPI also uses the name gerrit-cli.
    # The bundle's own inventory identifies the code that is running.
    if _MANIFEST.is_file():
        return bundled_version(distribution)
    try:
        return metadata.version(distribution)
    except metadata.PackageNotFoundError:
        return "unknown"


def _commits_since_bump(base: str, rev: str) -> int | None:
    """Commits in *rev* since the one that set *base*, if git can tell."""
    # A shallow clone's oldest commit looks like the one that set it.
    if _git("rev-parse", "--is-shallow-repository") != "false":
        return None
    bump = _git("log", "-1", "--format=%H", f'-Sversion = "{base}"',
                "HEAD", "--", _ANCHOR)
    if not bump:
        return None
    count = _git("rev-list", "--count", f"{bump}..{rev}")
    return int(count) if count and count.isdigit() else None


def _numbered(base: str, count: int | None) -> str:
    match = re.fullmatch(r"(\d+\.\d+)\.0", base)
    if not match or count is None:
        return base
    return f"{match.group(1)}.{count}"


def repo_version(tool: str = "llm-tool-common") -> str:
    """The tool's release number, independent of other packages' commits."""
    base = _base(tool)
    if not _legacy_checkout():
        return base
    sha = _git("rev-parse", "--short=7", "HEAD")
    if not sha:
        return base
    count = _commits_since_bump(base, "HEAD")
    if count == 0:
        return base
    return f"{_numbered(base, count)}_g{sha}"


def published_version(tool: str = "llm-tool-common") -> str:
    """Telemetry never includes a local commit ID or private commit count."""
    base = _base(tool)
    if not _legacy_checkout():
        return base
    shared = _git("merge-base", "HEAD", f"origin/{update_check.BRANCH}")
    return _numbered(base, _commits_since_bump(base, shared) if shared else None)


class VersionAction(argparse.Action):
    """argparse's ``version`` action, asking only when the option is given."""

    def __init__(self, option_strings: list[str], dest: str, tool: str | None = None, **_: Any):
        self.tool = tool
        super().__init__(option_strings, argparse.SUPPRESS, nargs=0,
                         default=argparse.SUPPRESS,
                         help="show program's version number and exit")

    def __call__(self, parser: argparse.ArgumentParser, *_: Any) -> None:
        # Not parser.exit(message): that prints to stderr.
        print(f"{parser.prog} {repo_version(self.tool or parser.prog)}")
        parser.exit()


def version_option(prog_name: str) -> Callable[[Any], Any]:
    """click's ``version_option``, asking only when the option is given."""
    import click

    def show(ctx: click.Context, _param: click.Parameter, value: bool) -> None:
        if value and not ctx.resilient_parsing:
            click.echo(f"{prog_name}, version {repo_version(prog_name)}")
            ctx.exit()

    return click.option("--version", is_flag=True, expose_value=False,
                        is_eager=True, callback=show,
                        help="Show the version and exit.")
