#!/usr/bin/env bash
set -Eeuo pipefail
umask 077
trap 'printf "Fee-cap release failed at line %s; no refund or database restore was attempted.\n" "$LINENO" >&2' ERR

TAG=manual-fee-caps-20261127
CONTROL=/root/suoops-manual-fee-caps-20261127
OLD=/opt/suoops/releases/payment-review-20261127
RELEASE=/opt/suoops/releases/manual-fee-caps-20261127
VPS="$RELEASE/suoops-backend/deploy/vps"

fail() { printf '%s\n' "$*" >&2; exit 1; }

check_source() {
    [[ "$(id -u)" == 0 ]] || fail "Run this release as root in the recovery console."
    [[ "$(readlink -f /opt/suoops/suoops-backend)" == "$OLD/suoops-backend" ]] ||
        fail "The active backend changed. Stop and inspect it."
    [[ "$(readlink -f /opt/suoops/suoops-frontend)" == "$OLD/suoops-frontend" ]] ||
        fail "The active frontend changed. Stop and inspect it."
    mkdir -p "$CONTROL"
    exec 9>"$CONTROL/release.lock"
    flock -n 9 || fail "Another fee-cap release is running."
    export RELEASE_TAG="$TAG"
}

check_images() {
    for image in backend frontend support caddy; do
        docker image inspect "suoops-$image:$TAG" >/dev/null
    done
}

check_staged() {
    [[ -f "$CONTROL/source-staged" ]] || fail "Source staging did not complete."
    git -C "$RELEASE/suoops-backend" apply --reverse --check "$CONTROL/backend.patch"
    git -C "$RELEASE/suoops-frontend" apply --reverse --check "$CONTROL/frontend.patch"
    cmp --silent "$OLD/suoops-backend/deploy/vps/backend.env" "$VPS/backend.env" ||
        fail "Backend environment changed after staging; reconcile it before activation."
    grep --fixed-strings --line-regexp "RELEASE_TAG=$TAG" "$VPS/.env"
    cd "$VPS"
    docker compose config --quiet
}

wait_healthy() {
    local container="$1" health attempt
    for attempt in {1..60}; do
        health="$(docker inspect --format '{{.State.Health.Status}}' "$container")"
        if [[ "$health" == healthy ]]; then
            printf '%s is healthy.\n' "$container"
            return
        fi
        sleep 3
    done
    fail "Health check timed out for $container."
}

switch_link() {
    local name="$1" temporary="/opt/suoops/$1.manual-fee-caps-next"
    [[ ! -e "$temporary" && ! -L "$temporary" ]] || fail "Temporary source link already exists."
    ln -s "$RELEASE/$name" "$temporary"
    mv -Tf "$temporary" "/opt/suoops/$name"
}

case "${1:-}" in
    build)
        check_source
        curl --fail --silent --show-error --location --proto '=https' --proto-redir '=https' --max-time 60 \
            https://github.com/v-ayibatonye-ikemike/suoops-backend/commit/fd49ae0400e4a7e210ea970e2380626d0784aab8.patch \
            --output "$CONTROL/backend.patch"
        curl --fail --silent --show-error --location --proto '=https' --proto-redir '=https' --max-time 60 \
            https://github.com/v-ayibatonye-ikemike/suoops-frontend/commit/6a0fc4a9787d5b912b82149cf059d8ec593b014c.patch \
            --output "$CONTROL/frontend.patch"
        printf '%s  %s\n' \
            741c256bba91745e5cea0769fcdef19b1fb5005385d1e5cdd8a87ae4fc8eac30 "$CONTROL/backend.patch" \
            c8fd4e1f4b5665b5f6169ca5c097fa6f57ebeda7e8cfe9fc5a861f41bba8eedf "$CONTROL/frontend.patch" |
            sha256sum --check
        if [[ ! -f "$CONTROL/source-staged" ]]; then
            [[ ! -e "$RELEASE" ]] || fail "An incomplete release directory exists; inspect it before continuing."
            mkdir "$RELEASE"
            cp -a "$OLD/suoops-backend" "$RELEASE/suoops-backend"
            cp -a "$OLD/suoops-frontend" "$RELEASE/suoops-frontend"
            git -C "$RELEASE/suoops-backend" apply --check "$CONTROL/backend.patch"
            git -C "$RELEASE/suoops-frontend" apply --check "$CONTROL/frontend.patch"
            git -C "$RELEASE/suoops-backend" apply "$CONTROL/backend.patch"
            git -C "$RELEASE/suoops-frontend" apply "$CONTROL/frontend.patch"
            docker run --rm --user 1000:1001 --volume "$VPS:/deployment" --entrypoint python \
                suoops-backend:payment-review-20261127 -m dotenv --file /deployment/.env --quote never set RELEASE_TAG "$TAG"
            touch "$CONTROL/source-staged"
        fi
        check_staged
        docker compose --progress plain build api
        docker compose --progress plain build frontend
        docker compose --progress plain build support
        docker tag "$(docker inspect --format '{{.Image}}' suoops-vps-caddy-1)" "suoops-caddy:$TAG"
        check_images
        touch "$CONTROL/images-built"
        printf 'BUILD COMPLETE. Production containers and wallet balances were not changed.\n'
        ;;
    activate)
        check_source
        check_staged
        [[ -f "$CONTROL/images-built" ]] || fail "Complete the image builds first."
        check_images
        bash "$OLD/suoops-backend/deploy/vps/backup.sh"
        docker compose stop beat
        docker compose up -d --no-deps api worker frontend support
        for service in api worker frontend support; do
            component="$service"
            case "$service" in api|worker) component=backend ;; esac
            [[ "$(docker inspect --format '{{.Config.Image}}' "suoops-vps-$service-1")" == "suoops-$component:$TAG" ]] ||
                fail "Unexpected image for $service."
            wait_healthy "suoops-vps-$service-1"
        done
        docker compose exec -T api python - <<'PY'
from decimal import Decimal

from app.utils.feature_gate import platform_fee_kobo
from deploy.operations.refund_manual_fee import refund_manual_fee

cases = [
    ("58500", 29250), ("499999.99", 40000),
    ("500000", 50000), ("500000.01", 50000), ("1140000", 50000),
    ("4999999.99", 50000), ("5000000", 100000), ("5000000.01", 100000),
    ("9999999.99", 100000), ("10000000", 200000), ("10000000.01", 200000),
    ("1000000000", 200000),
]
for amount, expected in cases:
    actual = platform_fee_kobo(Decimal(amount), channel="manual")
    if actual != expected:
        raise RuntimeError(f"Fee cap mismatch for {amount}: {actual} != {expected}")
if platform_fee_kobo(1140000, channel="storefront") != 600000:
    raise RuntimeError("Storefront pricing changed unexpectedly.")
if not callable(refund_manual_fee):
    raise RuntimeError("The audited refund operation is missing.")
print("Live inclusive fee caps and refund operation verified.")
PY
        for url in https://api.suoops.com/ready https://suoops.com https://support.suoops.com; do
            curl --fail --silent --show-error --retry 3 --retry-delay 2 --max-time 15 --output /dev/null "$url"
        done
        docker compose up -d --no-deps beat
        [[ "$(docker inspect --format '{{.Config.Image}}' suoops-vps-beat-1)" == "suoops-backend:$TAG" ]] ||
            fail "Unexpected scheduler image."
        [[ "$(docker inspect --format '{{.State.Running}}' suoops-vps-beat-1)" == true ]] ||
            fail "The scheduler is not running."
        switch_link suoops-backend
        switch_link suoops-frontend
        printf 'DEPLOYMENT COMPLETE. Fee caps are live; no wallet refund has been applied by this release.\n'
        ;;
    repair-refund)
        TAG=manual-fee-refund-20261127
        CONTROL=/root/suoops-manual-fee-refund-20261127
        OLD=/opt/suoops/releases/manual-fee-caps-20261127
        RELEASE=/opt/suoops/releases/manual-fee-refund-20261127
        VPS="$RELEASE/suoops-backend/deploy/vps"
        check_source
        curl --fail --silent --show-error --location --proto '=https' --proto-redir '=https' --max-time 60 \
            https://github.com/v-ayibatonye-ikemike/suoops-backend/commit/c45f2bf010d3d4f59943c4db8631011fc9b76d09.patch \
            --output "$CONTROL/backend.patch"
        printf '%s  %s\n' \
            9335a4a4ef331ca25862c842ee580d64511399dec1a7592daa354519a0675f16 "$CONTROL/backend.patch" |
            sha256sum --check
        if [[ ! -f "$CONTROL/source-staged" ]]; then
            [[ ! -e "$RELEASE" ]] || fail "An incomplete refund-repair release exists; inspect it first."
            mkdir "$RELEASE"
            cp -a "$OLD/suoops-backend" "$RELEASE/suoops-backend"
            cp -a "$OLD/suoops-frontend" "$RELEASE/suoops-frontend"
            git -C "$RELEASE/suoops-backend" apply --check "$CONTROL/backend.patch"
            git -C "$RELEASE/suoops-backend" apply "$CONTROL/backend.patch"
            docker run --rm --user 1000:1001 --volume "$VPS:/deployment" --entrypoint python \
                suoops-backend:manual-fee-caps-20261127 -m dotenv --file /deployment/.env --quote never set RELEASE_TAG "$TAG"
            touch "$CONTROL/source-staged"
        fi
        git -C "$RELEASE/suoops-backend" apply --reverse --check "$CONTROL/backend.patch"
        cmp --silent "$OLD/suoops-backend/deploy/vps/backend.env" "$VPS/backend.env" ||
            fail "Backend environment changed during refund-repair staging."
        cd "$VPS"
        docker compose config --quiet
        docker compose --progress plain build api
        for component in frontend support caddy; do
            docker tag "$(docker inspect --format '{{.Image}}' "suoops-vps-$component-1")" "suoops-$component:$TAG"
        done
        check_images
        bash "$OLD/suoops-backend/deploy/vps/backup.sh"
        docker compose stop beat
        docker compose up -d --no-deps api worker
        for service in api worker; do
            [[ "$(docker inspect --format '{{.Config.Image}}' "suoops-vps-$service-1")" == "suoops-backend:$TAG" ]] ||
                fail "Unexpected refund-repair image for $service."
            wait_healthy "suoops-vps-$service-1"
        done
        docker compose exec -T api python - <<'PY'
from app.utils.feature_gate import platform_fee_kobo
from deploy.operations.refund_manual_fee import Invoice

for foreign_key in Invoice.__table__.foreign_keys:
    foreign_key.column
if platform_fee_kobo(1140000, channel="manual") != 50000:
    raise RuntimeError("The deployed manual cap changed during refund repair.")
print("Standalone refund foreign keys and current fee cap verified.")
PY
        curl --fail --silent --show-error --retry 3 --retry-delay 2 --max-time 15 --output /dev/null https://api.suoops.com/ready
        docker compose up -d --no-deps beat
        [[ "$(docker inspect --format '{{.Config.Image}}' suoops-vps-beat-1)" == "suoops-backend:$TAG" ]] ||
            fail "Unexpected refund-repair scheduler image."
        [[ "$(docker inspect --format '{{.State.Running}}' suoops-vps-beat-1)" == true ]] ||
            fail "The scheduler is not running."
        switch_link suoops-backend
        switch_link suoops-frontend
        printf 'REFUND OPERATOR FIX DEPLOYED. Wallet balances have not been changed by this release.\n'
        ;;
    *) fail "Usage: bash manual-fee-caps-20261127.sh build|activate|repair-refund" ;;
esac
