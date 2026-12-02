#!/usr/bin/env bash
set -Eeuo pipefail
umask 077

fail() { printf '%s\n' "$*" >&2; exit 1; }

stage_delta() {
    local repository="$1" before="$2" after="$3" source="$4" destination="$5" patch="$6" changed
    git --git-dir="$repository" merge-base --is-ancestor "$before" "$after" ||
        fail "Deployment refuses a non-descendant commit; reconcile the release baseline."
    changed="$(git --git-dir="$repository" diff --name-only "$before" "$after")"
    if grep -Eq '(^|/)(\.env|[^/]*\.env|\.npmrc)$' <<<"$changed"; then
        fail "Production credential files must never be deployed from Git."
    fi
    if grep -Eq '^deploy/vps/' <<<"$changed"; then
        fail "VPS infrastructure changes require an operator-reviewed deployment and baseline reconciliation."
    fi
    [[ ! -e "$destination" ]] || fail "The staging destination already exists."
    cp -a "$source" "$destination"
    git --git-dir="$repository" diff --binary "$before" "$after" >"$patch"
    if [[ -s "$patch" ]]; then
        git -C "$destination" apply --check "$patch" || fail "The Git delta conflicts with deployed source."
        git -C "$destination" apply "$patch" || fail "Applying the checked Git delta failed."
    fi
}

wait_healthy() {
    local service="$1" status attempt
    for attempt in {1..80}; do
        status="$(docker inspect --format '{{.State.Health.Status}}' "suoops-vps-$service-1")"
        [[ "$status" == healthy ]] && return 0
        [[ "$status" != unhealthy ]] || fail "$service is unhealthy."
        sleep 3
    done
    fail "$service health check timed out."
}

switch_link() {
    local name="$1" target="$2" temporary="/opt/suoops/$1.github-next"
    [[ ! -e "$temporary" && ! -L "$temporary" ]] || fail "A pending release link exists."
    ln -s "$target" "$temporary"
    mv -Tf "$temporary" "/opt/suoops/$name"
}

check_commit() {
    local repo="$1" sha="$2" required=production-release-checks
    if [[ "$repo" == suoops-backend ]]; then required=production-release-checks,pip-audit; fi
    curl --fail --silent --show-error --location --proto '=https' --max-time 30 \
        "https://api.github.com/repos/v-ayibatonye-ikemike/$repo/commits/$sha/check-runs?filter=latest&per_page=100" |
        python3 -c '
import json, sys
all_runs = json.load(sys.stdin)["check_runs"]
for name in sys.argv[1].split(","):
    runs = [r for r in all_runs if r["name"] == name]
    if not runs:
        raise SystemExit("Required " + name + " has not run.")
    run = max(runs, key=lambda r: r["id"])
    if run["status"] != "completed" or run["conclusion"] != "success":
        raise SystemExit("Required " + name + " is not successful: " + run["html_url"])
' "$required"
}

main() {
    [[ "$(id -u)" == 0 && "$#" == 0 ]] || fail "Run the installed operator as root with no arguments."
    local state=/opt/suoops/deployment
    exec 9>"$state/deploy.lock"
    flock -n 9 || fail "Another GitHub deployment is running."
    local backend_before frontend_before backend_after frontend_after name repository sha
    local -a deployed
    mapfile -t deployed <"$state/release.state"
    [[ "${#deployed[@]}" == 4 ]] || fail "Incomplete deployment state."
    backend_before="${deployed[0]}"
    frontend_before="${deployed[1]}"
    [[ "$backend_before" =~ ^[0-9a-f]{40}$ && "$frontend_before" =~ ^[0-9a-f]{40}$ ]] ||
        fail "Invalid deployment state."
    for name in backend frontend; do
        repository="$state/$name.git"
        if [[ ! -d "$repository" ]]; then
            git init --bare --quiet "$repository"
            git --git-dir="$repository" remote add origin "https://github.com/v-ayibatonye-ikemike/suoops-$name.git"
        fi
        git --git-dir="$repository" fetch --quiet --no-tags origin \
            refs/heads/main:refs/remotes/origin/main
    done
    backend_after="$(git --git-dir="$state/backend.git" rev-parse refs/remotes/origin/main)"
    frontend_after="$(git --git-dir="$state/frontend.git" rev-parse refs/remotes/origin/main)"
    if [[ "$backend_after" == "$backend_before" && "$frontend_after" == "$frontend_before" ]]; then
        printf 'Production already matches the recorded main commits; no deployment needed.\n'
        return
    fi
    for name in backend frontend; do
        if [[ "$name" == backend ]]; then sha="$backend_after"; else sha="$frontend_after"; fi
        check_commit "suoops-$name" "$sha"
    done
    local pair="$backend_after-$frontend_after"
    if [[ -f "$state/failed-pair" ]] && [[ "$(cat "$state/failed-pair")" == "$pair" ]]; then
        fail "This commit pair already failed. Inspect the previous run before explicitly retrying."
    fi
    local old_backend old_frontend old_vps tag release vps old_image
    old_backend="$(readlink -f /opt/suoops/suoops-backend)"
    old_frontend="$(readlink -f /opt/suoops/suoops-frontend)"
    [[ "$old_backend" == "${deployed[2]}" &&
       "$old_frontend" == "${deployed[3]}" ]] ||
        fail "A manual release changed the active source; reconcile the deployment state."
    old_vps="$old_backend/deploy/vps"
    tag="github-${backend_after:0:12}-${frontend_after:0:12}-$(date -u +%Y%m%d%H%M%S)"
    release="/opt/suoops/releases/$tag"
    vps="$release/suoops-backend/deploy/vps"
    old_image="$(docker inspect --format '{{.Config.Image}}' suoops-vps-api-1)"
    printf '%s\n' "$pair" >"$state/failed-pair"
    mkdir "$release"
    stage_delta "$state/backend.git" "$backend_before" "$backend_after" "$old_backend" \
        "$release/suoops-backend" "$state/backend.patch"
    stage_delta "$state/frontend.git" "$frontend_before" "$frontend_after" "$old_frontend" \
        "$release/suoops-frontend" "$state/frontend.patch"
    grep -Fx 'deploy/vps/*' "$release/suoops-backend/.dockerignore" >/dev/null ||
        fail "Backend build context does not exclude production configuration."
    for name in suoops-backend suoops-frontend suoops-frontend/support-suoops; do
        grep -Fx '.env*' "$release/$name/.dockerignore" >/dev/null ||
            fail "Build context does not exclude environment files: $name"
    done
    local deployment_owner
    deployment_owner="$(stat -c '%u:%g' "$vps/.env")"
    docker run --rm --user "$deployment_owner" --volume "$vps:/deployment" --entrypoint python \
        "$old_image" -m dotenv --file /deployment/.env --quote never set RELEASE_TAG "$tag"
    export RELEASE_TAG="$tag"
    cd -P "$vps"
    docker compose -p suoops-vps config --quiet
    for name in api frontend support; do
        docker compose -p suoops-vps --progress plain build "$name"
    done
    docker tag "$(docker inspect --format '{{.Image}}' suoops-vps-caddy-1)" "suoops-caddy:$tag"
    cmp --silent "$old_vps/backend.env" "$vps/backend.env" ||
        fail "Backend settings changed during staging; do not overwrite the operator's changes."
    bash "$old_vps/backup.sh"
    local switching=false
    rollback() {
        local code="$?"
        trap - EXIT INT TERM
        printf 'Deployment failed; retaining logs and the failed commit pair.\n' >&2
        if [[ "$switching" == true ]]; then
            printf 'Restoring previous application images; database data will not be restored automatically.\n' >&2
            unset RELEASE_TAG
            cd -P "$old_vps"
            docker compose -p suoops-vps up -d --no-deps api worker frontend support beat ||
                printf 'CRITICAL: application rollback failed; immediate operator intervention required.\n' >&2
            switch_link suoops-backend "$old_backend"
            switch_link suoops-frontend "$old_frontend"
        fi
        exit "$code"
    }
    trap rollback EXIT
    trap 'exit 130' INT
    trap 'exit 143' TERM
    switching=true
    docker compose -p suoops-vps stop beat
    docker compose -p suoops-vps run --rm --no-deps migrate
    docker compose -p suoops-vps up -d --no-deps api worker frontend support
    for name in api worker frontend support; do
        local component="$name"
        case "$name" in api|worker) component=backend ;; esac
        [[ "$(docker inspect --format '{{.Config.Image}}' "suoops-vps-$name-1")" == "suoops-$component:$tag" ]] ||
            fail "Unexpected application image for $name."
        wait_healthy "$name"
    done
    docker compose -p suoops-vps exec -T api python -c \
        'from app.utils.feature_gate import platform_fee_kobo; from deploy.operations.refund_manual_fee import refund_manual_fee; assert platform_fee_kobo(1140000, channel="manual")==50000; assert callable(refund_manual_fee)'
    for name in https://api.suoops.com/ready https://suoops.com https://support.suoops.com; do
        curl --fail --silent --show-error --retry 3 --retry-delay 2 --max-time 20 --output /dev/null "$name"
    done
    docker compose -p suoops-vps up -d --no-deps beat
    [[ "$(docker inspect --format '{{.State.Running}}' suoops-vps-beat-1)" == true ]] ||
        fail "The scheduler did not start."
    [[ "$(docker inspect --format '{{.Config.Image}}' suoops-vps-beat-1)" == "suoops-backend:$tag" ]] ||
        fail "Unexpected scheduler image."
    switch_link suoops-backend "$release/suoops-backend"
    switch_link suoops-frontend "$release/suoops-frontend"
    rm "$state/failed-pair"
    printf '%s\n' "$backend_after" "$frontend_after" "$release/suoops-backend" \
        "$release/suoops-frontend" >"$state/release.state.next"
    mv "$state/release.state.next" "$state/release.state"
    trap - EXIT INT TERM
    printf 'DEPLOYED %s. Production settings preserved; no wallet corrections were run.\n' "$tag"
}

if [[ "${BASH_SOURCE[0]}" == "$0" ]]; then main "$@"; fi
