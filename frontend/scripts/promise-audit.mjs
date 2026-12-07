#!/usr/bin/env node

import { existsSync, readdirSync, readFileSync, statSync } from 'node:fs';
import path from 'node:path';
import process from 'node:process';

import { checkExternalUrl } from './promise-audit-external.mjs';

const ROOT = path.resolve(new URL('..', import.meta.url).pathname);
const APP_ROOT = path.join(ROOT, 'src', 'app');
const SRC_ROOT = path.join(ROOT, 'src');

const BANNED_SOURCE_PATTERNS = [
  // `include` (optional) restricts a rule to files under that directory.
  // The portal no longer mints or labels `rge_test_` sandbox keys (guarded by
  // src/__tests__/developer-portal-guards.test.ts); docs pages must never
  // present the sandbox prefix as a live API credential format.
  {
    label: 'Sandbox key prefix presented in docs',
    pattern: /rge_test_/g,
    include: path.join(APP_ROOT, 'docs'),
  },
  { label: 'Dead status host', pattern: /status\.regengine\.co/g },
  { label: 'Dead Slack host', pattern: /slack\.regengine\.co/g },
  { label: 'Dead legacy API host', pattern: /api\.regengine\.co/g },
  { label: 'Dead Cal.com CTA', pattern: /cal\.com\/regengine/g },
  { label: 'Overclaim: Start Free Trial', pattern: /Start Free Trial/g },
  { label: 'Overclaim: 14-day free trial', pattern: /14-day free trial/g },
  { label: 'Overclaim: Get API Access', pattern: /Get API Access/g },
  { label: 'Overclaim: community Slack', pattern: /community Slack/g },
  // Copy-remediation program 2026-08 (see COPY_AUDIT.md) — keep these dead:
  { label: 'Placeholder API host', pattern: /your-preview-host/g },
  { label: 'Fabricated evidence: customer interviews', pattern: /customer interviews/g },
  { label: 'Implied customers: Why teams switch', pattern: /Why teams switch/g },
  { label: 'Implied third parties: we have identified', pattern: /we have identified/g },
  { label: 'Legal verdict: FSMA 204 Compliant', pattern: /FSMA 204 Compliant/g },
  { label: 'Overclaim: tamper-proof', pattern: /[Tt]amper-proof/g },
  { label: 'Overclaim: unbreakable', pattern: /unbreakable/g },
  { label: 'Fake verification: Integrity Status: VERIFIED', pattern: /Integrity Status: VERIFIED/g },
  { label: 'Password-auth copy', pattern: /Create Password|Confirm Password|Reset your password/g },
  { label: 'Dead anchor: /#sandbox', pattern: /\/#sandbox/g },
  { label: 'Invented uptime stat', pattern: /uptime_percent/g },
  { label: 'Stale version promise: Coming in v1.1', pattern: /Coming in v1\.1/g },
  { label: 'Fake audit actor: dashboard_user', pattern: /dashboard_user/g },
  // Developer-docs pass 2026-10: /alpha only redirects, so a link to it is a dead end.
  // Every request-access CTA goes to /contact. Matches href="/alpha", href='/alpha',
  // href={"/alpha"} and /alpha?...; not /alpha-signup.
  { label: 'Dead-end CTA: href="/alpha" (use /contact)', pattern: /href=\{?\s*["']\/alpha(?=["'?#/])/g },
  // The portal playground returned simulated responses behind a "Demo Mode" switch.
  // `exclude` (optional, like `include` above) skips files under that directory. It
  // skips the playground only until the portal rebuild deletes it; remove the
  // exclusion then so the ban covers all of src.
  {
    label: 'Simulated responses: "Demo Mode"',
    pattern: /Demo Mode/g,
    exclude: path.join(APP_ROOT, 'developer', 'portal', 'playground'),
  },
];

const SOURCE_GLOBS = [
  path.join(SRC_ROOT, 'app'),
  path.join(SRC_ROOT, 'components'),
  path.join(SRC_ROOT, 'lib'),
];

const CRITICAL_INTERNAL_ROUTES = [
  '/',
  '/pricing',
  '/product',
  '/integrations',
  '/docs',
  '/docs/api',
  '/docs/quickstart',
  '/docs/sdks',
  '/developers',
  '/developer/portal',
  '/developer/portal/keys',
  '/about',
  '/blog',
  '/contact',
  '/privacy',
  '/terms',
  '/dpa',
  '/security',
  '/trust',
  '/tools',
  '/tools/ftl-checker',
  '/tools/recall-readiness',
  '/tools/roi-calculator',
  '/signup',
  '/login',
];

const CRITICAL_EXTERNAL_URLS = [
  'https://calendly.com/regengine/fsma-strategy-session',
  'https://supabase.com/privacy',
  'https://railway.app/legal/privacy',
  'https://vercel.com/legal/privacy-policy',
  'https://stripe.com/privacy',
  'https://resend.com/legal/privacy-policy',
  'https://sentry.io/privacy/',
  'https://www.fda.gov/food/food-safety-modernization-act-fsma/food-traceability-list',
  'https://www.ecfr.gov/current/title-21/chapter-I/subchapter-A/part-1/subpart-S/section-1.1455#p-1.1455(c)',
];

const findings = [];
// External URLs that stayed unverified (inconclusive). They do not fail the
// audit, but the summary line counts them so a link cannot sit unverified run
// after run without anyone noticing.
let unverifiedExternalUrls = 0;

function walk(dir, out = []) {
  for (const entry of readdirSync(dir)) {
    const fullPath = path.join(dir, entry);
    const stat = statSync(fullPath);
    if (stat.isDirectory()) {
      walk(fullPath, out);
      continue;
    }
    if (/\.(tsx?|jsx?|mjs|cjs|json|md)$/i.test(entry)) {
      out.push(fullPath);
    }
  }
  return out;
}

function routeExists(route) {
  const normalized = route === '/' ? '' : route.replace(/^\/+/, '');
  const base = path.join(APP_ROOT, normalized);
  const candidates = [
    path.join(base, 'page.tsx'),
    path.join(base, 'page.ts'),
    path.join(base, 'route.ts'),
    path.join(base, 'route.tsx'),
    path.join(APP_ROOT, `${normalized}.tsx`),
    path.join(APP_ROOT, `${normalized}.ts`),
  ];
  return candidates.some((candidate) => existsSync(candidate));
}

async function auditSourcePatterns() {
  const files = (await Promise.all(SOURCE_GLOBS.map((dir) => walk(dir)))).flat();

  for (const file of files) {
    const contents = readFileSync(file, 'utf8');
    for (const rule of BANNED_SOURCE_PATTERNS) {
      if (rule.include && !file.startsWith(rule.include + path.sep)) {
        continue;
      }
      if (rule.exclude && file.startsWith(rule.exclude + path.sep)) {
        continue;
      }
      const matches = contents.match(rule.pattern);
      if (matches && matches.length > 0) {
        findings.push({
          type: 'banned-source-pattern',
          label: rule.label,
          file,
          count: matches.length,
        });
      }
    }
  }
}

function auditInternalRoutes() {
  for (const route of CRITICAL_INTERNAL_ROUTES) {
    if (!routeExists(route)) {
      findings.push({
        type: 'missing-internal-route',
        route,
      });
    }
  }
}

function warnInconclusive(message) {
  console.warn(message);
  if (process.env.GITHUB_ACTIONS === 'true') {
    // Also annotate the run, so a host that stays unverifiable is seen
    // without opening the job log.
    process.stdout.write(`::warning title=Promise Audit::${message}\n`);
  }
}

async function auditExternalUrls() {
  if (process.env.PROMISE_AUDIT_SKIP_EXTERNAL === '1') {
    console.log('Skipping external URL checks because PROMISE_AUDIT_SKIP_EXTERNAL=1');
    return;
  }

  for (const url of CRITICAL_EXTERNAL_URLS) {
    const result = await checkExternalUrl(url);
    if (result.verdict === 'broken') {
      // A definitive HTTP error status means the link is genuinely
      // broken (wrong path, removed page) — fail the build.
      findings.push({
        type: 'bad-external-url',
        url,
        status: result.status,
      });
      continue;
    }
    if (result.verdict === 'inconclusive') {
      // INCONCLUSIVE: no answer arrived (network error / timeout / abort),
      // the host failed to answer on every attempt (HTTP 5xx), or the host
      // refused or throttled this checker (HTTP 401 / 403 / 429).
      // None of these proves the URL is dead, and hard-failing on them flaked
      // this gate on unrelated PRs (calendly.com stalling a bot user-agent,
      // ecfr.gov answering 403 or 500 to CI runners). Warn so a persistently
      // unreachable host is still visible in logs, but do not fail the
      // build — only a definitive error status (404, 410, other 4xx) does that.
      unverifiedExternalUrls += 1;
      const detail = 'status' in result ? `HTTP ${result.status}` : result.error;
      warnInconclusive(
        `promise-audit: WARN could not verify external URL ${url} ` +
          `(${detail}) — treating as inconclusive, not a dead link`,
      );
      continue;
    }
    if (result.verdict !== 'ok') {
      // Fail closed: a verdict this loop does not know must not pass.
      findings.push({
        type: 'bad-external-url',
        url,
        error: `unknown verdict ${String(result.verdict)}`,
      });
    }
  }
}

function printSummary() {
  if (findings.length === 0) {
    console.log(
      unverifiedExternalUrls === 0
        ? 'promise-audit: ok'
        : `promise-audit: ok (${unverifiedExternalUrls} external URL(s) not verified)`,
    );
    return;
  }

  console.error('promise-audit: found issues');
  for (const finding of findings) {
    if (finding.type === 'banned-source-pattern') {
      console.error(`- ${finding.label}: ${finding.file} (${finding.count})`);
      continue;
    }
    if (finding.type === 'missing-internal-route') {
      console.error(`- Missing internal route backing file: ${finding.route}`);
      continue;
    }
    if (finding.type === 'bad-external-url') {
      const detail = 'status' in finding ? `HTTP ${finding.status}` : finding.error;
      console.error(`- External URL check failed: ${finding.url} (${detail})`);
    }
  }
}

async function main() {
  await auditSourcePatterns();
  auditInternalRoutes();
  await auditExternalUrls();
  printSummary();
  process.exit(findings.length === 0 ? 0 : 1);
}

await main();
