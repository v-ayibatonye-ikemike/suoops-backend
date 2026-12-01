#!/usr/bin/env bash
set -Eeuo pipefail
umask 077
export SYSTEMD_PAGER=cat PAGER=cat

state=/opt/suoops/deployment
work="$state/rightsize-20261201"
vps=/opt/suoops/suoops-backend/deploy/vps
runner=actions.runner.v-ayibatonye-ikemike-suoops-deploy.suoops-production-01.service
mode="${1:?A cutover phase is required}"

fail() { printf 'CUTOVER ERROR: %s\n' "$*" >&2; exit 1; }

remote() {
    ssh -i "$work/key" -o UserKnownHostsFile="$work/hosts" -o BatchMode=yes \
        -o ConnectTimeout=10 -l suoops 10.106.0.2 "$@"
}
target_phase() {
    remote sudo -n bash "$work/rightsize-cutover.sh" "$1" </dev/null
}
dc() { (cd -P "$vps"; docker compose -p suoops-vps "$@"); }
phase() { printf '%s\n' "$1" >"$work/phase"; }
require_phase() { [[ "$(cat "$work/phase")" == "$1" ]] || fail "Expected phase $1."; }
running() { [[ "$(docker inspect --format '{{.State.Running}}' "suoops-vps-$1-1")" == true ]]; }
stopped() { [[ "$(docker inspect --format '{{.State.Running}}' "suoops-vps-$1-1")" == false ]]; }
maintenance_file() {
    cp -p "$vps/Caddyfile" "$work/Caddyfile.live"
    cat >"$work/Caddyfile.maintenance" <<'CADDY'
{
    email {$ACME_EMAIL}
    acme_dns cloudflare {env.CF_API_TOKEN}
}
{$FRONTEND_DOMAIN}, {$WWW_DOMAIN}, {$SUPPORT_DOMAIN}, {$API_DOMAIN} {
    header Retry-After 120
    header Cache-Control "no-store"
    header X-SuoOps-Origin vps
    respond "SuoOps is undergoing a brief maintenance update. Please try again in a few minutes. Your data is safe." 503
}
CADDY
}
caddy_mode() {
    local attempt
    cat "$work/Caddyfile.$1" >"$vps/Caddyfile"
    dc up -d --no-deps --no-build caddy </dev/null
    for attempt in {1..10}; do
        if dc exec -T caddy caddy reload --config /etc/caddy/Caddyfile --adapter caddyfile </dev/null; then
            return 0
        fi
        printf 'Caddy admin listener reload %s failed; retrying in one second.\n' "$attempt" >&2
        sleep 1
    done
    fail "Caddy did not reload the requested configuration."
}
ingress_probe() {
    local address="$1" status attempt
    for attempt in {1..10}; do
        if status="$(curl --silent --show-error --connect-timeout 2 --max-time 5 \
            --output "$work/ingress-maintenance.txt" --write-out '%{http_code}' \
            --resolve "api.suoops.com:443:$address" https://api.suoops.com/healthz)"; then
            [[ "$status" == 503 ]] || fail "Expected HTTPS maintenance, received HTTP $status."
            return 0
        fi
        printf 'TLS listener startup probe %s failed; retrying in one second.\n' "$attempt" >&2
        sleep 1
    done
    fail "HTTPS maintenance listener did not become ready."
}
healthy() {
    local service="$1" status attempt
    for attempt in {1..80}; do
        status="$(docker inspect --format '{{.State.Health.Status}}' "suoops-vps-$service-1")"
        [[ "$status" == healthy ]] && return 0
        [[ "$status" != unhealthy ]] || fail "$service is unhealthy."
        sleep 2
    done
    fail "$service health check timed out."
}
volume_path() { docker volume inspect --format '{{.Mountpoint}}' "$1"; }
empty_volume() {
    local path
    docker volume create "$1" >/dev/null
    path="$(volume_path "$1")"
    [[ -z "$(find "$path" -mindepth 1 -maxdepth 1 -print -quit)" ]] ||
        fail "Refusing to overwrite populated volume $1."
}
canonical_dump() {
    local prefix="$1"
    : >"$prefix.rows"
    : >"$prefix.sequences"
    awk -v prefix="$prefix" '
        /^COPY public\./ { table=$2; counts[table]=0; inside=1; next }
        inside && /^\\\.$/ { inside=0; next }
        inside { counts[table]++; print table "\t" $0 > (prefix ".rows"); next }
        /^SELECT pg_catalog.setval\(/ { print > (prefix ".sequences") }
        END { for (table in counts) print table "\t" counts[table] > (prefix ".counts.unsorted") }
    '
    LC_ALL=C sort "$prefix.counts.unsorted" >"$prefix.counts"
    LC_ALL=C sort "$prefix.rows" | sha256sum >"$prefix.rows.sha256"
    LC_ALL=C sort "$prefix.sequences" | sha256sum >"$prefix.sequences.sha256"
    rm -- "$prefix.rows" "$prefix.sequences" "$prefix.counts.unsorted"
}

if [[ "$mode" == self-test ]]; then
    test_dir="$(mktemp -d "${TMPDIR:-/tmp}/suoops-cutover-test.XXXXXXXX")"
    trap 'rm -f -- "$test_dir"/{expected,actual,changed}.{counts,rows.sha256,sequences.sha256} "$test_dir/probe.calls"; rmdir "$test_dir"' EXIT
    fixture() {
        printf '%s\n' 'COPY public.example (id, value) FROM stdin;' \
            $'2\tbeta' $'1\talpha' '\.' 'COPY public.empty (id) FROM stdin;' '\.' \
            "SELECT pg_catalog.setval('public.example_id_seq', 7, true);"
    }
    fixture | canonical_dump "$test_dir/expected"
    printf '%s\n' 'COPY public.empty (id) FROM stdin;' '\.' \
        'COPY public.example (id, value) FROM stdin;' $'1\talpha' $'2\tbeta' '\.' \
        "SELECT pg_catalog.setval('public.example_id_seq', 7, true);" | canonical_dump "$test_dir/actual"
    for report in counts rows.sha256 sequences.sha256; do
        cmp "$test_dir/expected.$report" "$test_dir/actual.$report"
    done
    grep -Fxq $'public.empty\t0' "$test_dir/actual.counts"
    fixture | sed 's/beta/changed/; s/, 7, true/, 8, true/' | canonical_dump "$test_dir/changed"
    cmp "$test_dir/expected.counts" "$test_dir/changed.counts"
    if cmp -s "$test_dir/expected.rows.sha256" "$test_dir/changed.rows.sha256"; then fail "Missed a row change."; fi
    if cmp -s "$test_dir/expected.sequences.sha256" "$test_dir/changed.sequences.sha256"; then fail "Missed a sequence change."; fi
    curl() {
        local argument
        for argument in "$@"; do
            [[ "$argument" != --retry* ]] || fail "An expected 503 must not honor Retry-After automatically."
        done
        printf 'x' >>"$test_dir/probe.calls"
        printf '503'
    }
    work="$test_dir"
    ingress_probe 127.0.0.1
    [[ "$(wc -c <"$test_dir/probe.calls" | tr -d ' ')" == 1 ]] || fail "Expected maintenance was retried."
    printf 'SELF_TEST_PASS: ordering, empty tables, changed rows/sequences and a single expected-503 probe.\n'
    exit 0
fi

[[ "$(id -u)" == 0 ]] || fail "Root privileges are required."
host="$(curl --fail --silent --show-error --max-time 10 http://169.254.169.254/metadata/v1/id)"
case "$mode" in
    prepare|freeze|rollback-source|commit) [[ "$host" == 617087453 ]] || fail "Wrong source Droplet." ;;
    setup-target|prepare-ingress|load-target|verify-target|activate-target|fence-target)
        [[ "$host" == 625326682 ]] || fail "Wrong candidate Droplet." ;;
    *) fail "Unknown cutover phase: $mode" ;;
esac
install -d -m 700 "$work"
exec 9>"$state/deploy.lock"
flock -n 9 || fail "Another deployment or cutover phase is running."
trap 'printf "CUTOVER FAILED in %s at line %s; inspect the private log. No automatic data rollback was attempted.\n" "$mode" "$LINENO" >&2' ERR

case "$mode" in
prepare)
    [[ ! -e "$work/phase" ]] || fail "Preparation state already exists; inspect before retrying."
    for service in api worker beat caddy; do running "$service"; done
    sha256sum -c "$work/source.sha256"
    mapfile -t release <"$state/release.state"
    [[ "${#release[@]}" == 4 ]] || fail "Incomplete release state."
    [[ "$(readlink -f /opt/suoops/suoops-backend)" == "${release[2]}" &&
       "$(readlink -f /opt/suoops/suoops-frontend)" == "${release[3]}" ]] || fail "Source release changed."
    docker inspect --format '{{.Config.Image}}' suoops-vps-api-1 | sed 's/^suoops-backend://' >"$work/release.tag"
    [[ "$(cat "$work/release.tag")" == github-509f11f37949-fd3b1f14c24f-20261130152546 ]] ||
        fail "The previously tested release changed."
    maintenance_file
    docker cp "$work/Caddyfile.maintenance" suoops-vps-caddy-1:/tmp/Caddyfile.maintenance
    dc exec -T caddy caddy validate --config /tmp/Caddyfile.maintenance --adapter caddyfile </dev/null
    systemctl is-active --quiet "$runner" || fail "Source deployment runner is not active."
    systemctl stop "$runner"
    remote sudo -n install -d -m 700 "$state" "$work"
    tar -C "$state" -cf - release.state github-deploy.sh backend.git frontend.git |
        remote sudo -n tar -C "$state" -xf -
    tar -C "$work" -cf - rightsize-cutover.sh release.tag |
        remote sudo -n tar -C "$work" -xf -
    tar --exclude=suoops-runner/_diag --exclude=suoops-runner/_work -C /opt -cf - suoops-runner |
        remote sudo -n tar --no-same-owner -C /opt -xf -
    tar -C /etc/systemd/system -cf - "$runner" suoops-backup.service suoops-backup.timer \
        suoops-api-heartbeat.service suoops-api-heartbeat.timer |
        remote sudo -n tar -C /etc/systemd/system -xf -
    tar -C /usr/local/sbin -cf - suoops-github-deploy |
        remote sudo -n tar -C /usr/local/sbin -xf -
    tar -C /etc/sudoers.d -cf - suoops-deploy |
        remote sudo -n tar -C /etc/sudoers.d -xf -
    target_phase setup-target
    for volume in caddy-data caddy-config; do
        target_mount="$(remote sudo -n docker volume inspect --format '{{.Mountpoint}}' "suoops-vps_$volume" </dev/null)"
        tar -C "$(volume_path "suoops-vps_$volume")" -cf - . |
            remote sudo -n tar -C "$target_mount" -xf -
    done
    target_phase prepare-ingress
    ingress_probe 10.106.0.2
    systemctl start "$runner"
    phase prepared
    printf 'PREPARATION_PASS: source production unchanged; candidate management and certificates staged.\n'
    ;;
setup-target)
    [[ -z "$(docker ps -aq --filter label=com.docker.compose.project=suoops-vps)" ]] ||
        fail "Candidate production containers already exist."
    [[ ! -e "$work/phase" ]] || fail "Candidate preparation state already exists."
    mapfile -t release <"$state/release.state"
    [[ "${#release[@]}" == 4 && "${release[2]}" == /opt/suoops/releases/*/suoops-backend &&
       "${release[3]}" == /opt/suoops/releases/*/suoops-frontend &&
       "$(dirname "${release[2]}")" == "$(dirname "${release[3]}")" ]] || fail "Unsafe release paths."
    for app in backend frontend; do
        if [[ "$app" == backend ]]; then destination="${release[2]}"; else destination="${release[3]}"; fi
        [[ ! -L "/opt/suoops/suoops-$app" && -d "/opt/suoops/suoops-$app" &&
           ! -e "$destination" ]] || fail "Candidate source layout is not pristine."
        mkdir -p "$(dirname "$destination")"
        mv "/opt/suoops/suoops-$app" "$destination"
        ln -s "$destination" "/opt/suoops/suoops-$app"
    done
    if ! id suoops-deploy >/dev/null 2>&1; then
        useradd --system --home-dir /opt/suoops-runner --shell /usr/sbin/nologin suoops-deploy
    fi
    [[ "$(getent passwd suoops-deploy | cut -d: -f6)" == /opt/suoops-runner ]] || fail "Unexpected runner home."
    chown -R suoops-deploy:suoops-deploy /opt/suoops-runner
    chmod 700 /opt/suoops-runner
    visudo -cf /etc/sudoers.d/suoops-deploy
    bash -n /usr/local/sbin/suoops-github-deploy
    systemctl daemon-reload
    systemctl disable "$runner" suoops-backup.timer suoops-api-heartbeat.timer
    for image in backend frontend support caddy; do
        docker image inspect "suoops-$image:$(cat "$work/release.tag")" >/dev/null
    done
    dc config --quiet
    if [[ ! -e /swapfile ]]; then
        fallocate -l 2G /swapfile
        chmod 600 /swapfile
        mkswap /swapfile
        swapon /swapfile
        printf '/swapfile none swap sw 0 0\n' >>/etc/fstab
    fi
    [[ "$(swapon --noheadings --show=NAME)" == /swapfile ]] || fail "Candidate swap is not active."
    printf 'vm.swappiness=10\n' >/etc/sysctl.d/91-suoops-memory.conf
    sysctl -p /etc/sysctl.d/91-suoops-memory.conf
    for family in v4 v6; do
        curl --fail --silent --show-error --max-time 30 "https://www.cloudflare.com/ips-$family" >"$work/cloudflare-$family"
        [[ -s "$work/cloudflare-$family" ]] || fail "Missing Cloudflare perimeter ranges."
        while IFS= read -r range || [[ -n "$range" ]]; do
            [[ "$range" =~ ^[0-9a-fA-F.:]+/[0-9]+$ ]] || fail "Invalid Cloudflare range."
            ufw allow from "$range" to any port 80 proto tcp >>"$work/ufw.log"
            ufw allow from "$range" to any port 443 proto tcp >>"$work/ufw.log"
            ufw allow from "$range" to any port 443 proto udp >>"$work/ufw.log"
        done <"$work/cloudflare-$family"
    done
    ufw allow from 10.106.0.4 to any port 443 proto tcp >>"$work/ufw.log"
    for owner in 102.88.168.62/32 102.89.84.24/32; do
        ufw allow from "$owner" to any port 22 proto tcp >>"$work/ufw.log"
    done
    for volume in caddy-data caddy-config; do empty_volume "suoops-vps_$volume"; done
    maintenance_file
    cat "$work/Caddyfile.maintenance" >"$vps/Caddyfile"
    phase prepared
    printf 'CANDIDATE_PREPARATION_PASS\n'
    ;;
prepare-ingress)
    require_phase prepared
    cmp "$work/Caddyfile.maintenance" "$vps/Caddyfile"
    dc up -d --no-build caddy </dev/null
    ingress_probe 127.0.0.1
    phase ingress-ready
    printf 'CANDIDATE_HTTPS_MAINTENANCE_PASS\n'
    ;;
freeze)
    require_phase prepared
    [[ "${2:-}" == perimeter-and-dns-baseline-verified ]] || fail "Verify provider perimeter and unchanged DNS first."
    sha256sum -c "$work/source.sha256"
    systemctl stop "$runner" suoops-backup.timer suoops-api-heartbeat.timer
    exec 8>"$vps/.backup.lock"
    flock -w 120 8 || fail "An existing backup did not finish."
    dc stop beat </dev/null
    dc stop -t 360 worker </dev/null
    [[ "$(docker inspect --format '{{.State.ExitCode}} {{.State.OOMKilled}}' suoops-vps-worker-1)" == '0 false' ]] ||
        fail "The old worker did not drain cleanly."
    caddy_mode maintenance
    dc stop -t 90 api </dev/null
    stopped api; stopped worker; stopped beat
    phase frozen
    bundle="$(mktemp -d "$work/final.XXXXXXXX")"
    printf '%s\n' "$bundle" >"$work/final.path"
    dc exec -T db sh -ec 'pg_dump -U "$POSTGRES_USER" -d "$POSTGRES_DB" --format=custom --no-owner --no-acl' \
        </dev/null >"$bundle/postgres.dump"
    dc exec -T redis redis-cli --rdb /data/backup.rdb </dev/null
    dc cp redis:/data/backup.rdb "$bundle/redis.rdb" </dev/null
    dc exec -T redis rm -f /data/backup.rdb </dev/null
    docker run --rm --network none --read-only --entrypoint tar \
        --mount type=volume,source=suoops-vps_app-storage,target=/app/storage,readonly \
        "suoops-backend:$(cat "$work/release.tag")" -C /app/storage -czf - . \
        </dev/null >"$bundle/storage.tar.gz"
    cp "$vps"/{.env,backend.env,caddy.env,monitor.env,docker-compose.override.yml} "$bundle/"
    (cd "$bundle"; sha256sum postgres.dump redis.rdb storage.tar.gz .env backend.env caddy.env monitor.env \
        docker-compose.override.yml >SHA256SUMS)
    set -a
    source "$vps/restic.env"
    set +a
    tag="suoops-rightsize-final-$(date -u +%Y%m%dT%H%M%SZ)"
    printf '%s\n' "$tag" >"$work/final.tag"
    restic backup "$bundle" --tag "$tag"
    restic check
    remote sudo -n install -d -m 700 "$work/final"
    tar -C "$bundle" -cf - . | remote sudo -n tar -C "$work/final" -xf -
    target_phase load-target
    target_phase verify-target
    phase ready-for-dns
    printf 'READY_FOR_DNS: both origins show persistent maintenance; no target worker or scheduler is running.\n'
    ;;
load-target)
    require_phase ingress-ready
    bundle="$work/final"
    [[ "$(docker ps -a --filter label=com.docker.compose.project=suoops-vps \
        --format '{{.Label "com.docker.compose.service"}}')" == caddy ]] ||
        fail "Only the preverified maintenance proxy may exist before restore."
    cmp "$work/Caddyfile.maintenance" "$vps/Caddyfile"
    (cd "$bundle"; sha256sum -c SHA256SUMS)
    cp -p "$bundle"/{.env,backend.env,caddy.env,monitor.env,docker-compose.override.yml} "$vps/"
    dc config --quiet
    for volume in postgres-data redis-data app-storage; do empty_volume "suoops-vps_$volume"; done
    tar -tzf "$bundle/storage.tar.gz" >"$bundle/storage-members"
    awk '/^\// || /(^|\/)\.\.(\/|$)/ { bad=1 } END { exit bad }' "$bundle/storage-members"
    tar -tvzf "$bundle/storage.tar.gz" |
        awk 'substr($0,1,1)!="d" && substr($0,1,1)!="-" { bad=1 } END { exit bad }'
    tar --numeric-owner --same-permissions -xzf "$bundle/storage.tar.gz" -C "$(volume_path suoops-vps_app-storage)"
    tar --compare -zf "$bundle/storage.tar.gz" -C "$(volume_path suoops-vps_app-storage)"
    docker run --rm --network none --entrypoint redis-check-rdb \
        --mount "type=bind,source=$bundle,target=/backup,readonly" redis:8.2.10-bookworm /backup/redis.rdb </dev/null
    docker run --rm --network none --entrypoint sh \
        --mount type=volume,source=suoops-vps_redis-data,target=/data \
        --mount "type=bind,source=$bundle,target=/backup,readonly" redis:8.2.10-bookworm \
        -ec 'cp /backup/redis.rdb /data/dump.rdb; chown -R redis:redis /data' </dev/null
    docker run -d --name suoops-rightsize-final-redis --network none --user redis --entrypoint redis-server \
        --mount type=volume,source=suoops-vps_redis-data,target=/data redis:8.2.10-bookworm \
        --port 0 --unixsocket /tmp/redis.sock --appendonly no --dir /data --enable-debug-command yes </dev/null
    for attempt in {1..30}; do
        if docker exec suoops-rightsize-final-redis redis-cli -s /tmp/redis.sock ping >"$bundle/redis-ping" 2>/dev/null; then break; fi
        sleep 1
    done
    grep -Fxq PONG "$bundle/redis-ping" || fail "Isolated Redis did not start."
    docker exec suoops-rightsize-final-redis redis-cli -s /tmp/redis.sock DEBUG DIGEST >"$bundle/redis-before"
    [[ "$(docker exec suoops-rightsize-final-redis redis-cli -s /tmp/redis.sock CONFIG SET appendonly yes)" == OK ]]
    for attempt in {1..60}; do
        docker exec suoops-rightsize-final-redis redis-cli -s /tmp/redis.sock INFO persistence >"$bundle/redis-persistence"
        if grep -q '^aof_rewrite_in_progress:0' "$bundle/redis-persistence" &&
           grep -q '^aof_rewrites:1' "$bundle/redis-persistence"; then break; fi
        sleep 1
    done
    grep -q '^aof_enabled:1' "$bundle/redis-persistence"
    grep -q '^aof_last_bgrewrite_status:ok' "$bundle/redis-persistence"
    grep -q '^aof_rewrite_in_progress:0' "$bundle/redis-persistence"
    docker stop suoops-rightsize-final-redis </dev/null
    docker rm suoops-rightsize-final-redis </dev/null
    docker run -d --name suoops-rightsize-final-redis --network none --user redis --entrypoint redis-server \
        --mount type=volume,source=suoops-vps_redis-data,target=/data redis:8.2.10-bookworm \
        --port 0 --unixsocket /tmp/redis.sock --appendonly yes --dir /data --enable-debug-command yes </dev/null
    for attempt in {1..30}; do
        if docker exec suoops-rightsize-final-redis redis-cli -s /tmp/redis.sock ping >"$bundle/redis-ping" 2>/dev/null; then break; fi
        sleep 1
    done
    grep -Fxq PONG "$bundle/redis-ping"
    docker exec suoops-rightsize-final-redis redis-cli -s /tmp/redis.sock DEBUG DIGEST >"$bundle/redis-after"
    cmp "$bundle/redis-before" "$bundle/redis-after"
    docker stop suoops-rightsize-final-redis </dev/null
    docker rm suoops-rightsize-final-redis </dev/null
    dc up -d --no-build db redis </dev/null
    healthy db; healthy redis
    dc exec -T db sh -ec 'pg_restore -U "$POSTGRES_USER" -d "$POSTGRES_DB" --exit-on-error --no-owner --no-acl' \
        <"$bundle/postgres.dump" >"$bundle/pg-restore.log" 2>&1
    [[ ! -s "$bundle/pg-restore.log" ]] || fail "PostgreSQL restore emitted diagnostics."
    docker run --rm --network none --entrypoint pg_restore \
        --mount "type=bind,source=$bundle,target=/backup,readonly" postgres:18-bookworm \
        --data-only --file=- /backup/postgres.dump </dev/null | canonical_dump "$bundle/expected"
    dc exec -T db sh -ec 'pg_dump -U "$POSTGRES_USER" -d "$POSTGRES_DB" --data-only --no-owner --no-acl' \
        </dev/null | canonical_dump "$bundle/actual"
    for report in counts rows.sha256 sequences.sha256; do cmp "$bundle/expected.$report" "$bundle/actual.$report"; done
    [[ "$(wc -l <"$bundle/actual.counts")" == 53 ]] || fail "The expected public table set changed."
    dc up -d --no-build api frontend support caddy </dev/null
    healthy api; healthy frontend; healthy support
    phase loaded
    printf 'FINAL_DATA_RESTORE_PASS: all 53 tables, row contents, sequences, Redis AOF and storage verified.\n'
    ;;
verify-target)
    require_phase loaded
    trap 'code=$?; trap - EXIT; caddy_mode maintenance; exit "$code"' EXIT
    caddy_mode live
    for domain in suoops.com www.suoops.com support.suoops.com; do
        curl --fail --silent --show-error --max-time 30 --resolve "$domain:443:127.0.0.1" \
            "https://$domain/" >"$work/$domain.html"
        grep -q '/_next/static/' "$work/$domain.html"
        asset="$(grep -oE '/_next/static/[^" ]+\.css' "$work/$domain.html" | sed -n '1p')"
        [[ -n "$asset" ]] || fail "Missing frontend stylesheet."
        curl --fail --silent --show-error --max-time 30 --resolve "$domain:443:127.0.0.1" \
            "https://$domain$asset" >"$work/$domain.css"
        [[ -s "$work/$domain.css" ]]
    done
    curl --fail --silent --show-error --max-time 30 --resolve api.suoops.com:443:127.0.0.1 \
        https://api.suoops.com/healthz >"$work/api-health.json"
    phase verified
    printf 'PRIVATE_ORIGIN_PASS: HTTPS, API liveness, all frontends and real stylesheets verified.\n'
    ;;
fence-target)
    [[ ! -f "$work/forward-only" ]] || fail "Candidate may contain new writes; reverse-sync is required."
    caddy_mode maintenance
    dc stop -t 90 api worker beat </dev/null
    printf 'CANDIDATE_FENCED\n'
    ;;
rollback-source)
    [[ "${2:-}" == dns-restored-and-candidate-fenced ]] ||
        fail "Restore all DNS and fence candidate before source rollback."
    [[ ! -f "$work/forward-only" ]] || fail "New production may contain writes; reverse-sync is required."
    target_phase fence-target
    dc up -d --no-build api worker frontend support </dev/null
    healthy api; healthy worker
    dc up -d --no-build beat </dev/null
    caddy_mode live
    systemctl enable --now "$runner" suoops-backup.timer suoops-api-heartbeat.timer
    phase rolled-back
    printf 'SOURCE_ROLLBACK_PASS\n'
    ;;
commit)
    require_phase ready-for-dns
    [[ "${2:-}" == all-three-dns-records-verified ]] || fail "Verify every DNS record points to the candidate first."
    stopped api; stopped worker; stopped beat
    systemctl disable "$runner" suoops-backup.timer suoops-api-heartbeat.timer
    touch "$work/forward-only"
    phase forward-only
    target_phase activate-target
    phase cutover-complete
    printf 'PRODUCTION_CUTOVER_PASS: original server retained and fenced; reverse-sync required for data rollback.\n'
    ;;
activate-target)
    require_phase verified
    touch "$work/forward-only"
    phase forward-only
    dc up -d --no-build worker </dev/null
    healthy worker
    dc up -d --no-build beat </dev/null
    curl_ready='fetch("http://api:8000/ready").then(async r=>{const d=await r.json();if(!r.ok||d.status!=="ready"||["db","redis","s3","celery"].some(k=>d[k]!==true))process.exit(1);console.log(JSON.stringify(d))}).catch(e=>{console.error(e.message);process.exit(1)})'
    dc exec -T frontend node -e "$curl_ready" </dev/null
    caddy_mode live
    systemctl enable --now "$runner" suoops-backup.timer suoops-api-heartbeat.timer
    systemctl is-active --quiet "$runner"
    phase production
    printf 'CANDIDATE_PRODUCTION_PASS\n'
    ;;
esac
