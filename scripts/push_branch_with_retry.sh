#!/usr/bin/env bash
set -euo pipefail

branch=${1:?language branch required}
if [[ "${2:-}" == --validated-base ]]; then
  base=${3:?validated chapter base commit required}
  if [[ "$(git symbolic-ref --short HEAD)" != "$branch" ]] ||
     ! git merge-base --is-ancestor "$base" HEAD; then
    echo "The validated chapter revision does not descend from the expected $branch base" >&2
    exit 1
  fi
  # Compare and swap the branch tip. The ancestry check above limits this to a
  # fast-forward from the expected base. A rebase would invalidate the build.
  git push --force-with-lease="refs/heads/$branch:$base" origin "HEAD:refs/heads/$branch"
  exit 0
fi

max_attempts=8

for ((attempt = 1; attempt <= max_attempts; attempt++)); do
  if git push --set-upstream origin "HEAD:refs/heads/$branch"; then
    exit 0
  fi

  if ((attempt == max_attempts)); then
    echo "Failed to push $branch after $max_attempts attempts" >&2
    exit 1
  fi

  echo "Push to $branch failed (attempt $attempt/$max_attempts); refreshing the branch" >&2
  if git fetch origin "+refs/heads/${branch}:refs/remotes/origin/${branch}"; then
    if ! git merge-base --is-ancestor "origin/$branch" HEAD; then
      if ! git rebase "origin/$branch"; then
        git rebase --abort
        echo "The translation conflicts with a concurrent update to $branch" >&2
        exit 1
      fi
      continue
    fi
  fi
  sleep $((attempt * 2))
done
