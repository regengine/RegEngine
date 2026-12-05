# Promise Audit

Run `npm run promise:audit` before deploys and in CI.

What it checks:
- banned dead-host and overclaim strings in `src/`
- critical internal routes still exist in `src/app`
- critical external URLs do not answer with a definitive error status

Current banned strings include:
- `status.regengine.co`
- `slack.regengine.co`
- `api.regengine.co`
- `cal.com/regengine`
- `Start Free Trial`
- `14-day free trial`
- `Get API Access`
- `community Slack`

Notes:
- Set `PROMISE_AUDIT_SKIP_EXTERNAL=1` to skip live external URL fetches.
- An external URL fails the audit only on a definitive error status, for example 404, 410 or a 5xx.
- A network error, a timeout, or an HTTP 401, 403 or 429 is logged as a warning and does not fail the audit. A 401, 403 or 429 means the host refused or throttled the checker; it does not show that the page is gone.
- When a host answers 401, 403 or 429 to HEAD, the check asks once more with GET before it reports the URL as unverified. A 404 from that GET still fails the audit.
- The external URL rules live in `scripts/promise-audit-external.mjs` and are tested in `src/__tests__/scripts/promise-audit-external.test.ts`.
- Keep the critical route and URL allowlists in `scripts/promise-audit.mjs` small and intentional.
