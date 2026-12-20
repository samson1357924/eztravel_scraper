#!/usr/bin/env bash
# Runs only after verifying a candidate on main. Never overwrite remote changes.
set -euo pipefail
[[ "$VERSION" =~ ^4\.1\.[0-9]+$ ]]
branch="codex/openssl-$VERSION"
ref="refs/heads/$branch"
title="Update OpenSSL to $VERSION"
open=$(gh api "repos/$GITHUB_REPOSITORY/pulls?state=open&head=$GITHUB_REPOSITORY_OWNER:$branch&base=main" \
    --jq '.[].html_url')
if [[ -n "$open" ]]; then
    echo "Already proposed at $open"
    exit 0
fi

git add Dockerfile scripts/check_versions.py docs/deploy.md docs/release.md
git -c 'user.name=github-actions[bot]' -c 'user.email=41898282+github-actions[bot]@users.noreply.github.com' \
    commit -m "$title"

remote_git() {
    git -c credential.helper= -c 'credential.helper=!gh auth git-credential' "$@"
}
existing=$(remote_git ls-remote --heads origin "$ref")
if [[ -n "$existing" ]]; then
    # PR creation may have failed after a successful push.
    remote_git fetch --no-tags origin "$ref"
    git diff --quiet HEAD FETCH_HEAD || {
        echo "Inspect diverged branch $branch manually" >&2
        exit 1
    }
else
    remote_git push origin "HEAD:$ref"
fi
gh pr create --repo "$GITHUB_REPOSITORY" --draft --base main --head "$branch" --title "$title" \
    --body "Verified upstream signature, release version and SHA256. Review the patch and check both native images before merging. $GITHUB_SERVER_URL/$GITHUB_REPOSITORY/actions/runs/$GITHUB_RUN_ID"
