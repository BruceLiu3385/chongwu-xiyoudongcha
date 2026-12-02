#!/usr/bin/env bash
set -euo pipefail

base=/opt/xiyou-workbench
checkout="$base/app"
service=xiyou-workbench.service

if [[ $# -lt 1 || $# -gt 2 || ! $1 =~ ^[0-9a-f]{40}$ ]]; then
    printf 'Usage: bash deploy/update.sh <full GitHub main commit SHA> [release.bundle]\n' >&2
    exit 2
fi
expected=$1
bundle=
if [[ $# == 2 ]]; then
    bundle=$(realpath -e "$2")
fi

exec 9>"$base/.deployment.lock"
if ! flock -n 9; then
    printf 'Another workbench deployment is already running.\n' >&2
    exit 1
fi

cd "$checkout"
if [[ $(git symbolic-ref --quiet --short HEAD) != main || -n $(git status --porcelain) ]]; then
    printf 'Deployment requires a clean main checkout at %s.\n' "$checkout" >&2
    exit 1
fi

git_http=(git -c protocol.version=0 -c http.version=HTTP/1.1)
remote_head=$(timeout 25 "${git_http[@]}" ls-remote --exit-code origin refs/heads/main)
read -r published ref <<< "$remote_head"
if [[ $published != "$expected" || $ref != refs/heads/main ]]; then
    printf 'GitHub main is %s; expected %s.\n' "$published" "$expected" >&2
    exit 1
fi
if [[ -n $bundle ]]; then
    git bundle verify "$bundle"
    git fetch "$bundle" refs/heads/main:refs/remotes/origin/main
else
    timeout 90 "${git_http[@]}" fetch origin refs/heads/main:refs/remotes/origin/main
fi
target=$(git rev-parse refs/remotes/origin/main)
current=$(git rev-parse HEAD)
if [[ $target != "$expected" ]] || ! git merge-base --is-ancestor "$current" "$target"; then
    printf 'Cannot fast-forward %s to the requested GitHub main commit %s. Fetched: %s\n' \
        "$current" "$expected" "$target" >&2
    exit 1
fi

staging=$(mktemp -d)
trap 'rm -r -- "$staging"' EXIT
git archive "$target" requirements.txt deploy/requirements.txt | tar -x -C "$staging"
"$base/venv/bin/python" -m pip install -r "$staging/deploy/requirements.txt"

git merge --ff-only "$target"
systemctl restart "$service"
for attempt in {1..25}; do
    if systemctl is-active --quiet "$service" &&
        curl --fail --silent --max-time 3 http://127.0.0.1:8765/api/auth/session > /dev/null; then
        printf 'Deployed %s to %s.\n' "$(git rev-parse HEAD)" "$service"
        exit 0
    fi
    sleep 1
done
printf 'The workbench did not become healthy after restarting %s.\n' "$service" >&2
exit 1
