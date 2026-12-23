#!/usr/bin/env python3
"""Preview the release of HEAD. Only --prepare writes release files."""

import argparse
import functools
import re
import subprocess
import tomllib
from datetime import date
from pathlib import Path


def git(*args: str, raw: bool = False) -> str:
    output = subprocess.check_output(["git", *args], text=True, encoding="utf-8")
    return output if raw else output.rstrip("\n")


NUMBER = r"(?:0|[1-9][0-9]*)"
VERSION = re.compile(rf"{NUMBER}\.{NUMBER}\.{NUMBER}")
# Commits carry no version marker. In a checkout each commit to a tool
# counts as a patch step (llm_tool_common.version); a release is a minor
# step for every changed package. A major step is the maintainer's call:
# one "<package>: major" line each in the request tag's message.
MINOR, MAJOR = 2, 3
STEP_LINE = re.compile(r"^\s*([A-Za-z0-9][\w.-]*):\s*major\s*$", re.M | re.I)

# Changelog entries link the pull request that brought a commit in.
REPOSITORY = "https://github.com/lustre-tools/llm_code_and_review_tools"
PULL_MERGE = re.compile(r"^Merge pull request #(\d+) ")
PULL_SQUASH = re.compile(r" \(#(\d+)\)$")
# Conventional Commits prefixes some commits carry; "fix(jira): x" is
# written "jira: x" in the changelog, a bare "feat: x" is just "x".
CONVENTIONAL = re.compile(
    r"^(?:feat|fix|perf|refactor|docs|chore|tests?|build|ci|style|revert)(?:\(([^)]+)\))?!?:\s+")

# Start above every shared 0.6.x build already reported to telemetry.
FIRST_TOOL_VERSION = "0.7.0"


def numbers(version: str) -> tuple[int, ...]:
    if not VERSION.fullmatch(version):
        raise ValueError(f"expected X.Y.Z without leading zeros, got {version!r}")
    return tuple(map(int, version.split(".")))


def latest_release() -> str | None:
    if git("rev-parse", "--is-shallow-repository") != "false":
        raise ValueError("fetch the full history and tags before releasing")
    tags = git("tag", "--merged", "HEAD", "--list", "v*").splitlines()
    return max((tag for tag in tags if VERSION.fullmatch(tag[1:])),
               key=lambda tag: numbers(tag[1:]), default=None)


def next_version(steps: dict[str, int]) -> str:
    """A minor step, or a major one if a package in it takes one."""
    previous = latest_release()
    if not previous:
        raise ValueError("no previous release: give the version")
    return increment(previous[1:], max(steps.values(), default=MINOR))


def previous_release(version: str) -> str | None:
    target = numbers(version)
    previous = latest_release()
    # A clone without tags must never replay the initial migration.
    if not previous:
        last = git("log", "--first-parent", "-1", "--format=%s", "-E",
                   r"--grep=^Release v[0-9]+\.[0-9]+\.[0-9]+$", "HEAD")
        if last.startswith("Release v"):
            raise ValueError(f"{last} found in history, check for missing release tags")
    if previous and target <= numbers(previous[1:]):
        raise ValueError(f"v{version} must be newer than {previous}")
    return previous


def projects(ref: str) -> dict[Path, dict]:
    """Only tracked, top-level distributions. Some test suites also have TOML."""
    result = {}
    for name in git("ls-tree", "-r", "--name-only", ref).splitlines():
        path = Path(name)
        if len(path.parts) == 2 and path.name == "pyproject.toml":
            project = tomllib.loads(git("show", f"{ref}:{path}")).get("project")
            if project:
                numbers(project["version"])
                result[path] = project
    return result


def parse_steps(text: str) -> dict[str, int]:
    """The "<package>: major" lines of a request tag message."""
    return {name: MAJOR for name in STEP_LINE.findall(text)}


def requested_steps(version: str) -> dict[str, int]:
    """The steps named in the request tag release/<version>, if it exists."""
    ref = f"refs/tags/release/{version}"
    kind = git("for-each-ref", "--format=%(objecttype)", ref)
    if not kind:
        return {}
    if kind != "tag":
        raise ValueError(f"release/{version} must be an annotated tag (git tag -a)")
    return parse_steps(git("for-each-ref", "--format=%(contents)", ref))


@functools.cache
def pull_requests(since: str, head: str) -> dict[str, str]:
    """Commit -> number of the pull request whose merge brought it in."""
    found = {}
    log = git("log", "--first-parent", "--merges", "--format=%P%x00%s", f"{since}..{head}")
    for line in log.splitlines():
        parents, subject = line.split("\0", 1)
        first, second = parents.split()[:2]
        number = PULL_MERGE.match(subject)
        if number:
            for sha in git("rev-list", f"{first}..{second}").splitlines():
                found.setdefault(sha, number[1])
    return found


def note(sha: str, subject: str, pulls: dict[str, str]) -> str:
    number = pulls.get(sha)
    squashed = PULL_SQUASH.search(subject)
    if squashed:
        subject, number = subject[:squashed.start()], squashed[1]
    if number:
        return f"- {subject} ([#{number}]({REPOSITORY}/pull/{number}))"
    return f"- {subject} ({sha[:12]})"


def entry(message: str) -> str:
    """The changelog note for one commit: its subject, without a type prefix."""
    lines = message.strip().splitlines()
    subject = lines[0] if lines else "Update package"
    prefix = CONVENTIONAL.match(subject)
    if prefix:
        subject = (f"{prefix[1]}: " if prefix[1] else "") + subject[prefix.end():]
    return subject


def changes(directory: Path, previous: str) -> list[str]:
    paths = (str(directory), f":(exclude){directory}/CHANGELOG.md")
    if not git("diff", "--name-only", previous, "HEAD", "--", *paths):
        return []

    log = git("log", "--no-merges", "-z", "--format=%H%x00%B",
              f"{previous}..HEAD", "--", *paths)
    fields = iter(log.removesuffix("\0").split("\0"))
    pulls = pull_requests(git("rev-parse", previous), git("rev-parse", "HEAD"))
    entries = [note(sha, entry(message), pulls) for sha, message in zip(fields, fields)]
    return entries or ["- Update package during merge."]


def increment(current: str, level: int) -> str:
    major, minor, patch = numbers(current)
    return {1: f"{major}.{minor}.{patch + 1}", 2: f"{major}.{minor + 1}.0",
            3: f"{major + 1}.0.0"}[level]


def changelog(path: Path, name: str, heading: str, entries: list[str]) -> str:
    original = path.read_text() if path.exists() else f"# {name} changelog\n"
    first = re.search(r"^## ", original, re.M)
    index = first.start() if first else len(original)
    section = "\n".join([heading, "", *entries])
    return f"{original[:index].rstrip()}\n\n{section}\n\n{original[index:]}".rstrip() + "\n"


def plan(version: str, steps: dict[str, int] | None = None) -> tuple[dict[Path, str], str]:
    """steps: package name -> MAJOR; default: what the request tag names."""
    previous = previous_release(version)
    steps = requested_steps(version) if steps is None else steps
    unused = set(steps)
    old = projects(previous) if previous else {}
    # The request tag supplies a stable date even if a failed job runs tomorrow.
    day = git("for-each-ref", "--format=%(creatordate:short)",
              f"refs/tags/release/{version}") or date.today().isoformat()
    edits = {}
    notes = []
    for path, project in projects("HEAD").items():
        name, current = project["name"], project["version"]
        log = path.with_name("CHANGELOG.md")
        if path.is_symlink() or log.is_symlink():
            raise ValueError(f"refusing to write through a symlink in {path.parent}")
        if previous and path in old:
            if old[path]["version"] != current:
                raise ValueError(f"{path} version changed outside a release")
            entries = changes(path.parent, previous)
            if not entries:
                continue
            new = increment(current, steps.get(name, MINOR))
            unused.discard(name)
        else:
            # A package joining later keeps its declared version.
            new = current
            entries = [f"- First tagged release. {project.get('description', '')}".rstrip()]
            if not previous:
                new = max(current, FIRST_TOOL_VERSION, key=numbers)
                # Each package joined the shared version at a different point.
                # Include changes since then without incrementing the baseline.
                shared = git("log", "-1", "--format=%H", f'-Sversion = "{current}"',
                             "HEAD", "--", str(path))
                if shared:
                    pending = changes(path.parent, shared)
                    entries.extend(pending)

        if new != current:
            source = git("show", f"HEAD:{path}", raw=True)
            text, replacements = re.subn(rf'^version = "{re.escape(current)}"$',
                                         f'version = "{new}"', source, count=1, flags=re.M)
            if replacements != 1 or tomllib.loads(text)["project"]["version"] != new:
                raise ValueError(f"cannot update [project].version in {path}")
            edits[path] = text
        edits[log] = changelog(log, name, f"## {new} - {day}", entries)
        notes.append("\n".join([f"## {name} {new}", "", *entries]))
    if not edits:
        raise ValueError("no packages changed since the previous release")
    if previous and unused:
        raise ValueError(f"no changes to release in {', '.join(sorted(unused))}")
    return edits, "\n\n".join(notes)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("version", nargs="?", help="bundle version, e.g. 1.0.0")
    parser.add_argument("--next", action="store_true", help="print the next bundle version and stop")
    parser.add_argument("--prepare", action="store_true", help="write pyproject.toml and CHANGELOG.md")
    parser.add_argument("--step", action="append", metavar="PACKAGE:major",
                        help="instead of the request tag's (the rest: minor)")
    args = parser.parse_args()
    try:
        if git("rev-parse", "--show-prefix"):
            raise ValueError("run from the repository root")
        if args.prepare and git("status", "--porcelain"):
            raise ValueError("prepare requires a clean checkout")
        steps = None
        if args.step is not None:
            text = "\n".join(args.step)
            steps = parse_steps(text)
            if len(steps) != len(args.step):
                raise ValueError(f"expected PACKAGE:major, got {args.step}")
        if args.next:
            print(next_version(steps or {}))
            return
        if not args.version:
            raise ValueError("give the version, or --next")
        edits, notes = plan(args.version, steps)
        if args.prepare:
            for path, text in edits.items():
                path.write_text(text)
        print(notes)
    except (ValueError, OSError, subprocess.CalledProcessError) as error:
        parser.error(str(error))


if __name__ == "__main__":
    main()
