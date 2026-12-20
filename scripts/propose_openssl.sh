#!/usr/bin/env bash
# Runs only after verifying a candidate on main. Never overwrite remote changes.
set -euo pipefail
[[ "$VERSION" =~ ^4\.1\.[0-9]+$ ]]
branch="codex/openssl-$VERSION"
ref="refs/heads/$branch"
title="Update OpenSSL to $VERSION"

remote_git() {
    git -c credential.helper= -c 'credential.helper=!gh auth git-credential' "$@"
}

# A same-named head from another repository cannot satisfy this proposal.
open=$(gh api "repos/$GITHUB_REPOSITORY/pulls?state=open&head=$GITHUB_REPOSITORY_OWNER:$branch&base=main" |
    jq -er --arg repo "$GITHUB_REPOSITORY" --arg branch "$branch" '
        if type != "array" then error("invalid PR response") else
        [.[] | select(.head.repo.full_name == $repo and .head.ref == $branch and .base.ref == "main")]
        | if length == 0 then "absent"
          elif length == 1 then .[0].head.sha
          else error("ambiguous PR") end end')

base=$(git rev-parse HEAD)
refs=$(remote_git ls-remote --heads origin refs/heads/main "$ref")
if [[ $(awk '$2 == "refs/heads/main" {print $1}' <<< "$refs") != "$base" ]]; then
    echo "main changed. Re-run maintenance from current main." >&2
    exit 1
fi
existing=$(awk -v ref="$ref" '$2 == ref {print $1}' <<< "$refs")
if [[ "$open" != absent && ( -z "$existing" || "$open" != "$existing" ) ]]; then
    echo "PR head changed or missing. Inspect $branch manually." >&2
    exit 1
fi

git add Dockerfile scripts/check_versions.py docs/deploy.md docs/release.md
git -c 'user.name=github-actions[bot]' -c 'user.email=41898282+github-actions[bot]@users.noreply.github.com' \
    commit -m "$title"

if [[ -n "$existing" ]]; then
    remote_git fetch --no-tags origin "$ref"
    [[ $(git rev-parse FETCH_HEAD) == "$existing" ]]
    if [[ "$open" != absent ]]; then
        # Require every verified replacement in the PR head, allowing unrelated
        # edits. Read blobs through a temporary index, never execute PR code.
        index=$(mktemp -d)
        trap 'rm -rf "$index"' EXIT
        export GIT_INDEX_FILE="$index/index"
        git read-tree "$existing"
        git diff --unified=0 "$base" HEAD | git apply --cached --reverse --check --unidiff-zero - || {
            echo "Incomplete or changed OpenSSL patch in $branch. Inspect the PR manually." >&2
            exit 1
        }
        echo "Already proposed at $branch ($existing)"
        exit 0
    fi

    # A push may have succeeded before PR creation failed. Compare the effective
    # change on today's main, tolerating unrelated commits since the first push.
    if ! merged=$(git merge-tree --write-tree "$base" "$existing") ||
        [[ "$merged" != "$(git rev-parse 'HEAD^{tree}')" ]]; then
        echo "Inspect diverged branch $branch manually" >&2
        exit 1
    fi
else
    # Empty expected value means create only, even if another writer races us.
    remote_git push --force-with-lease="$ref:" origin "HEAD:$ref"
fi
expected=${existing:-$(git rev-parse HEAD)}
draft=$(gh pr create --repo "$GITHUB_REPOSITORY" --draft --base main --head "$branch" --title "$title" \
    --body "The verified update targets commit $expected. If the head differs, review it manually. Check both native images before merging. $GITHUB_SERVER_URL/$GITHUB_REPOSITORY/actions/runs/$GITHUB_RUN_ID")
actual=$(gh pr view "$draft" --repo "$GITHUB_REPOSITORY" --json headRefOid --jq .headRefOid)
echo "Draft $draft: expected $expected, observed $actual"
if [[ "$actual" != "$expected" ]]; then
    echo "Draft head changed. Inspect the PR manually." >&2
    exit 1
fi
