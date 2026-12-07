import { NextRequest, NextResponse } from 'next/server';
import { createServerClient } from '@supabase/ssr';
import { decodeRegEngineClaims } from '@/lib/jwt-claims';
import {
    verifyCsrfToken,
    CSRF_HEADER,
    CSRF_SIG_COOKIE,
    CSRF_PROTECTED_METHODS,
    isCsrfExempt,
    isSameOriginOnlyMutation,
} from '@/lib/csrf';
import { buildCsp } from '@/lib/csp';
import { isAuthenticatedAppRoute } from '@/lib/app-routes';

// ---------------------------------------------------------------------------
// Tenant status cache — avoids a DB query on every Supabase-path request.
// In-memory LRU with a 10-minute TTL. The key is the user AND the tenant:
// row-level security limits the read to the caller's own memberships, so one
// user's result says nothing about what another may see. Only a status that
// was actually read is cached; a failed or empty read is tried again.
// ---------------------------------------------------------------------------
// #1180: raised from 2 min → 10 min. Tenant suspensions are rare enough that
// a 10-min staleness window is acceptable.
const TENANT_STATUS_CACHE_TTL_MS = 10 * 60 * 1000;
const TENANT_STATUS_CACHE_MAX_SIZE = 256;

interface TenantStatusCacheEntry {
    status: string;
    expiresAt: number;
}

const tenantStatusCache = new Map<string, TenantStatusCacheEntry>();

function getTenantStatusCached(key: string): string | undefined {
    const entry = tenantStatusCache.get(key);
    if (!entry) return undefined; // cache miss
    if (Date.now() > entry.expiresAt) {
        tenantStatusCache.delete(key);
        return undefined;
    }
    // Move to end for LRU ordering (Map preserves insertion order)
    tenantStatusCache.delete(key);
    tenantStatusCache.set(key, entry);
    return entry.status;
}

function setTenantStatusCached(key: string, tenantStatus: string): void {
    // Evict oldest entry if at capacity
    if (tenantStatusCache.size >= TENANT_STATUS_CACHE_MAX_SIZE) {
        const oldestKey = tenantStatusCache.keys().next().value;
        if (oldestKey) tenantStatusCache.delete(oldestKey);
    }
    tenantStatusCache.set(key, {
        status: tenantStatus,
        expiresAt: Date.now() + TENANT_STATUS_CACHE_TTL_MS,
    });
}

// Only FSMA verticals are supported — all others redirect to home.
const ALLOWED_VERTICALS = ['food-safety', 'fsma', 'fsma-204'];

// Developer-facing routes that require a signed-in session.
// Documentation (/docs) and the public developers page (/developers) are PUBLIC
// to enable developer evaluation. The developer portal at /developer/portal
// (and everything under it) is gated.
//
// This is a UX gate, not an authority: for the opaque __Host-regengine_session
// cookie, requireAppAuth() below only checks that the cookie is present, not
// that it is valid. The portal layout (DashboardLayout, via useAuth) is the
// second UX gate, and the backend authorizes every API call the page makes.
//
// #2886 These MUST be the real rendered page paths. isGatedRoute() matches on
// `pathname === route || pathname.startsWith(route + '/')`, so a route listed
// here that has no corresponding page under src/app gates nothing. The portal
// lives at src/app/developer/portal. (The leftover src/app/api-keys/page.tsx is
// a bare redirect() to /developer/portal/keys, so it is gated transitively by
// its destination.) Exported for the structural guard in
// src/__tests__/proxy-gated-dev-routes.test.ts, which fails the build if an
// entry here stops naming a real page.
export const GATED_DEV_ROUTES = [
    '/developer/portal',
];

// All docs are public — developer evaluation requires accessible documentation.
const PUBLIC_DOCS = [
    '/docs',
    '/docs/fsma-204',
    '/docs/api',
    '/docs/authentication',
    '/docs/quickstart',
    '/docs/sdks',
    '/docs/webhooks',
    '/docs/rate-limits',
    '/docs/errors',
    '/docs/changelog',
];

function isGatedRoute(pathname: string): boolean {
    return GATED_DEV_ROUTES.some(route =>
        pathname === route || pathname.startsWith(route + '/')
    );
}

function isPublicDoc(pathname: string): boolean {
    return PUBLIC_DOCS.some(route => pathname === route);
}

/**
 * Lightweight local check for Supabase session cookie presence.
 *
 * Used for #538 cross-validation: when a custom JWT is valid, we also
 * require that a Supabase session cookie exists. A missing Supabase cookie
 * while a custom JWT is present indicates a desync (e.g. logged out on
 * another tab via Supabase signOut) and triggers re-authentication.
 *
 * Uses cookie name pattern inspection — no network call — to keep
 * middleware fast. Returns true (skip validation) when Supabase is not
 * configured so non-Supabase deployments are unaffected.
 */
function hasSomeSupabaseCookie(request: NextRequest): boolean {
    if (!process.env.NEXT_PUBLIC_SUPABASE_URL) return true; // Supabase not configured
    return request.cookies.getAll().some(c => c.name.includes('-auth-token'));
}

/**
 * Decode the RegEngine JWT from the re_access_token cookie.
 *
 * Signature verification is delegated to the backend (services/admin owns
 * `JWTKeyRegistry` and is the authoritative verifier). Mirroring backend
 * signing keys into Vercel env vars caused silent 401 storms every time
 * the backend rotated via `JWTKeyRegistry.rotate()`. The middleware now
 * decodes claims, sanity-checks issuer/audience/exp, and reads
 * tenant_status / is_sysadmin from the payload. Every gated action the
 * user can reach from here proxies to the backend, which enforces the
 * signature; an attacker forging an unsigned token still cannot do
 * anything except hit a backend that immediately rejects them.
 *
 * Revocation freshness was already best-effort in this layer (Edge can't
 * reach Redis); the backend /auth/refresh endpoint remains the revocation
 * gate.
 *
 * Returns the decoded payload if the claims look valid, null otherwise.
 */
async function verifyRegEngineToken(token: string): Promise<Record<string, unknown> | null> {
    return decodeRegEngineClaims(token);
}

/**
 * Check for a valid Supabase session.
 * Returns the Supabase user if authenticated, null otherwise.
 */
async function checkSupabaseSession(request: NextRequest): Promise<{ user: Record<string, unknown> | null; response: NextResponse }> {
    let supabaseResponse = NextResponse.next({ request });
    const supabaseUrl = process.env.NEXT_PUBLIC_SUPABASE_URL;
    const supabaseKey = process.env.NEXT_PUBLIC_SUPABASE_ANON_KEY;

    if (!supabaseUrl || !supabaseKey) {
        return { user: null, response: supabaseResponse };
    }

    const supabase = createServerClient(supabaseUrl, supabaseKey, {
        cookies: {
            getAll() {
                return request.cookies.getAll();
            },
            setAll(cookiesToSet) {
                cookiesToSet.forEach(({ name, value }) =>
                    request.cookies.set(name, value)
                );
                supabaseResponse = NextResponse.next({ request });
                cookiesToSet.forEach(({ name, value, options }) =>
                    supabaseResponse.cookies.set(name, value, options)
                );
            },
        },
    });

    const { data: { user } } = await supabase.auth.getUser();
    return { user: user as Record<string, unknown> | null, response: supabaseResponse };
}

/**
 * Auth gate for app routes.
 *
 * Authentication strategy (checked in order):
 *   1. __Host-regengine_session opaque backend session cookie
 *   2. re_access_token HTTP-only cookie (legacy custom JWT)
 *   3. Supabase session cookies (from Supabase Auth)
 *
 * If neither is present, redirect to /login.
 *
 * @param requestHeaders  Enriched headers including x-nonce (#543). When provided,
 *                        NextResponse.next() forwards them to the route handler so
 *                        server components can read the nonce via headers().get('x-nonce').
 */
async function requireAppAuth(request: NextRequest, requestHeaders?: Headers): Promise<NextResponse> {
    const { pathname } = request.nextUrl;

    // Strategy 1: Check opaque backend session cookie. The backend remains the
    // source of truth for validity and authorization on every proxied API call;
    // this middleware only prevents a logged-in browser from bouncing back to
    // /login because the session is opaque to the edge runtime.
    const opaqueSession = request.cookies.get('__Host-regengine_session')?.value;
    if (opaqueSession) {
        return NextResponse.next({ request: { headers: requestHeaders ?? request.headers } });
    }

    // Strategy 2: Check legacy custom RegEngine JWT cookie
    const reToken = request.cookies.get('re_access_token')?.value;
    if (reToken) {
        const payload = await verifyRegEngineToken(reToken);
        if (payload) {
            // Reject suspended/archived tenants — the tenant_status claim is
            // set at token creation and checked here to prevent suspended
            // tenants from accessing the app. Since JWTs are short-lived
            // (60 min default), the worst-case delay is one token lifetime.
            const tenantStatus = payload.tenant_status as string | undefined;
            if (tenantStatus && tenantStatus !== 'active' && tenantStatus !== 'trial') {
                if (process.env.NODE_ENV !== 'production') {
                    console.warn(`[middleware] Tenant status "${tenantStatus}" — blocking access`);
                }
                const url = request.nextUrl.clone();
                url.pathname = '/login';
                url.searchParams.set('error', 'tenant_suspended');
                return NextResponse.redirect(url);
            }

            // #1180 Sysadmin check on the JWT path — read the claim directly
            // instead of a DB query. Backend embeds is_sysadmin into the
            // custom JWT at mint time (see services/admin auth). When the
            // claim is absent (older tokens pre-rollout), fall through to
            // the Supabase path which has its own check.
            if (pathname.startsWith('/sysadmin')) {
                const isSysadminClaim = payload.is_sysadmin === true;
                if (!isSysadminClaim) {
                    return NextResponse.redirect(new URL('/dashboard', request.url));
                }
            }

            // #538 Cross-validate: require Supabase session alongside the custom JWT.
            // Both auth systems must be live. A missing Supabase cookie while a valid
            // custom JWT exists indicates a desync — e.g. the user signed out on
            // another tab via supabase.auth.signOut() which clears Supabase cookies
            // but leaves the HTTP-only re_access_token in place.
            // Re-authentication resyncs both systems.
            // Uses a local cookie name check (no network call) to keep Edge latency low.
            const isEmailCodeSession = payload.auth_method === 'email_code';
            if (!isEmailCodeSession && !hasSomeSupabaseCookie(request)) {
                if (process.env.NODE_ENV !== 'production') {
                    console.warn('[middleware] Custom JWT valid but Supabase session absent — forcing re-auth');
                }
                const url = request.nextUrl.clone();
                url.pathname = '/login';
                url.searchParams.set('next', pathname);
                url.searchParams.set('error', 'session_expired');
                return NextResponse.redirect(url);
            }

            // Forward enriched request headers (including x-nonce) to the route handler
            return NextResponse.next({ request: { headers: requestHeaders ?? request.headers } });
        }
        // Token exists but verification failed (expired or invalid signature).
        // Do NOT fall back to cookie presence — an expired JWT must trigger re-auth.
        // This prevents a compromised or expired token from being silently bypassed.
        if (process.env.NODE_ENV !== 'production') {
            console.warn('[middleware] JWT verification failed — redirecting to login');
        }
        const url = request.nextUrl.clone();
        url.pathname = '/login';
        url.searchParams.set('next', pathname);
        url.searchParams.set('error', 'session_expired');
        return NextResponse.redirect(url);
    }

    // Strategy 3: Check Supabase session
    const { user, response: supabaseResponse } = await checkSupabaseSession(request);
    if (user) {
        // Reading the user may have refreshed the session. Whatever this gate
        // answers, redirects included, has to carry the new auth cookies, or
        // the browser keeps tokens that have already been exchanged.
        const withSessionCookies = (response: NextResponse): NextResponse => {
            supabaseResponse.cookies.getAll().forEach((cookie) => response.cookies.set(cookie));
            return response;
        };

        // Access decisions here read app_metadata, which only the service role
        // can write. user_metadata is editable by the signed-in user, so
        // nothing in this gate may read it.
        const supabaseUser = user as {
            id: string;
            app_metadata?: { tenant_id?: unknown; is_sysadmin?: unknown };
        };
        const tenantId = supabaseUser.app_metadata?.tenant_id;

        // #538 Check tenant status on the Supabase path — mirrors the JWT path
        // check. The status is read from the Supabase tenants table (and
        // cached) rather than taken from a claim. Without a tenant_id claim
        // there is no tenant to check here.
        if (typeof tenantId === 'string' && tenantId) {
            const cacheKey = `${supabaseUser.id}:${tenantId}`;
            let tenantStatus = getTenantStatusCached(cacheKey);
            if (tenantStatus === undefined) {
                // Cache miss — query the tenants table as the signed-in user
                const supabase = createServerClient(
                    process.env.NEXT_PUBLIC_SUPABASE_URL!,
                    process.env.NEXT_PUBLIC_SUPABASE_ANON_KEY!,
                    {
                        cookies: {
                            getAll() { return request.cookies.getAll(); },
                            setAll() { /* read-only for this check */ },
                        },
                    }
                );
                const { data: tenantRow, error } = await supabase
                    .from('tenants')
                    .select('status')
                    .eq('id', tenantId)
                    .maybeSingle();
                if (error || !tenantRow?.status) {
                    // Fail closed whenever the status cannot be confirmed: the
                    // query failed, or it returned no row. Row-level security
                    // shows a user only the tenants they are a member of and
                    // hides the rest without an error. Not cached, so the next
                    // request reads again.
                    if (process.env.NODE_ENV !== 'production') {
                        console.warn(`[middleware] tenant status unavailable for ${tenantId}: ${error?.message ?? 'no visible row'}`);
                    }
                    const url = request.nextUrl.clone();
                    url.pathname = '/login';
                    url.searchParams.set('error', 'tenant_status_unavailable');
                    return withSessionCookies(NextResponse.redirect(url));
                }
                tenantStatus = tenantRow.status as string;
                setTenantStatusCached(cacheKey, tenantStatus);
            }

            if (tenantStatus !== 'active' && tenantStatus !== 'trial') {
                if (process.env.NODE_ENV !== 'production') {
                    console.warn(`[middleware] Supabase path: Tenant status "${tenantStatus}" — blocking access`);
                }
                const url = request.nextUrl.clone();
                url.pathname = '/login';
                url.searchParams.set('error', 'tenant_suspended');
                return withSessionCookies(NextResponse.redirect(url));
            }
        }

        // Sysadmin check for /sysadmin routes. There is no table to fall back
        // on: developer_profiles has no sysadmin column, and its update policy
        // lets users write their own row.
        if (pathname.startsWith('/sysadmin') && supabaseUser.app_metadata?.is_sysadmin !== true) {
            return withSessionCookies(NextResponse.redirect(new URL('/dashboard', request.url)));
        }
        // Forward enriched request headers (including x-nonce) to the route handler
        // on a new NextResponse.next(): writing request headers onto the Supabase
        // response does not make headers().get('x-nonce') visible.
        return withSessionCookies(NextResponse.next({ request: { headers: requestHeaders ?? request.headers } }));
    }

    // Neither auth method succeeded — redirect to login
    const url = request.nextUrl.clone();
    url.pathname = '/login';
    url.searchParams.set('next', pathname);

    // Signal the reason so the login page can display a contextual message.
    // Only show "session expired" when a token actually existed but failed verification.
    // First-time visitors (no token) see a clean login form with no error.
    if (reToken) {
        url.searchParams.set('error', 'session_expired');
    }
    // auth_config errors are logged server-side, not shown to visitors.

    return NextResponse.redirect(url);
}

function shouldUpgradeInsecureRequests(request: NextRequest): boolean {
    const forwardedProto = request.headers.get('x-forwarded-proto')?.toLowerCase();
    const isHttps = request.nextUrl.protocol === 'https:' || forwardedProto === 'https';
    const hostname = request.nextUrl.hostname.toLowerCase();
    const isLocalHost =
        hostname === 'localhost' ||
        hostname === '127.0.0.1' ||
        hostname === '::1' ||
        hostname.endsWith('.local');

    return process.env.NODE_ENV === 'production' && isHttps && !isLocalHost;
}

// One or more backslashes at the end of a path, raw or percent-encoded.
// Over-escaped links and crawlers request paths like `/pricing%5C%5C%5C`;
// Next.js looks for a page module with that name, throws MODULE_NOT_FOUND,
// and answers 500 instead of serving the page.
//
// Scans backward from the end instead of using a regex: this runs before auth
// on every read, and an unanchored `(?:%5C|\\)+$` is quadratic on a long run of
// `%5C` that does not reach the end of the path.
/** The path with trailing backslashes removed, or null when there are none. */
export function stripTrailingBackslashes(pathname: string): string | null {
    let end = pathname.length;
    for (;;) {
        if (end >= 1 && pathname[end - 1] === '\\') {
            end -= 1;
        } else if (end >= 3 && pathname.slice(end - 3, end).toUpperCase() === '%5C') {
            end -= 3;
        } else {
            break;
        }
    }
    if (end === pathname.length) return null;
    return pathname.slice(0, end) || '/';
}

// Paths whose last segment can be data rather than a page name. A traceability
// lot code or serial must reach its handler exactly as sent:
// `/api/v1/fda/trace/LOT%5C` redirected to `/api/v1/fda/trace/LOT` would answer
// for a different lot. `/01/...` is the GS1 Digital Link page, which carries a
// lot and serial in the path.
function pathCarriesIdentifiers(pathname: string): boolean {
    // Next.js rewrites match case-insensitively, so `/API/...` reaches the same handler.
    const lower = pathname.toLowerCase();
    return lower.startsWith('/api/') || lower.startsWith('/01/');
}

function isReleaseDisabledApiSurface(pathname: string): boolean {
    const isGraphSurface = pathname === '/api/graph' || pathname.startsWith('/api/graph/');
    return (
        isGraphSurface &&
        (process.env.NODE_ENV === 'production' || process.env.REGENGINE_ENABLE_GRAPH_PROXY !== '1')
    );
}

export async function proxy(request: NextRequest) {
    const { pathname } = request.nextUrl;

    // -----------------------------------------------------------------------
    // Per-request nonce for enforced Content-Security-Policy (#543)
    // The nonce is injected into request headers so server components can
    // read it via `headers().get('x-nonce')` and attach it to inline scripts.
    // CSP is enforced (not report-only). Local dev keeps unsafe-eval only for
    // Next.js tooling; production stays nonce-only.
    // -----------------------------------------------------------------------
    const nonce = Buffer.from(crypto.randomUUID()).toString('base64');
    const csp = buildCsp(nonce, {
        allowDevUnsafeEval: process.env.NODE_ENV === 'development',
        allowDevUnsafeInline: process.env.NODE_ENV === 'development',
        upgradeInsecureRequests: shouldUpgradeInsecureRequests(request),
    });

    // Clone request headers and inject the nonce so server components can use it
    const requestHeaders = new Headers(request.headers);
    requestHeaders.set('x-nonce', nonce);
    // #2821 Next.js derives the nonce for its OWN bootstrap/chunk <script> tags
    // exclusively from the INCOMING REQUEST's content-security-policy header —
    // see getScriptNonceFromHeader() in next/dist/server/app-render/app-render.js,
    // which parses script-src/default-src out of that string. There is no
    // `x-nonce` convention inside the framework; `x-nonce` above is purely our
    // own channel for layout.tsx / providers.tsx. Without the CSP on the
    // request, the framework emits un-nonced script tags, and because
    // buildCsp() includes 'strict-dynamic' (which makes CSP3 browsers ignore
    // 'self' for scripts) every /_next/static/chunks/*.js is refused and no
    // page hydrates. Setting it here is what makes hydration work in prod.
    requestHeaders.set('Content-Security-Policy', csp);

    // Helper: attach the enforced CSP to any response before returning.
    // Applied to ALL responses (redirects, 4xx, page responses) so the
    // browser CSP state is updated regardless of which code path fires.
    const withCsp = (res: NextResponse): NextResponse => {
        res.headers.set('Content-Security-Policy', csp);
        return res;
    };

    // Release-disabled surfaces must be indistinguishable from absent routes.
    // Resolve this before CSRF so writes cannot reveal that a disabled handler
    // exists by returning a middleware-generated 403 instead of exact 404.
    if (isReleaseDisabledApiSurface(pathname)) {
        return withCsp(new NextResponse(null, { status: 404 }));
    }

    // Send `/pricing\` (and `/pricing%5C%5C%5C`) to `/pricing` instead of
    // letting the page lookup fail with a 500. Reads only: a redirected write
    // would be replayed somewhere the caller did not ask for.
    if (
        (request.method === 'GET' || request.method === 'HEAD') &&
        !pathCarriesIdentifiers(pathname)
    ) {
        const cleanPath = stripTrailingBackslashes(pathname);
        if (cleanPath !== null) {
            const target = request.nextUrl.clone();
            target.pathname = cleanPath;
            return withCsp(NextResponse.redirect(target, 308));
        }
    }

    // -----------------------------------------------------------------------
    // CSRF protection for mutating API requests (double-submit cookie check)
    // -----------------------------------------------------------------------
    const csrfProtectedRequest =
        pathname.startsWith('/api/') &&
        CSRF_PROTECTED_METHODS.has(request.method) &&
        !isCsrfExempt(pathname, request.method) &&
        // #537 Bearer tokens only bypass CSRF for non-browser API clients (curl, SDKs, server-to-server).
        // Browser requests ALWAYS include an Origin or Referer header. If either is present alongside
        // a Bearer token, the request is from a browser — CSRF protection still applies.
        // This closes the attack vector where stolen Bearer tokens in browser JS bypass CSRF.
        !(
            request.headers.get('authorization')?.startsWith('Bearer ') &&
            !request.headers.get('origin') &&
            !request.headers.get('referer')
        );

    // Public contact and the supplier portal have no CSRF cookie, but must
    // still pass the origin check.
    const sameOriginRequired = csrfProtectedRequest || isSameOriginOnlyMutation(pathname, request.method);
    if (sameOriginRequired) {
        const sourceUrl = request.headers.get('origin') || request.headers.get('referer');
        let sourceOrigin: string | null = null;
        try {
            sourceOrigin = sourceUrl ? new URL(sourceUrl).origin : null;
        } catch {
            sourceOrigin = null;
        }
        if (sourceOrigin !== request.nextUrl.origin) {
            return withCsp(NextResponse.json(
                { error: 'Cross-origin mutation rejected' },
                { status: 403 },
            ));
        }
    }

    if (csrfProtectedRequest) {
        const headerToken = request.headers.get(CSRF_HEADER);
        const sigCookie = request.cookies.get(CSRF_SIG_COOKIE)?.value;

        if (!headerToken || !sigCookie) {
            return withCsp(NextResponse.json(
                { error: 'Missing CSRF token' },
                { status: 403 },
            ));
        }

        const valid = await verifyCsrfToken(headerToken, sigCookie);
        if (!valid) {
            return withCsp(NextResponse.json(
                { error: 'Invalid CSRF token' },
                { status: 403 },
            ));
        }
    }

    // -----------------------------------------------------------------------
    // PUBLIC: /developers — API showcase page for prospective customers.
    // Bypasses all auth checks; CSP headers are still applied.
    // -----------------------------------------------------------------------
    if (pathname.startsWith('/developers')) {
        return withCsp(NextResponse.next({ request: { headers: requestHeaders } }));
    }

    // -----------------------------------------------------------------------
    // PUBLIC: /onboarding/bulk-upload — CSV template download page.
    // Allows signed-out visitors to view the page and download the CSV
    // template. Server-side validate and commit operations remain behind auth.
    // Exact match only — does not open /onboarding or /onboarding/setup.
    // -----------------------------------------------------------------------
    if (pathname === '/onboarding/bulk-upload') {
        return withCsp(NextResponse.next({ request: { headers: requestHeaders } }));
    }

    // Authenticated app routes — server-side session check
    if (isAuthenticatedAppRoute(pathname)) {
        return withCsp(await requireAppAuth(request, requestHeaders));
    }

    // Developer portal: /developer/portal and every sub-path need a session.
    // /docs and /developers stay public for developer evaluation.
    // #2886 GATED_DEV_ROUTES carries the real page path, so isGatedRoute()
    // covers the portal landing page and its sub-paths (e.g. /keys).
    if (isGatedRoute(pathname)) {
        return withCsp(await requireAppAuth(request, requestHeaders));
    }

    // Block non-FSMA verticals
    const verticalMatch = pathname.match(/^\/verticals\/([^/]+)/);
    if (verticalMatch && !ALLOWED_VERTICALS.includes(verticalMatch[1])) {
        return withCsp(NextResponse.redirect(new URL('/', request.url)));
    }

    // All /docs/* routes are public — no redirect needed.
    // Pass enriched request headers (including x-nonce) to the route handler.
    return withCsp(NextResponse.next({ request: { headers: requestHeaders } }));
}

export const config = {
    matcher: ['/((?!_next/static|_next/image|favicon.ico).*)'],
};
