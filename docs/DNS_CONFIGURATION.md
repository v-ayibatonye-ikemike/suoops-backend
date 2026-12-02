# Production DNS configuration

Cloudflare manages authoritative DNS for `suoops.com`. The nameservers verified
on 2026-12-02 are `bob.ns.cloudflare.com` and `kay.ns.cloudflare.com`.

| Hostname | Production service |
| --- | --- |
| `suoops.com`, `www.suoops.com` | Main frontend on the production VPS |
| `api.suoops.com` | API on the production VPS |
| `support.suoops.com` | Cloudflare Workers support/admin Custom Domain |

Use the approved current origin records in Cloudflare. Do not copy origin IPs,
nameservers or aliases from historical migration reports. Preserve the existing
proxy, TLS and hostname-routing settings unless the release explicitly changes
them.

## Making a change

1. Record the existing DNS configuration privately for rollback.
2. Verify service readiness and the exact approved hostname before changing its
   record or Custom Domain.
3. Keep unrelated website, API, mail and domain-verification records unchanged.
4. Verify HTTPS and the affected user flows after propagation.

The support frontend's `support-suoops/README.md` describes its Cloudflare Custom
Domain cutover and rollback. The production deployment workflow does not manage
DNS or registrar configuration.

## Email records

Manage MX, SPF, DKIM and DMARC through Cloudflare using values supplied by the
active email provider. Mail-related CNAME records must remain DNS-only.
Preserve all active sender-verification records when changing website hosting.

## Checks

```bash
dig +short NS suoops.com
dig +short suoops.com
dig +short api.suoops.com
curl --fail --head https://suoops.com
curl --fail --head https://support.suoops.com
```

See [production deployment](./DEPLOYMENT.md) for release gates and operator
procedures.
