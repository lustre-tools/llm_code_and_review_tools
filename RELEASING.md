# Releasing the tools

A maintainer pushes one **request tag** on the tip of `main`. GitHub
Actions builds one wheel for the whole toolkit and advances `main` by
one release commit. The **release tag** points to that commit, so the
wheel's version inventory matches the sources and changelogs. The request tag stays
on the original commit.

## One-time setup

* Enable GitHub Actions. Restrict creation of `release/*` tags to
  maintainers using a [tag ruleset](https://docs.github.com/en/repositories/configuring-branches-and-merges-in-your-repository/managing-rulesets/available-rules-for-rulesets).
  Protect both `release/*` and `v*` against updates and deletion.
* The publish job needs `contents: write` and permission to fast-forward
  `main`, create `v*` tags and publish GitHub Releases. Check branch and
  tag rules before the first release. If `main` requires a PR or signed
  commits, the default Actions token may be unable to push. Keep those
  protections and arrange an approved release identity before using this
  workflow. Build and tests only have read access.

## Request a release

After merging the changes, use a full checkout with Python 3.11 or later.
For the first release run

```bash
git switch main
git fetch origin --tags
git merge --ff-only origin/main
make release-preview VERSION=1.0.0
git tag -a release/1.0.0 -m "Release 1.0.0" origin/main
git push origin refs/tags/release/1.0.0
```

The preview reads committed changes at HEAD. Check that HEAD matches
`origin/main` before relying on it. For subsequent releases choose a
higher bundle number in `X.Y.Z` form with no leading zeros. For example,
`release/1.0.1` may contain `jira-tool 0.7.1`, `gerrit-cli 0.8.0` and
`lreview 0.7.0`. Use the package version for compatibility checks.

## Package versions and changelogs

The first release starts every existing tool at `0.7.0`. This keeps
versions moving forward from the shared `0.6.x` builds already reported
to telemetry. The wheel has its own version, such as `1.0.0`.

CI writes `0.7.0` to each tool's `pyproject.toml` and first `CHANGELOG.md`
heading. The initial section lists changes since that tool adopted the
shared version. Earlier commits contribute notes without raising the
starting version. Older changelog sections are preserved. A package
already above `0.7.0` keeps its higher version.

Run `./install.sh` after pulling the release commit to refresh editable
package metadata. A package added after the first release keeps the
initial version declared in its own `pyproject.toml`. Directories with
only test configuration, including `patch_shepherd`, have no package.

Subsequent releases compare each package directory with the latest
reachable `vX.Y.Z` tag. The comparison includes tests, docs and packaging
files and skips the generated `CHANGELOG.md`. A change confined to
`llm_tool_common` advances only that package. A change to a shared public
interface may also require adapting callers and updating their dependency
constraints. Review these together before tagging.

Write commit subjects for users. The [Conventional Commits](https://www.conventionalcommits.org/en/v1.0.0/)
markers determine the [SemVer](https://semver.org/) increment. The highest
impact wins for each package. File paths decide which packages a commit
affects, even when the subject has a scope.

| Commit example | From 1.2.3 |
| --- | --- |
| `fix(jira): handle an empty search result` | 1.2.4 |
| `feat(gerrit): add a filter for reviewers` | 1.3.0 |
| `feat(cli)!: remove a command` or a `BREAKING CHANGE:` footer | 2.0.0 |
| `jira: improve error messages` or other unmarked commits | 1.2.4 |

Use the markers on commits that land, including squash subjects. Merge
commits are omitted from the notes. When the net diff of a package is
empty, its version and changelog stay unchanged. A release with no package
changes stops before publication. Leave version lines and changelogs
alone in ordinary PRs.

Before the first release the shared CLI helpers still display legacy
Git build numbers. Starting with the first tag, `--version`, `describe`
where available, and telemetry report the corresponding package version,
including `0.x` releases.
Use `git rev-parse HEAD` to identify a development checkout precisely.

## What the workflow publishes

The [release workflow](.github/workflows/release.yml) prepares versions
and notes, then rebuilds the complete toolkit from the staged Git tree.
Even a release changing only Jira includes all commands, their package
data and the shared code. The build needs no earlier release downloads.
CI installs the wheel, runs `pip check`, compares the embedded inventory
and every command's `--version` with the prepared projects, and runs
`make unit-test`. The publish job verifies checksums, regenerates the
release files in a fresh checkout and compares its Git tree ID with the
tested tree. It pushes the release commit and annotated tag
[atomically](https://git-scm.com/docs/git-push#Documentation/git-push.txt---atomic).
It then publishes one GitHub Release with per-tool notes and three assets.
There is no PyPI upload.

* `llm_code_and_review_tools-1.0.0-py3-none-any.whl` installs the complete
  toolkit. Its version comes from `release/1.0.0`.
* `versions.json` is the same inventory embedded in the wheel. Its
  `release` field identifies the bundle and `tools` maps each distribution
  name to its individual version.
* `SHA256SUMS` covers the wheel and the inventory. Download all three
  files and run `shasum -a 256 -c SHA256SUMS` to check them.

## Installing a fixed release

Follow the [wheel installation instructions](README.md#fixed-release).
Keep the wheel and editable installs in separate environments because
they provide the same Python modules and commands. The wheel includes
`llm-tool-common` and the repository's `gerrit-cli`. Pip resolves only
external dependencies. Their versions can vary between installations.
To include the optional Linux vmcore dependency, run

```bash
python -m pip install './llm_code_and_review_tools-1.0.0-py3-none-any.whl[drgn]'
```

The Git checkout remains the way to use `./install.sh --update`, automatic
updates and linked skills. A wheel installation has no Git update step.
External agents and review prompts for `lreview` still require setup.

## Recovery

* If `main` advances during the build, or the Git server refuses either
  update, neither ref is published by that push. For a changed tip, use
  a fresh request number after checking the new commits.
* For a transient failure, rerun the workflow from the Actions page.
  If the final tag already exists, the workflow verifies its parent,
  tree and membership in `main` before resuming the GitHub upload.
  A published release is left alone. Fix released code with a new tag.
