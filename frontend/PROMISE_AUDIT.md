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
- An external URL fails the audit only on a definitive error status, for example 404 or 410.
- A network error, a timeout, an HTTP 5xx that does not clear, or an HTTP 401, 403 or 429 is logged as a warning and does not fail the audit. A 5xx means the host failed to answer, and a 401, 403 or 429 means the host refused or throttled the checker; neither shows that the page is gone.
- When a host answers 401, 403, 429 or 5xx to HEAD, the check asks once more with GET before it reports the URL as unverified. A 404 from that GET still fails the audit.
- A host that answers 5xx is asked again, up to three attempts in all, one second and then two seconds apart. A network error or a timeout is retried at once, up to three attempts.
- The last line of the run counts the external URLs that stayed unverified, for example `promise-audit: ok (1 external URL(s) not verified)`, so a link that is only ever warned about stays visible.
- The external URL rules live in `scripts/promise-audit-external.mjs` and are tested in `src/__tests__/scripts/promise-audit-external.test.ts`.
- Keep the critical route and URL allowlists in `scripts/promise-audit.mjs` small and intentional.
