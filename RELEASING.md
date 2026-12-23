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

After merging the changes, from any checkout with Python 3.11 or later:

```bash
make release                          # every changed tool: one minor step
make release STEPS="lreview:major"    # lreview: major, the rest: minor
```

It fetches, previews the release of `origin/main` in a scratch worktree
(your checkout and branch are not touched), asks, then pushes the
annotated request tag `release/X.Y.Z` with the major steps in its
message. The bundle version is the latest `vX.Y.Z` moved one minor step,
or one major step if a tool takes one (`VERSION=X.Y.Z` to choose
another). Answer no, change `STEPS`, and run it again until the preview
is right.

By hand, the same is:

```bash
make release-preview VERSION=2.0.0 STEPS="lreview:major"   # previews HEAD
git tag -a release/2.0.0 -m "Release 2.0.0

lreview: major" origin/main
git push origin refs/tags/release/2.0.0
```

A bundle version such as `0.8.0` may contain `jira-tool 0.8.0`,
`gerrit-cli 0.8.0` and `lreview 0.7.0` (unchanged). Use the package
version for compatibility checks.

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

Write commit subjects for users and name the tool, as in
`jira: handle an empty search result`; no Conventional Commits prefixes
and no version markers in commits. Each subject goes into the changelog
of the packages whose files the commit touches, whatever the subject
names. The entry links the pull request whose merge brought the
commit in (or a squash subject's `(#N)`); a commit pushed straight to
`main` shows its hash.

Versions follow [SemVer](https://semver.org/) numbers and need no
markers:

* **Patch, per commit.** In a git checkout every commit to a package's
  directory since its release is one patch step: `--version` shows
  `0.7.5_g<sha>` for the 5th, telemetry `0.7.5` (commits on `origin/main`
  only). The generated `CHANGELOG.md` does not count. Nothing is written
  to `pyproject.toml` between releases.
* **Minor, per release.** A release takes every changed package one
  minor step, `0.7.5` to `0.8.0`. Released versions end in `.0`.
* **Major, when the maintainer says so**, in the request tag's message,
  one line each:

```
Release 2.0.0

lreview: major
```

A name that is not a package changed since the previous release stops
the release. The tag must be annotated (`git tag -a`).

Merge
commits are omitted from the notes. When the net diff of a package is
empty, its version and changelog stay unchanged. A release with no package
changes stops before publication. Leave version lines and changelogs
alone in ordinary PRs.

A wheel reports its packages' release versions. A checkout reports the
release plus its commits as above, `--version` with the commit it runs.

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
