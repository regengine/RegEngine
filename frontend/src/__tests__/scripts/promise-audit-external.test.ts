// @vitest-environment node
import { spawnSync } from 'node:child_process';

import { afterEach, describe, expect, it, vi } from 'vitest';

import {
  checkExternalUrl,
  classifyExternalStatus,
} from '../../../scripts/promise-audit-external.mjs';

const PAGE = 'https://external.example/page';

// Do not wait between attempts at a server error.
const NO_PAUSE = { retryDelayMs: 0 };

type Answer = number | Error;

/**
 * Stub fetch so each HTTP method gets a fixed status, or a network error. A
 * list answers that method's requests in turn, and its last entry repeats.
 */
function stubFetch(answers: { HEAD: Answer | Answer[]; GET?: Answer | Answer[] }) {
  const requests = { HEAD: 0, GET: 0 };
  const fetchMock = vi.fn(async (_url: string, init?: RequestInit) => {
    const method = (init?.method ?? 'GET') as 'HEAD' | 'GET';
    const planned = answers[method];
    const answer = Array.isArray(planned)
      ? planned[Math.min(requests[method], planned.length - 1)]
      : planned;
    requests[method] += 1;
    if (answer === undefined) {
      throw new Error(`unexpected ${method} request`);
    }
    if (answer instanceof Error) {
      throw answer;
    }
    return new Response(null, { status: answer });
  });
  vi.stubGlobal('fetch', fetchMock);
  return fetchMock;
}

function methodsOf(fetchMock: ReturnType<typeof stubFetch>) {
  return fetchMock.mock.calls.map(([, init]) => init?.method);
}

afterEach(() => {
  vi.useRealTimers();
  vi.unstubAllGlobals();
});

describe('classifyExternalStatus', () => {
  it.each([200, 204, 301, 399])('treats %i as a working link', (status) => {
    expect(classifyExternalStatus(status)).toBe('ok');
  });

  it.each([401, 403, 429])(
    'treats %i as inconclusive: the host refused or throttled the checker',
    (status) => {
      expect(classifyExternalStatus(status)).toBe('inconclusive');
    },
  );

  it.each([500, 502, 503, 504, 599])(
    'treats %i as inconclusive: the host failed to answer',
    (status) => {
      expect(classifyExternalStatus(status)).toBe('inconclusive');
    },
  );

  it.each([400, 404, 410, 451])('treats %i as a broken link', (status) => {
    expect(classifyExternalStatus(status)).toBe('broken');
  });
});

describe('checkExternalUrl', () => {
  it('accepts a page that answers HEAD', async () => {
    const fetchMock = stubFetch({ HEAD: 200 });

    await expect(checkExternalUrl(PAGE)).resolves.toEqual({
      verdict: 'ok',
      status: 200,
    });
    expect(methodsOf(fetchMock)).toEqual(['HEAD']);
  });

  it('fails a removed page without a second request', async () => {
    const fetchMock = stubFetch({ HEAD: 404 });

    await expect(checkExternalUrl(PAGE)).resolves.toEqual({
      verdict: 'broken',
      status: 404,
    });
    expect(methodsOf(fetchMock)).toEqual(['HEAD']);
  });

  it('is inconclusive when the host keeps answering a server error', async () => {
    const fetchMock = stubFetch({ HEAD: 503, GET: 503 });

    await expect(checkExternalUrl(PAGE, NO_PAUSE)).resolves.toEqual({
      verdict: 'inconclusive',
      status: 503,
    });
    expect(methodsOf(fetchMock)).toEqual(['HEAD', 'GET', 'HEAD', 'GET', 'HEAD', 'GET']);
  });

  it('accepts a page whose host answers a server error once and then recovers', async () => {
    const fetchMock = stubFetch({ HEAD: [500, 200], GET: 500 });

    await expect(checkExternalUrl(PAGE, NO_PAUSE)).resolves.toEqual({
      verdict: 'ok',
      status: 200,
    });
    expect(methodsOf(fetchMock)).toEqual(['HEAD', 'GET', 'HEAD']);
  });

  it('accepts a page whose host fails HEAD with a server error and serves GET', async () => {
    const fetchMock = stubFetch({ HEAD: 500, GET: 200 });

    await expect(checkExternalUrl(PAGE, NO_PAUSE)).resolves.toEqual({
      verdict: 'ok',
      status: 200,
    });
    expect(methodsOf(fetchMock)).toEqual(['HEAD', 'GET']);
  });

  it('fails a removed page even when the host fails HEAD with a server error', async () => {
    stubFetch({ HEAD: 500, GET: 404 });

    await expect(checkExternalUrl(PAGE, NO_PAUSE)).resolves.toEqual({
      verdict: 'broken',
      status: 404,
    });
  });

  it('waits one second, then two, between attempts at a server error', async () => {
    vi.useFakeTimers();
    const fetchMock = stubFetch({ HEAD: 503, GET: 503 });

    const result = checkExternalUrl(PAGE);
    await vi.advanceTimersByTimeAsync(999);
    expect(methodsOf(fetchMock)).toHaveLength(2);
    await vi.advanceTimersByTimeAsync(1);
    expect(methodsOf(fetchMock)).toHaveLength(4);
    await vi.advanceTimersByTimeAsync(1999);
    expect(methodsOf(fetchMock)).toHaveLength(4);
    await vi.advanceTimersByTimeAsync(1);
    expect(methodsOf(fetchMock)).toHaveLength(6);
    await expect(result).resolves.toEqual({ verdict: 'inconclusive', status: 503 });
  });

  it('falls back to GET when the host does not support HEAD', async () => {
    const fetchMock = stubFetch({ HEAD: 405, GET: 200 });

    await expect(checkExternalUrl(PAGE)).resolves.toEqual({
      verdict: 'ok',
      status: 200,
    });
    expect(methodsOf(fetchMock)).toEqual(['HEAD', 'GET']);
  });

  it('accepts a page whose host refuses HEAD and serves GET', async () => {
    const fetchMock = stubFetch({ HEAD: 403, GET: 200 });

    await expect(checkExternalUrl(PAGE)).resolves.toEqual({
      verdict: 'ok',
      status: 200,
    });
    expect(methodsOf(fetchMock)).toEqual(['HEAD', 'GET']);
  });

  it.each([401, 403, 429])(
    'fails a removed page even when the host refuses HEAD with %i',
    async (status) => {
      stubFetch({ HEAD: status, GET: 404 });

      await expect(checkExternalUrl(PAGE)).resolves.toEqual({
        verdict: 'broken',
        status: 404,
      });
    },
  );

  it.each([401, 403, 429])(
    'is inconclusive when the host answers %i to HEAD and to GET',
    async (status) => {
      const fetchMock = stubFetch({ HEAD: status, GET: status });

      await expect(checkExternalUrl(PAGE)).resolves.toEqual({
        verdict: 'inconclusive',
        status,
      });
      expect(methodsOf(fetchMock)).toEqual(['HEAD', 'GET']);
    },
  );

  it.each([401, 403, 429])(
    'keeps the %i answer when the GET gets no answer, without a retry',
    async (status) => {
      const fetchMock = stubFetch({ HEAD: status, GET: new Error('socket hang up') });

      await expect(checkExternalUrl(PAGE)).resolves.toEqual({
        verdict: 'inconclusive',
        status,
      });
      expect(methodsOf(fetchMock)).toEqual(['HEAD', 'GET']);
    },
  );

  it('accepts a page whose host answers 401 to HEAD and serves GET', async () => {
    const fetchMock = stubFetch({ HEAD: 401, GET: 200 });

    await expect(checkExternalUrl(PAGE)).resolves.toEqual({
      verdict: 'ok',
      status: 200,
    });
    expect(methodsOf(fetchMock)).toEqual(['HEAD', 'GET']);
  });

  it('is inconclusive after three attempts when no answer arrives', async () => {
    const fetchMock = stubFetch({ HEAD: new Error('connect ETIMEDOUT') });

    await expect(checkExternalUrl(PAGE)).resolves.toEqual({
      verdict: 'inconclusive',
      error: 'connect ETIMEDOUT',
    });
    expect(methodsOf(fetchMock)).toEqual(['HEAD', 'HEAD', 'HEAD']);
  });
});

// The audit script itself, run the way CI runs it. A preload replaces fetch,
// so no request leaves the machine.
describe('promise-audit.mjs with a stubbed network', () => {
  const ECFR_HOST = 'www.ecfr.gov';
  const FDA_HOST = 'www.fda.gov';
  const FETCH_STUB = `
    const table = JSON.parse(process.env.PROMISE_AUDIT_TEST_STATUS);
    globalThis.fetch = async (url, init = {}) => {
      const entry = table[new URL(url).host] ?? 200;
      const status = typeof entry === 'number' ? entry : entry[init.method ?? 'GET'];
      return new Response(null, { status });
    };
  `;

  function runAudit(
    table: Record<string, number | { HEAD: number; GET: number }>,
    env: Record<string, string> = {},
  ) {
    return spawnSync(
      process.execPath,
      [
        '--import',
        `data:text/javascript,${encodeURIComponent(FETCH_STUB)}`,
        'scripts/promise-audit.mjs',
      ],
      {
        cwd: process.cwd(),
        encoding: 'utf8',
        env: {
          NODE_ENV: 'test',
          PATH: process.env.PATH ?? '',
          PROMISE_AUDIT_TEST_STATUS: JSON.stringify(table),
          ...env,
        },
      },
    );
  }

  it('warns and does not report a dead link when a host refuses the checker', () => {
    const run = runAudit({ [ECFR_HOST]: 403 });

    expect(run.status).toBe(0);
    expect(run.stderr).toMatch(
      /WARN could not verify external URL https:\/\/www\.ecfr\.gov\S* \(HTTP 403\)/,
    );
    expect(run.stdout).toMatch(/promise-audit: ok \(1 external URL\(s\) not verified\)/);
    expect(run.stderr).not.toContain('External URL check failed');
    expect(run.stdout).not.toContain('::warning');
  });

  it('warns and passes when a host answers 401, as www.fda.gov did to a CI runner', () => {
    const run = runAudit({ [FDA_HOST]: 401 });

    expect(run.status).toBe(0);
    expect(run.stderr).toMatch(
      /WARN could not verify external URL https:\/\/www\.fda\.gov\S* \(HTTP 401\)/,
    );
    expect(run.stderr).not.toContain('External URL check failed');
  });

  // The checker pauses 1 s and then 2 s between attempts at a server error, so
  // this run takes about three seconds of real time.
  it('warns and passes when a host keeps answering a server error', () => {
    const run = runAudit({ [ECFR_HOST]: 500 });

    expect(run.status).toBe(0);
    expect(run.stderr).toMatch(
      /WARN could not verify external URL https:\/\/www\.ecfr\.gov\S* \(HTTP 500\)/,
    );
    expect(run.stderr).not.toContain('External URL check failed');
  }, 30000);

  it('prints a plain ok when every external URL answers', () => {
    const run = runAudit({});

    expect(run.status).toBe(0);
    expect(run.stdout).toMatch(/^promise-audit: ok$/m);
    expect(run.stderr).not.toContain('WARN');
  });

  it('annotates the run inside GitHub Actions', () => {
    const run = runAudit({ [ECFR_HOST]: 429 }, { GITHUB_ACTIONS: 'true' });

    expect(run.status).toBe(0);
    expect(run.stdout).toMatch(
      /^::warning title=Promise Audit::promise-audit: WARN could not verify external URL .*\(HTTP 429\)/m,
    );
    expect(run.stderr).not.toContain('External URL check failed');
  });

  it('fails on a removed page even when the host refuses HEAD', () => {
    const run = runAudit({ [ECFR_HOST]: { HEAD: 403, GET: 404 } });

    expect(run.status).toBe(1);
    expect(run.stderr).toMatch(
      /External URL check failed: https:\/\/www\.ecfr\.gov\S* \(HTTP 404\)/,
    );
  });

  it('fails on a removed page even when the host answers 401 to HEAD', () => {
    const run = runAudit({ [FDA_HOST]: { HEAD: 401, GET: 404 } });

    expect(run.status).toBe(1);
    expect(run.stderr).toMatch(
      /External URL check failed: https:\/\/www\.fda\.gov\S* \(HTTP 404\)/,
    );
  });
});
