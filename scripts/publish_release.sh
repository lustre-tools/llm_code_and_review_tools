#!/usr/bin/env bash
# Only for the publish job, in a fresh checkout of the tested commit.
set -euo pipefail

release_error() {
    echo "Release failed. $1" >&2
    exit 1
}

version=$RELEASE_VERSION
tag="v$version"
ref="refs/tags/$tag"
request=$(git rev-parse HEAD)

wheel="dist/llm_code_and_review_tools-$version-py3-none-any.whl"
wheels=(dist/*.whl)
[[ ${#wheels[@]} == 1 && -f $wheel ]] || release_error "Expected exactly one wheel: $wheel"
assets=("$wheel" dist/versions.json dist/SHA256SUMS)
for file in "${assets[@]}" dist/notes.md; do
    [[ -s $file ]] || release_error "Missing or empty file: $file"
done

python3 scripts/release_ci.py --verify
if git show-ref --verify --quiet "$ref"; then
    # A previous attempt may have pushed successfully before gh failed.
    # Never repurpose a tag belonging to another request or another tree.
    test "$(git log -1 --format=%P "$ref")" = "$request" &&
        test "$(git rev-parse "$ref^{tree}")" = "$RELEASE_TREE" &&
        git merge-base --is-ancestor "$ref" origin/main ||
        release_error "$tag already exists and does not match the tested release on main."
else
    test "$request" = "$(git rev-parse origin/main)" ||
        release_error "main advanced during the build. Request a new release."
    git config user.name 'github-actions[bot]'
    git config user.email '41898282+github-actions[bot]@users.noreply.github.com'
    if [[ $RELEASE_SNAPSHOT == true ]]; then
        git commit -m "Snapshot $tag"
        git push origin HEAD:refs/heads/main
        exit 0
    fi
    # Promoting a snapshot can leave every package file unchanged. Record
    # the public boundary and restart the interval even in that case.
    git commit --allow-empty -m "Release $tag" -m "Release-Date: $RELEASE_DAY"
    git tag -a "$tag" -m "Release $tag"
    git push --atomic origin HEAD:refs/heads/main "$ref:$ref"
fi

if draft=$(gh release view "$tag" --json isDraft --jq .isDraft); then
    if [[ $draft == true ]]; then
        gh release upload "$tag" "${assets[@]}" --clobber
        gh release edit "$tag" --notes-file dist/notes.md --draft=false
    fi
else
    gh release create "$tag" --verify-tag --title "LLM Code and Review Tools $tag" \
        --notes-file dist/notes.md "${assets[@]}"
fi
