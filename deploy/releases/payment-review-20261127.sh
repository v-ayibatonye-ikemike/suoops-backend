#!/usr/bin/env bash
set -Eeuo pipefail
umask 077

trap 'printf "Release failed at line %s. No database restore was attempted.\n" "$LINENO" >&2' ERR

TAG=payment-review-20261127
CONTROL=/root/suoops-payment-review-20261127
RELEASE=/opt/suoops/releases/payment-review-20261127
OLD=/opt/suoops/releases/migration-20261108
VPS="$RELEASE/suoops-backend/deploy/vps"

fail() {
    printf '%s\n' "$*" >&2
    exit 1
}

check_source() {
    [[ "$(id -u)" == 0 ]] || fail "Run this release as root in the recovery console."
    [[ -L /opt/suoops/suoops-backend && -L /opt/suoops/suoops-frontend ]] ||
        fail "Stable source paths must remain symlinks."
    [[ "$(readlink -f /opt/suoops/suoops-backend)" == "$OLD/suoops-backend" ]] ||
        fail "The active backend release changed. Stop and inspect it."
    [[ "$(readlink -f /opt/suoops/suoops-frontend)" == "$OLD/suoops-frontend" ]] ||
        fail "The active frontend release changed. Stop and inspect it."
    for name in suoops-backend suoops-frontend; do
        [[ ! -e "/opt/suoops/$name.payment-review-next" && ! -L "/opt/suoops/$name.payment-review-next" ]] ||
            fail "A temporary release symlink already exists for $name."
    done
    printf '%s  %s\n' \
        4e39817ae82326efa7073bf9fc4f2045618123af96007458accdd4c283cf1fba "$CONTROL/backend.patch" \
        8aa12215b213e00162fad86019666e5294419a8266b32030a59481708a782c1a "$CONTROL/frontend.patch" |
        sha256sum --check
    git -C "$RELEASE/suoops-backend" apply --reverse --check "$CONTROL/backend.patch"
    git -C "$RELEASE/suoops-frontend" apply --reverse --check "$CONTROL/frontend.patch"
    grep --fixed-strings --line-regexp "RELEASE_TAG=$TAG" "$VPS/.env" ||
        fail "The staged release tag does not match."
    export RELEASE_TAG="$TAG"
    exec 9>"$CONTROL/release.lock"
    flock -n 9 || fail "Another payment-review release stage is already running."
    cd "$VPS"
    docker compose config --quiet
}

check_images() {
    for image in backend frontend support caddy; do
        docker image inspect "suoops-$image:$TAG" >/dev/null
    done
}

wait_healthy() {
    local container="$1"
    local health attempt
    for attempt in {1..60}; do
        health="$(docker inspect --format '{{.State.Health.Status}}' "$container")"
        if [[ "$health" == healthy ]]; then
            printf '%s is healthy.\n' "$container"
            return
        fi
        printf 'Waiting for %s: %s (%s/60)\n' "$container" "$health" "$attempt"
        sleep 3
    done
    fail "Health check timed out for $container. Inspect that container before proceeding."
}

switch_link() {
    local name="$1"
    local temporary="/opt/suoops/$name.payment-review-next"
    [[ ! -e "$temporary" && ! -L "$temporary" ]] ||
        fail "Temporary release symlink already exists: $temporary"
    ln -s "$RELEASE/$name" "$temporary"
    mv -Tf "$temporary" "/opt/suoops/$name"
}

case "${1:-}" in
    build)
        check_source
        printf 'Building API, main frontend and support frontend sequentially.\n'
        docker compose --progress plain build api
        docker compose --progress plain build frontend
        docker compose --progress plain build support
        docker tag "$(docker inspect --format '{{.Image}}' suoops-vps-caddy-1)" "suoops-caddy:$TAG"
        check_images
        touch "$CONTROL/images-built"
        printf 'BUILD COMPLETE. Production containers and database were not changed.\n'
        ;;
    activate)
        check_source
        [[ -f "$CONTROL/images-built" ]] || fail "Run the build stage successfully first."
        check_images
        printf '%s  %s\n' \
            91059676aed63d8ac86b60cbc21dfd08401a67525113ae69d50bdfbb3aeb353b "$OLD/suoops-backend/deploy/vps/backup.sh" |
            sha256sum --check
        bash "$OLD/suoops-backend/deploy/vps/backup.sh"
        revision="$(docker compose run --rm --no-deps --no-TTY --entrypoint python migrate -m alembic current)"
        printf 'Current database revision: %s\n' "$revision"
        case "$revision" in
            "20261014_escrow_safety"|"20261014_escrow_safety (head)"|"20261127_payment_review"|"20261127_payment_review (head)") ;;
            *) fail "Unexpected database revision. No migration or restart was attempted." ;;
        esac
        docker compose run --rm --no-deps --no-TTY --entrypoint python migrate -m alembic upgrade 20261127_payment_review
        docker compose stop beat
        docker compose up -d --no-deps api worker frontend support
        for service in api worker frontend support; do
            component="$service"
            case "$service" in api|worker) component=backend ;; esac
            actual_image="$(docker inspect --format '{{.Config.Image}}' "suoops-vps-$service-1")"
            [[ "$actual_image" == "suoops-$component:$TAG" ]] ||
                fail "Unexpected image for $service: $actual_image"
            wait_healthy "suoops-vps-$service-1"
        done
        docker compose exec -T api python - <<'PY'
from sqlalchemy import inspect

from app.api.main import app
from app.db.session import SessionLocal
from app.models.models import Invoice
from app.services.invoice_components.status import InvoiceStatusMixin

required = {
    "payment_review_status", "payment_review_reason", "payment_review_note",
    "payment_reviewed_at", "payment_reviewed_by_admin_id",
}
with SessionLocal() as db:
    actual = {column["name"] for column in inspect(db.get_bind()).get_columns(Invoice.__tablename__)}
    if missing := required - actual:
        raise RuntimeError(f"Missing payment review columns: {sorted(missing)}")
if not callable(InvoiceStatusMixin.review_payment):
    raise RuntimeError("The deployed payment review service is missing")
paths = {route.path for route in app.routes}
required_paths = {"/admin/payment-reviews", "/admin/invoices/{invoice_id}/payment-review"}
if missing := required_paths - paths:
    raise RuntimeError(f"Missing payment review routes: {sorted(missing)}")
print("Live payment review schema, service and routes verified.")
PY
        curl --fail --silent --show-error --retry 3 --retry-delay 2 --max-time 15 --output /dev/null https://api.suoops.com/ready
        curl --fail --silent --show-error --retry 3 --retry-delay 2 --max-time 15 --output /dev/null https://suoops.com
        curl --fail --silent --show-error --retry 3 --retry-delay 2 --max-time 15 --output /dev/null https://support.suoops.com
        docker compose up -d --no-deps beat
        [[ "$(docker inspect --format '{{.Config.Image}}' suoops-vps-beat-1)" == "suoops-backend:$TAG" ]] ||
            fail "The scheduler is running an unexpected image."
        [[ "$(docker inspect --format '{{.State.Running}}' suoops-vps-beat-1)" == true ]] ||
            fail "The scheduler is not running."
        switch_link suoops-backend
        switch_link suoops-frontend
        printf 'DEPLOYMENT COMPLETE. Payment review schema and all services are verified.\n'
        ;;
    *)
        fail "Usage: bash payment-review-20261127.sh build|activate"
        ;;
esac
