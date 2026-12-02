# SuoOps production deployment

The main frontend, API and background workers run on the production
DigitalOcean VPS. The support/admin site runs on Cloudflare Workers, with its
VPS container retained as a warm rollback service. DNS is managed in Cloudflare.
AWS supplies object storage and email services.

## Application releases

1. Prepare narrowly scoped pull requests against the application repositories'
   `main` branches. Do not include production environment files.
2. Run the relevant tests, type checks and production builds.
3. Merge only after the release checks pass. Both exact application `main`
   commits must pass `production-release-checks`; the backend must also pass
   `pip-audit`.
4. In the private `suoops-deploy` repository, select **Actions > Production
   deployment > Run workflow** on `main`. Publishing application code does not
   automatically dispatch the VPS release.
5. Wait for the deployment job to finish, then verify the public landing page,
   shop discovery, API readiness and support site.

The operator stages checked Git deltas against the recorded production source,
builds application images, takes an encrypted backup, runs migrations and checks
container and public health before promoting deployment state. It preserves
production settings. Failed activation triggers application rollback, not an
automatic database restore.

See the [deployment operator guide](../deploy/automation/README.md) for locking,
required checks, failure handling and recovery restrictions. Infrastructure
changes require a separate operator-reviewed release.

## Support-site releases

The frontend repository's `support-suoops/README.md` documents the Cloudflare
Workers build, approved domains, token permissions and rollback process. Its
builds use the support application's own manifest and lockfile. Do not remove
the fallback VPS service during the observation period.

## Configuration and secrets

- Keep backend secrets in protected, operator-managed VPS environment files.
- Set public frontend API URLs to `https://api.suoops.com` at build time.
- Keep support build configuration and restricted deployment credentials in
  Cloudflare's approved settings.
- Allow only approved production browser origins in backend CORS.
- Never copy credentials into source control, build logs or `NEXT_PUBLIC_*`
  variables.

## Verification and troubleshooting

- Check GitHub Actions for the exact failed check or deployment step.
- Inspect service logs on the production VPS through the approved operator
  access path; inspect support builds in Cloudflare.
- Use [DNS configuration](./DNS_CONFIGURATION.md) for hostname ownership.
- Confirm HTTPS, authentication, invoices, payment callbacks and storefront
  discovery after changes to their corresponding surfaces.
- Investigate failed releases before explicitly retrying; do not bypass audit
  gates, overwrite deployment state or disable rollback protections.

Older migration reports are historical records, not current deployment
instructions.

## Dependency maintenance

The frontend and support app use separate lockfiles. Install with `npm ci`,
check both dependency trees, run the frontend release tests and build both the
main app and the Cloudflare support bundle after dependency changes.
The scoped build-tool overrides keep the existing Node 22 deployment runtime;
they must be revalidated when their owning packages change.

The 2026-12-02 cleanup upgrades affected runtime dependencies and available
build/test dependencies. It also removes the unused direct Zod dependency and
upgrades backend pytest together with its asyncio plugin.

One upstream fix remains unavailable: `cross-spawn` advisory
[GHSA-ghv9-86vm-4v8m](https://github.com/advisories/GHSA-ghv9-86vm-4v8m)
advertises version `7.1.0`, but both checked registries return 404 for that
release. It is pulled in by ESLint, concerns Windows batch-file execution, and
is not a production application dependency. Keep the alert open; do not
downgrade ESLint to an incompatible major, suppress the advisory or add an
uninstallable override. Update and retest once the fixed release is available.
