#!/usr/bin/env bash
# Only for the publish job, in a fresh checkout of the request tag.
set -euo pipefail

release_error() {
    echo "Release failed. $1" >&2
    exit 1
}

version=${GITHUB_REF_NAME#release/}
tag="v$version"
ref="refs/tags/$tag"
request=$(git rev-parse HEAD)
test "$GITHUB_REF_NAME" = "release/$version" || release_error "Unexpected request tag."
test "$(git rev-parse "refs/tags/$GITHUB_REF_NAME^{commit}")" = "$request" ||
    release_error "The request tag moved."
git merge-base --is-ancestor HEAD origin/main || release_error "Request is outside main."

wheel="dist/llm_code_and_review_tools-$version-py3-none-any.whl"
wheels=(dist/*.whl)
[[ ${#wheels[@]} == 1 && -f $wheel ]] || release_error "Expected exactly one wheel: $wheel"
assets=("$wheel" dist/versions.json dist/SHA256SUMS)
for file in "${assets[@]}" dist/notes.md; do
    [[ -s $file ]] || release_error "Missing or empty file: $file"
done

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
    python3 scripts/release.py "$version" --prepare > /dev/null
    git add -- */pyproject.toml */CHANGELOG.md
    test "$(git write-tree)" = "$RELEASE_TREE" || release_error "The tested tree differs."
    git config user.name 'github-actions[bot]'
    git config user.email '41898282+github-actions[bot]@users.noreply.github.com'
    git commit -m "Release $tag"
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
