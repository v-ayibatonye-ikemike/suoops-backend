#!/usr/bin/env bash
set -Eeuo pipefail
umask 077

[[ "$(id -u)" == 0 && "$#" == 2 && "$1" =~ ^[0-9a-f]{40}$ && "$2" =~ ^[0-9a-f]{64}$ ]] ||
    { printf 'Usage: run as root with operator commit SHA and script SHA256.\n' >&2; exit 1; }
commit="$1"
operator_hash="$2"
home=/opt/suoops-runner
state=/opt/suoops/deployment
resume=false
if [[ -e "$home" || -e "$state" ]]; then
    [[ -d "$home" && -d "$state" && -f "$state/release.state" &&
       -f "$state/runner.tar.gz" && ! -f "$home/.runner" ]] ||
        { printf 'Existing runner state cannot be resumed safely; inspect it.\n' >&2; exit 1; }
    [[ "$(getent passwd suoops-deploy | cut -d: -f6)" == "$home" ]] ||
        { printf 'Runner account home does not match the isolated directory.\n' >&2; exit 1; }
    resume=true
else
    install -d -m 700 "$state"
fi
curl --fail --silent --show-error --location --proto '=https' --proto-redir '=https' \
    "https://raw.githubusercontent.com/v-ayibatonye-ikemike/suoops-backend/$commit/deploy/automation/github-deploy.sh" \
    --output "$state/github-deploy.sh"
printf '%s  %s\n' "$operator_hash" "$state/github-deploy.sh" | sha256sum --check
bash -n "$state/github-deploy.sh"
install -o root -g root -m 755 "$state/github-deploy.sh" /usr/local/sbin/suoops-github-deploy
if [[ "$resume" == false ]]; then
    printf '%s\n' 3c959d1ce82a894a832e013a8c40d1d76a404460 \
        6a0fc4a9787d5b912b82149cf059d8ec593b014c \
        "$(readlink -f /opt/suoops/suoops-backend)" "$(readlink -f /opt/suoops/suoops-frontend)" \
        >"$state/release.state"
    useradd --system --create-home --home-dir "$home" --shell /usr/sbin/nologin suoops-deploy
    chmod 700 "$home"
    curl --fail --silent --show-error --location --proto '=https' --proto-redir '=https' \
        https://github.com/actions/runner/releases/download/v2.338.2/actions-runner-linux-x64-2.338.2.tar.gz \
        --output "$state/runner.tar.gz"
fi
printf '%s  %s\n' baebf204307bac6193480852732f0aba2ae97b6c5597c244f4d5558390147c40 \
    "$state/runner.tar.gz" | sha256sum --check
if [[ "$resume" == false ]]; then
    tar -xzf "$state/runner.tar.gz" -C "$home"
    chown -R suoops-deploy:suoops-deploy "$home"
fi
chmod 700 "$home"
sudo -u suoops-deploy "$home/bin/Runner.Listener" --version
printf '%s\n' 'suoops-deploy ALL=(root) NOPASSWD: /usr/local/sbin/suoops-github-deploy ""' \
    >"$state/sudoers"
visudo -cf "$state/sudoers"
install -o root -g root -m 440 "$state/sudoers" /etc/sudoers.d/suoops-deploy
printf 'Paste the private repository runner registration token (input hidden): '
IFS= read -r -s token
printf '\n'
[[ -n "$token" ]] || { printf 'Registration token is empty.\n' >&2; exit 1; }
cd -P "$home"
sudo -u suoops-deploy ./config.sh --unattended \
    --url https://github.com/v-ayibatonye-ikemike/suoops-deploy \
    --token "$token" --name suoops-production-01 --labels suoops-production --work _work
unset token
./svc.sh install suoops-deploy
./svc.sh start
rm "$state/runner.tar.gz"
printf 'Private deployment runner installed. No SSH or firewall changes were made.\n'
