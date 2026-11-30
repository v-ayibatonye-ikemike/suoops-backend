# SuoOps Deployment Guide

Production runs on DigitalOcean. Use the
[DigitalOcean VPS deployment runbook](../deploy/vps/README.md) as the source of
truth for deployment, configuration, backups, credential rotation and recovery.
The former Render and Vercel deployment instructions are retired.

## Production endpoints

| Service | URL |
|---------|-----|
| Main frontend | https://suoops.com |
| Support and admin frontend | https://support.suoops.com |
| API | https://api.suoops.com |
| API readiness | https://api.suoops.com/ready |

Both frontends, the API, Celery worker, scheduler, PostgreSQL and Redis run in
Docker Compose on the Droplet. Cloudflare fronts Caddy; database and Redis ports
must remain private.

Store production settings in the owner-only environment files described in the
runbook, never in Git. Use immutable release tags, verify readiness and run
the deployment/runtime checks before promoting a release. Do not assume a Git
push automatically deploys production.

## Admin IP access

The application admin allowlist and the DigitalOcean Cloud Firewall are separate:

- Manage admin-panel access through the admin IP allowlist. It combines database
  entries with `ADMIN_IP_ALLOWLIST` in the backend environment.
- Manage SSH access through the Cloud Firewall's operator source IP rules.
  Follow the runbook's dynamic-IP guidance to avoid locking out SSH.

Add only the intended IP or CIDR and preserve existing entries. Verify access
from the new address after applying a change.
