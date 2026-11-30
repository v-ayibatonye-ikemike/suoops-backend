# SuoOps Infrastructure Guide

Last updated: 13 November 2026.

Production compute is hosted on DigitalOcean, not Render or Vercel.
The [VPS runbook](../deploy/vps/README.md) documents the deployment topology,
firewall policy, secrets, backups, monitoring and recovery procedures.

## Architecture

```text
Browser / WhatsApp webhook
           |
       Cloudflare
           |
DigitalOcean Droplet (London)
           |
         Caddy
           |
  +--------+---------+
  |        |         |
Frontend Support    API
                     |
             PostgreSQL / Redis
                     |
             Celery worker / Beat
```

Only Caddy publishes application ports. PostgreSQL and Redis remain on the
private Docker network. A single Celery Beat scheduler runs separately from
the worker.

This is a single-VPS deployment, not a high-availability cluster. A Droplet
failure interrupts all hosted services. Use encrypted off-server backups,
restore checks and independent heartbeat alerts as described in the runbook.
Do not assume rolling or zero-downtime deployments.

## Operations

- [Deployment and admin IP access](DEPLOYMENT.md)
- [VPS deployment, firewall and recovery runbook](../deploy/vps/README.md)
- [Backup and recovery](BACKUP_AND_RECOVERY.md)

Older migration reports and implementation summaries are historical records,
not instructions for the current production platform.
