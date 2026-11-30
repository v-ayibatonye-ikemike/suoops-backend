#!/usr/bin/env bash
set -Eeuo pipefail
root="$(cd "$(dirname "$0")/.." && pwd)"
source "$root/deploy/automation/github-deploy.sh"
temporary="$(mktemp -d)"
trap 'rm -f "$temporary/change.patch" "$temporary/unsafe.patch"; rm -rf "$temporary/repository" "$temporary/live" "$temporary/staged" "$temporary/conflict" "$temporary/rejected" "$temporary/clean" "$temporary/unsafe-staged" "$temporary/infrastructure-staged"; rmdir "$temporary"' EXIT
git init --quiet "$temporary/repository"
git -C "$temporary/repository" config user.email tests@suoops.com
git -C "$temporary/repository" config user.name Deployment-tests
printf 'old\n' >"$temporary/repository/app.txt"
git -C "$temporary/repository" add app.txt
git -C "$temporary/repository" commit --quiet -m baseline
before="$(git -C "$temporary/repository" rev-parse HEAD)"
mkdir "$temporary/live"
printf 'old\n' >"$temporary/live/app.txt"
printf 'preserve\n' >"$temporary/live/backend.env"
printf 'new\n' >"$temporary/repository/app.txt"
git -C "$temporary/repository" commit --quiet -am change
after="$(git -C "$temporary/repository" rev-parse HEAD)"
stage_delta "$temporary/repository/.git" "$before" "$after" "$temporary/live" \
    "$temporary/staged" "$temporary/change.patch"
[[ "$(cat "$temporary/staged/app.txt")" == new ]]
cmp "$temporary/live/backend.env" "$temporary/staged/backend.env"
[[ "$(cat "$temporary/live/app.txt")" == old ]]
if (stage_delta "$temporary/repository/.git" "$after" "$before" "$temporary/live" \
    "$temporary/rejected" "$temporary/change.patch"); then
    fail "A non-descendant commit must be rejected."
fi
mkdir "$temporary/conflict"
printf 'local change\n' >"$temporary/conflict/app.txt"
if (stage_delta "$temporary/repository/.git" "$before" "$after" "$temporary/conflict" \
    "$temporary/rejected" "$temporary/change.patch"); then
    fail "Conflicting source must be rejected."
fi
printf 'not a real credential\n' >"$temporary/repository/backend.env"
git -C "$temporary/repository" add backend.env
git -C "$temporary/repository" commit --quiet -m unsafe-file
unsafe="$(git -C "$temporary/repository" rev-parse HEAD)"
mkdir "$temporary/clean"
printf 'new\n' >"$temporary/clean/app.txt"
if (stage_delta "$temporary/repository/.git" "$after" "$unsafe" "$temporary/clean" \
    "$temporary/unsafe-staged" "$temporary/unsafe.patch"); then
    fail "Credential files must be rejected."
fi
[[ ! -e "$temporary/unsafe-staged" ]]
git -C "$temporary/repository" rm --quiet backend.env
mkdir -p "$temporary/repository/deploy/vps"
printf 'infrastructure\n' >"$temporary/repository/deploy/vps/docker-compose.yml"
git -C "$temporary/repository" add deploy/vps/docker-compose.yml
git -C "$temporary/repository" commit --quiet -m infrastructure
infrastructure="$(git -C "$temporary/repository" rev-parse HEAD)"
if (stage_delta "$temporary/repository/.git" "$after" "$infrastructure" "$temporary/clean" \
    "$temporary/infrastructure-staged" "$temporary/unsafe.patch"); then
    fail "Unreviewed VPS infrastructure changes must be rejected."
fi
[[ ! -e "$temporary/infrastructure-staged" ]]
curl() { printf '%s\n' "$check_payload"; }
check_payload='{"check_runs":[{"id":1,"name":"production-release-checks","status":"completed","conclusion":"success","html_url":"test-release"},{"id":2,"name":"pip-audit","status":"completed","conclusion":"failure","html_url":"test-audit"}]}'
if check_commit suoops-backend test-commit; then
    fail "A failed dependency audit must block deployment even when release tests pass."
fi
check_payload='{"check_runs":[{"id":1,"name":"production-release-checks","status":"completed","conclusion":"success","html_url":"test-release"},{"id":2,"name":"pip-audit","status":"completed","conclusion":"success","html_url":"test-audit"}]}'
check_commit suoops-backend test-commit
check_payload='{"check_runs":[{"id":1,"name":"production-release-checks","status":"completed","conclusion":"success","html_url":"test-release"}]}'
if check_commit suoops-backend test-commit; then
    fail "A missing dependency audit must block deployment."
fi
check_commit suoops-frontend test-commit
printf 'Deployment staging, conflict and credential-file tests passed.\n'
