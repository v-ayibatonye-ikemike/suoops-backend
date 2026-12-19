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

Before deploying the manual fee reduction, update the installed operator via
the Recovery Console in coordination with the release. The old smoke check
expects ₦500 on a ₦1.14m manual invoice and will roll back the new application;
the updated check expects ₦200 and requires the new application build.

The runner home is `/opt/suoops-runner` with mode 700, outside the restricted
production source tree; installing it must not loosen application permissions.
