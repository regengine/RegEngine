/**
 * Access gates on the Supabase auth path in proxy.ts: tenant suspension and
 * /sysadmin.
 *
 * Three rules are pinned here.
 *
 *   1. Neither decision may read `user_metadata`. The signed-in user can edit
 *      it, so only `app_metadata` (service role) and server-side reads count.
 *   2. The suspension gate fails CLOSED. A failed read, and a read that comes
 *      back with no row (row-level security hides tenants the caller is not a
 *      member of, without raising an error), both redirect to
 *      /login?error=tenant_status_unavailable, and neither result is cached.
 *   3. Auth cookies refreshed while the user is read go out on whatever the
 *      gate answers, redirects included.
 *
 * Only @supabase/ssr is mocked. Strategy 1 (opaque session cookie) and
 * Strategy 2 (re_access_token JWT) are skipped simply by not setting those
 * cookies, so the request falls through to the Supabase path.
 */

import { afterEach, beforeEach, describe, it, expect, vi } from 'vitest';
import { NextRequest } from 'next/server';
import { createServerClient } from '@supabase/ssr';

vi.mock('@supabase/ssr', () => ({
    createServerClient: vi.fn(),
}));

const ORIGINAL_URL = process.env.NEXT_PUBLIC_SUPABASE_URL;
const ORIGINAL_KEY = process.env.NEXT_PUBLIC_SUPABASE_ANON_KEY;

interface MockUser {
    id: string;
    app_metadata?: Record<string, unknown>;
    user_metadata?: Record<string, unknown>;
}

interface QueryResult {
    data: unknown;
    error: unknown;
}

const MEMBER: MockUser = { id: 'user-1', app_metadata: { tenant_id: 'tenant-123' } };
const ACTIVE: QueryResult = { data: { status: 'active' }, error: null };
const SUSPENDED: QueryResult = { data: { status: 'suspended' }, error: null };
const NO_ROW: QueryResult = { data: null, error: null };

// Who is signed in, and what `.from('tenants')...maybeSingle()` resolves to for
// them. Tests change these between requests.
let signedIn: MockUser = MEMBER;
let tenantResult: QueryResult = ACTIVE;
let queries: { table: string; value: unknown }[] = [];

// When set, reading the user also refreshes the session, as the real client does
// for an expired access token: it hands the new cookies to its cookie adapter.
const REFRESHED = { name: 'sb-example-auth-token', value: 'refreshed-session', options: { path: '/', maxAge: 3600 } };
let sessionRefreshes = false;

interface CookieAdapter {
    setAll(cookies: (typeof REFRESHED)[]): void;
}

function scenario(user: MockUser, tenant: QueryResult = ACTIVE) {
    signedIn = user;
    tenantResult = tenant;
}

/** One module instance, so its caches survive across the requests made with it. */
async function loadProxy() {
    // Import fresh so a cache filled by an earlier test cannot leak into this one.
    vi.resetModules();
    const { proxy } = await import('@/proxy');
    return (path = '/dashboard') => proxy(new NextRequest(new URL(`http://localhost${path}`)));
}

async function runRequest(path?: string) {
    const send = await loadProxy();
    return send(path);
}

const location = (res: Response) => res.headers.get('location') ?? '';

beforeEach(() => {
    // Must be set before the module under test reads it (via dynamic import).
    process.env.NEXT_PUBLIC_SUPABASE_URL = 'https://example.supabase.co';
    process.env.NEXT_PUBLIC_SUPABASE_ANON_KEY = 'anon-key';
    queries = [];
    sessionRefreshes = false;
    scenario(MEMBER);
    vi.mocked(createServerClient).mockImplementation(((...args: unknown[]) => {
        const { cookies } = args[2] as { cookies: CookieAdapter };
        return {
            auth: {
                getUser: async () => {
                    if (sessionRefreshes) cookies.setAll([REFRESHED]);
                    return { data: { user: signedIn }, error: null };
                },
            },
            from: (table: string) => ({
                select: () => ({
                    eq: (_column: string, value: unknown) => ({
                        maybeSingle: async () => {
                            queries.push({ table, value });
                            return table === 'tenants'
                                ? tenantResult
                                : { data: null, error: { message: `unexpected table ${table}` } };
                        },
                    }),
                }),
            }),
        };
    }) as unknown as typeof createServerClient);
});

afterEach(() => {
    vi.restoreAllMocks();
    process.env.NEXT_PUBLIC_SUPABASE_URL = ORIGINAL_URL;
    process.env.NEXT_PUBLIC_SUPABASE_ANON_KEY = ORIGINAL_KEY;
});

describe('proxy tenant-suspension gate (Supabase path)', () => {
    it('fails CLOSED when the tenant-status query errors', async () => {
        scenario(MEMBER, { data: null, error: { message: 'permission denied' } });
        const res = await runRequest();
        expect(res.status).toBe(307);
        expect(location(res)).toContain('/login');
        expect(location(res)).toContain('error=tenant_status_unavailable');
    });

    it('fails CLOSED when the tenant row is not visible to this user', async () => {
        scenario(MEMBER, NO_ROW);
        const res = await runRequest();
        expect(res.status).toBe(307);
        expect(location(res)).toContain('error=tenant_status_unavailable');
    });

    it('blocks a non-active tenant status', async () => {
        scenario(MEMBER, SUSPENDED);
        const res = await runRequest();
        expect(res.status).toBe(307);
        expect(location(res)).toContain('error=tenant_suspended');
    });

    it('allows an active tenant through (no /login redirect)', async () => {
        const res = await runRequest();
        expect(location(res)).not.toContain('/login');
    });

    it('does not let a user-set tenant_status override the tenant row', async () => {
        scenario({ ...MEMBER, user_metadata: { tenant_status: 'active' } }, SUSPENDED);
        const res = await runRequest();
        expect(location(res)).toContain('error=tenant_suspended');
    });

    it('does not let a user-set tenant_id steer the lookup', async () => {
        scenario({ ...MEMBER, user_metadata: { tenant_id: 'tenant-picked-by-user' } });
        await runRequest();
        expect(queries).toEqual([{ table: 'tenants', value: 'tenant-123' }]);
    });

    it('makes no tenant decision from claims that exist only in user_metadata', async () => {
        scenario(
            { id: 'user-1', user_metadata: { tenant_id: 'tenant-123', tenant_status: 'suspended' } },
            SUSPENDED,
        );
        const res = await runRequest();
        expect(queries).toEqual([]);
        expect(location(res)).not.toContain('/login');
    });

    it('reads again after a hidden row instead of caching it', async () => {
        const send = await loadProxy();
        scenario(MEMBER, NO_ROW);
        expect(location(await send())).toContain('error=tenant_status_unavailable');
        scenario(MEMBER, ACTIVE);
        expect(location(await send())).not.toContain('/login');
        expect(queries).toHaveLength(2);
    });

    it('does not serve one user the status that another user could read', async () => {
        const send = await loadProxy();
        expect(location(await send())).not.toContain('/login');
        scenario({ ...MEMBER, id: 'user-2' }, NO_ROW);
        expect(location(await send())).toContain('error=tenant_status_unavailable');
        expect(queries).toHaveLength(2);
    });

    it('caches a status it could read for the same user', async () => {
        const send = await loadProxy();
        await send();
        await send();
        expect(queries).toHaveLength(1);
    });
});

describe('proxy /sysadmin gate (Supabase path)', () => {
    it('does not let a user-set is_sysadmin claim open /sysadmin', async () => {
        scenario({ id: 'user-1', user_metadata: { is_sysadmin: true } });
        const res = await runRequest('/sysadmin');
        expect(res.status).toBe(307);
        expect(new URL(location(res)).pathname).toBe('/dashboard');
    });

    it('opens /sysadmin for a claim that only the service role can set', async () => {
        scenario({ id: 'user-1', app_metadata: { is_sysadmin: true } });
        const res = await runRequest('/sysadmin');
        expect(res.status).toBe(200);
        expect(location(res)).toBe('');
    });

    it('requires the claim to be the boolean true', async () => {
        scenario({ id: 'user-1', app_metadata: { is_sysadmin: 'true' } });
        const res = await runRequest('/sysadmin');
        expect(new URL(location(res)).pathname).toBe('/dashboard');
    });

    it('has no table fallback: developer_profiles has no sysadmin column', async () => {
        scenario({ id: 'user-1' });
        const res = await runRequest('/sysadmin');
        expect(new URL(location(res)).pathname).toBe('/dashboard');
        expect(queries).toEqual([]);
    });
});

describe('proxy refreshed auth cookies (Supabase path)', () => {
    it.each([
        { answer: 'letting the request through', tenant: ACTIVE, path: '/dashboard', status: 200, target: '' },
        { answer: 'blocking a suspended tenant', tenant: SUSPENDED, path: '/dashboard', status: 307, target: 'error=tenant_suspended' },
        { answer: 'failing closed on a hidden tenant', tenant: NO_ROW, path: '/dashboard', status: 307, target: 'error=tenant_status_unavailable' },
        { answer: 'turning a non-sysadmin away', tenant: ACTIVE, path: '/sysadmin', status: 307, target: '/dashboard' },
    ])('sends them when $answer', async ({ tenant, path, status, target }) => {
        scenario(MEMBER, tenant);
        sessionRefreshes = true;
        const res = await runRequest(path);
        expect(res.status).toBe(status);
        expect(location(res)).toContain(target);
        expect(res.cookies.get(REFRESHED.name)).toMatchObject({ value: REFRESHED.value, ...REFRESHED.options });
    });
});
