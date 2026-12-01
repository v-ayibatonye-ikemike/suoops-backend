# SSH-free GitHub deployment

Application checks run on GitHub-hosted runners. The private `suoops-deploy`
repository deploys the current application `main` commits only when an operator
selects **Actions > Production deployment > Run workflow**. Scheduled polling
is disabled to prevent repeated failure emails for an unchanged blocked release.
Manual dispatch invokes a root-owned operator through a dedicated unprivileged
runner.
The server runner is registered **only** to the private deployment repository,
never to either public application repository.

Both exact main commits must pass `production-release-checks`. The backend
check covers billing, refunds, payment review and invoice delivery; frontend
checks cover pricing/payment UX and both TypeScript applications. Other
existing CI workflows remain in place.
The backend's existing `pip-audit` check must also succeed for the exact main
commit. A failed, pending or missing dependency audit blocks deployment before
source staging, builds, migrations or any production restart. There is no
baseline-vulnerability exception.

Production currently uses source archives, including deployment configuration
not yet tracked by the application repositories. Consequently the operator
applies Git deltas from the recorded deployed commits to a copy of the active
archive, rather than replacing it with a fresh checkout. Unrelated deployed
files and production settings remain intact. Patch conflicts or a manually
changed release stop deployment and require explicit baseline reconciliation.
No production credential files may be introduced by Git.
Changes under `deploy/vps/` require an operator-reviewed infrastructure release
and baseline reconciliation rather than an automatic application-only switch.

Builds are sequential. An encrypted backup precedes migrations and activation.
API, worker, both frontends, public readiness and scheduler startup must pass
before source links and deployment state are promoted. Every Compose operation
uses an explicitly resolved physical release directory. Deployment never runs
the financial refund operator.

Application rollback does not automatically restore a database backup. Use
expand/contract migrations so the preceding app release remains compatible.
A failed commit pair is recorded to prevent repeated expensive automatic
retries. Inspect the failed run and production health before removing only
`/opt/suoops/deployment/failed-pair` to request a retry.

The root-owned `/usr/local/sbin/suoops-github-deploy` cannot be updated by the
runner, and its sudo permission accepts no arguments. Updating the operator or
reconciling a manual deployment requires the Recovery Console. The installer
verifies the operator checksum and official runner archive checksum, receives
the short-lived registration token without terminal echo, and stores runner
credentials outside application source directories. Do not commit or log
registration tokens, production environment files or runner credentials.
The runner home is `/opt/suoops-runner` with mode 700, outside the restricted
production source tree; installing it must not loosen application permissions.

## Approved smaller-server cutover

`rightsize-cutover.sh` is a one-off, root-only operator for the explicitly
approved December 2026 move. It is intentionally pinned to the original and
restore-tested candidate Droplet IDs and previously deployed image tag.
It does not deploy newer application commits, register another runner, delete
servers, alter DNS automatically or relax the Cloudflare perimeter.

Before `prepare`, put the checksum-verified script in the original server's
private `deployment/rightsize-20261201` directory, alongside its dedicated
migration key and pinned SSH hosts file. Preparation takes the deployment lock,
temporarily stops the private runner, stages its existing registration securely
over the VPC, preserves physical release paths and installs 2 GiB of
low-swappiness build headroom on the candidate. A failed preparation requires
checking its private log and restarting the original runner if necessary.
There is no application write pause in this phase.

Verify a provider Cloud Firewall permits only Cloudflare web ingress, the
existing owner SSH allowlist and original server's private SSH/HTTPS access
to the candidate. Save the three current proxied main/API/www DNS records
privately; leave Cloudflare-managed support records untouched. Only then run
`freeze perimeter-and-dns-baseline-verified` on the original. It drains the
old worker, stops the scheduler and API, installs reboot-persistent HTTP
503/Retry-After maintenance, and creates a quiescent encrypted off-server
backup before transferring the same checksum-verified bundle privately.
The stopped-API storage archive uses a network-isolated, read-only volume
mount rather than requiring the API container to run.

The candidate restores only into empty production volumes and verifies all
53 public table counts, complete canonical row contents, sequence values,
Redis RDB-to-AOF reload and uploaded files. Its scheduler, worker and runner
remain stopped. Private TLS/frontend/stylesheet probes temporarily open only
the unrouted candidate and restore persistent maintenance on exit.
Run `bash deploy/automation/rightsize-cutover.sh self-test` for the
nonprivileged canonical-data comparison regression checks.

After `READY_FOR_DNS`, update only the saved main/API/www A records to the
candidate and verify every persisted record while **both** origins still
show maintenance. Run `commit all-three-dns-records-verified` on the original.
This explicitly marks the forward-only point **before** starting the new
worker, opens the new origin only after readiness passes, and hands over
the single runner, backup timer and health timer. Releases remain manual-only.
Check public readiness, authenticated read-only application flows, a fresh
candidate backup and absence of old-host workers/timers afterward.

Before commit, `rollback-source dns-restored-and-candidate-fenced` is permitted
only after restoring and verifying all original DNS records. It fences the
candidate again before resuming the old services. After the forward-only
marker, the script deliberately refuses stale-database rollback: stop writes
and reverse-sync current data first. Errors remain explicit and require
operator inspection; no data restore is silently attempted.

The original server remains intact but fenced for rollback. Stopping it does
not end its billing; deletion requires separate approval after observation.
Runtime/restore tests and swap do not guarantee that every future image build
fits in 4 GiB; prefer reviewed off-host builds for sustained growth.

The original Caddy container predated release-directory symlinks. Its bind
mount still referenced the preceding release even after a successful reload.
The maintenance transition must reconcile the Caddy-only Compose service
before reloading; do not assume editing the current release file changes an
older container's mounted inode. The cutover required this Caddy-only rebind
while the API was stopped. The new origin then passed private HTTPS probes.
Expected HTTP 503 probes must not use curl's automatic HTTP retries: its
`Retry-After` header deliberately requests a customer delay, not an operator
startup-probe delay.
