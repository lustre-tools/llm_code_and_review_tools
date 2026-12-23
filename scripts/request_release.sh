#!/usr/bin/env bash
# make release [STEPS="lreview:major"] [VERSION=X.Y.Z]
#
# Previews the release of origin/main in a scratch worktree (your checkout
# is not touched), asks, then pushes the annotated request tag
# release/<version> that starts the release workflow. Every changed
# package takes a minor step unless STEPS names it major; VERSION
# defaults to the next one.
set -euo pipefail

die() { echo "release: $*" >&2; exit 1; }

top=$(git rev-parse --show-toplevel)
python=${PYTHON:-python3}
read -r -a steps <<< "${STEPS:-}"
args=()
for step in ${steps[@]+"${steps[@]}"}; do
    args+=("--step=$step")
done

git -C "$top" fetch -q origin --tags
work=$(mktemp -d)
trap 'git -C "$top" worktree remove --force "$work" >/dev/null 2>&1; rm -rf "$work"' EXIT
git -C "$top" worktree add -q --detach "$work" origin/main
cd "$work"

version=${VERSION:-$("$python" scripts/release.py --next ${args[@]+"${args[@]}"})}
"$python" scripts/release.py "$version" ${args[@]+"${args[@]}"}
echo
echo "Changed packages take a minor step; STEPS=\"name:major\" for a major one."
read -r -p "Push release/$version for $(git log -1 --format='%h %s')? [y/N] " answer
[[ $answer == [yY]* ]] || die "nothing pushed"

message="Release $version"
if (( ${#steps[@]} )); then
    message+=$'\n'
    for step in "${steps[@]}"; do
        message+=$'\n'"${step%%:*}: ${step#*:}"
    done
fi
git tag -a "release/$version" -m "$message" HEAD
git push -q origin "refs/tags/release/$version" ||
    { git tag -d "release/$version" >/dev/null; die "push failed, tag removed"; }
echo "Pushed release/$version. The release workflow builds and publishes v$version."
