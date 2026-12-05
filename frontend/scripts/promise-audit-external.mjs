// External URL checks for promise-audit.mjs.
//
// They live in their own module so the verdict rules can be unit-tested
// without running the audit (promise-audit.mjs runs as soon as it is loaded).

// HEAD answers that say the host does not support the method.
const HEAD_NOT_SUPPORTED_STATUSES = new Set([405, 501]);

// Answers that mean the host refused or throttled this checker: bot walls and
// rate limits. They do not show that the page is gone.
const ACCESS_REFUSED_STATUSES = new Set([401, 403, 429]);

// Each URL is tried up to three times. After a server error the checker waits
// 1 s before the second attempt and 2 s before the third. Network errors and
// timeouts are retried at once, as before.
const ATTEMPTS = 3;
const SERVER_ERROR_RETRY_DELAY_MS = 1000;

// A 5xx means the host failed to answer: an outage, or a gateway that gave up
// (a 504 is the same condition as this checker's own timeout). It does not show
// that the page is gone either.
function isServerError(status) {
  return status >= 500 && status <= 599;
}

/**
 * What one HTTP status says about an external link.
 *
 * - 'ok': the page answered.
 * - 'inconclusive': the host refused or throttled the checker (401, 403, 429),
 *   or failed to answer (5xx).
 * - 'broken': a definitive error status, for example 404 or 410.
 */
export function classifyExternalStatus(status) {
  if (status < 400) {
    return 'ok';
  }
  if (ACCESS_REFUSED_STATUSES.has(status) || isServerError(status)) {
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

// One attempt: HEAD, then GET when HEAD says nothing usable.
async function fetchOnce(url) {
  // Prefer HEAD — lighter, and less likely to hang on a heavy page
  // render than a full GET. Fall back to GET if the host rejects HEAD.
  const head = await fetchWithTimeout(url, 30000, 'HEAD');
  if (HEAD_NOT_SUPPORTED_STATUSES.has(head.status)) {
    return await fetchWithTimeout(url, 30000, 'GET');
  }
  if (ACCESS_REFUSED_STATUSES.has(head.status) || isServerError(head.status)) {
    // The host refused HEAD or failed on it. Ask once with GET: some hosts
    // answer 403 or 500 to HEAD and serve the page to GET, and a GET can still
    // show a removed page as 404. If the GET gets no answer, keep the HEAD
    // answer and do not repeat the pair within this attempt.
    try {
      return await fetchWithTimeout(url, 30000, 'GET');
    } catch {
      return head;
    }
  }
  return head;
}

async function fetchWithRetry(url, retryDelayMs) {
  // Some external hosts (e.g. calendly.com) intermittently take a long time
  // to first byte, or stall a bot user-agent entirely, and some answer 5xx for
  // a moment (ecfr.gov answered 500 to one CI run). Retry a few times with a
  // generous timeout before giving up. A server error is retried after a
  // pause; its last answer stands if it never clears.
  let outcome;
  for (let i = 0; i < ATTEMPTS; i++) {
    if (i > 0 && outcome.response) {
      await new Promise((resolve) => setTimeout(resolve, retryDelayMs * i));
    }
    try {
      const response = await fetchOnce(url);
      if (!isServerError(response.status)) {
        return response;
      }
      outcome = { response };
    } catch (error) {
      outcome = { error };
    }
  }
  if (outcome.response) {
    return outcome.response;
  }
  throw outcome.error;
}

/**
 * Check one external URL.
 *
 * Returns `{ verdict, status }` when the host answered and
 * `{ verdict: 'inconclusive', error }` when no answer arrived (network error,
 * timeout, abort). Only the verdict 'broken' should fail the audit.
 *
 * `retryDelayMs` is the pause before the second attempt after a server error
 * (the third waits twice as long); tests pass 0.
 */
export async function checkExternalUrl(
  url,
  { retryDelayMs = SERVER_ERROR_RETRY_DELAY_MS } = {},
) {
  try {
    const response = await fetchWithRetry(url, retryDelayMs);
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
