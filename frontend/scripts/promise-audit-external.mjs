// External URL checks for promise-audit.mjs.
//
// They live in their own module so the verdict rules can be unit-tested
// without running the audit (promise-audit.mjs runs as soon as it is loaded).

// HEAD answers that say the host does not support the method.
const HEAD_NOT_SUPPORTED_STATUSES = new Set([405, 501]);

// Answers that mean the host refused or throttled this checker: bot walls and
// rate limits. They do not show that the page is gone.
const ACCESS_REFUSED_STATUSES = new Set([401, 403, 429]);

/**
 * What one HTTP status says about an external link.
 *
 * - 'ok': the page answered.
 * - 'inconclusive': the host refused or throttled the checker (401, 403, 429).
 * - 'broken': a definitive error status, for example 404, 410 or a 5xx.
 */
export function classifyExternalStatus(status) {
  if (status < 400) {
    return 'ok';
  }
  if (ACCESS_REFUSED_STATUSES.has(status)) {
    return 'inconclusive';
  }
  return 'broken';
}

async function fetchWithTimeout(url, timeoutMs = 30000, method = 'GET') {
  const controller = new AbortController();
  const timeout = setTimeout(() => controller.abort(), timeoutMs);
  try {
    return await fetch(url, {
      method,
      redirect: 'follow',
      cache: 'no-store',
      signal: controller.signal,
      // A real browser UA — some hosts (calendly) stall or block obvious
      // bot user-agents, producing inconclusive timeouts.
      headers: {
        'user-agent':
          'Mozilla/5.0 (compatible; regengine-promise-audit/1.0; +https://regengine.co)',
      },
    });
  } finally {
    clearTimeout(timeout);
  }
}

async function fetchWithRetry(url, attempts = 3) {
  // Some external hosts (e.g. calendly.com) intermittently take a long time
  // to first byte, or stall a bot user-agent entirely. Retry a few times
  // with a generous timeout before giving up.
  let lastError;
  for (let i = 0; i < attempts; i++) {
    try {
      // Prefer HEAD — lighter, and less likely to hang on a heavy page
      // render than a full GET. Fall back to GET if the host rejects HEAD.
      const head = await fetchWithTimeout(url, 30000, 'HEAD');
      if (HEAD_NOT_SUPPORTED_STATUSES.has(head.status)) {
        return await fetchWithTimeout(url, 30000, 'GET');
      }
      if (ACCESS_REFUSED_STATUSES.has(head.status)) {
        // The host refused HEAD. Ask once with GET: some hosts answer 403
        // to HEAD and serve the page to GET, and a GET can still show a
        // removed page as 404. If the GET gets no answer, keep the refused
        // HEAD answer and do not repeat the pair.
        try {
          return await fetchWithTimeout(url, 30000, 'GET');
        } catch {
          return head;
        }
      }
      return head;
    } catch (error) {
      lastError = error;
    }
  }
  throw lastError;
}

/**
 * Check one external URL.
 *
 * Returns `{ verdict, status }` when the host answered and
 * `{ verdict: 'inconclusive', error }` when no answer arrived (network error,
 * timeout, abort). Only the verdict 'broken' should fail the audit.
 */
export async function checkExternalUrl(url) {
  try {
    const response = await fetchWithRetry(url);
    return {
      verdict: classifyExternalStatus(response.status),
      status: response.status,
    };
  } catch (error) {
    return {
      verdict: 'inconclusive',
      error: error instanceof Error ? error.message : String(error),
    };
  }
}
