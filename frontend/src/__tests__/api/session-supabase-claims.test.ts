/**
 * GET /api/session on a Supabase session. The fields it reads from the Supabase
 * user feed the /sysadmin page check, the sidebar and role-gated controls, so
 * access fields are read only from `app_metadata` (service role).
 * `user_metadata` is editable by the signed-in user and must change none of
 * them. A stored profile cookie takes precedence over this profile in the
 * route and is not covered here.
 */
import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest';
import { createServerClient } from '@supabase/ssr';
import type { NextRequest } from 'next/server';
import { GET } from '@/app/api/session/route';

vi.mock('@supabase/ssr', () => ({
    createServerClient: vi.fn(),
}));

function signInAs(user: {
    app_metadata?: Record<string, unknown>;
    user_metadata?: Record<string, unknown>;
}) {
    vi.mocked(createServerClient).mockReturnValue({
        auth: {
            getUser: async () => ({
                data: { user: { id: 'user-1', email: 'user@example.com', ...user } },
                error: null,
            }),
        },
    } as unknown as ReturnType<typeof createServerClient>);
}

function supabaseSessionRequest(): NextRequest {
    const cookies: Record<string, string> = { 'sb-example-auth-token': 'session' };
    return {
        method: 'GET',
        headers: new Headers(),
        nextUrl: new URL('http://localhost/api/session'),
        cookies: {
            getAll: () => Object.entries(cookies).map(([name, value]) => ({ name, value })),
            get: (name: string) =>
                cookies[name] !== undefined ? { name, value: cookies[name] } : undefined,
        },
    } as unknown as NextRequest;
}

const USER_SET = {
    tenant_id: 'tenant-picked-by-user',
    is_sysadmin: true,
    role_name: 'owner',
    role: 'owner',
    permissions: ['review.decide'],
    status: 'chosen-by-user',
};

describe('GET /api/session Supabase claims', () => {
    beforeEach(() => {
        vi.stubEnv('NEXT_PUBLIC_SUPABASE_URL', 'https://example.supabase.co');
        vi.stubEnv('NEXT_PUBLIC_SUPABASE_ANON_KEY', 'anon-key');
        vi.stubEnv('CSRF_SECRET', 'test-secret-for-session-claims');
    });

    afterEach(() => {
        vi.unstubAllEnvs();
        vi.restoreAllMocks();
    });

    it('takes no access field from user_metadata', async () => {
        signInAs({ user_metadata: USER_SET });

        const body = await (await GET(supabaseSessionRequest())).json();

        expect(body.authenticated).toBe(true);
        expect(body.tenant_id).toBeNull();
        expect(body.user.is_sysadmin).toBe(false);
        expect(body.user.role_name).toBeUndefined();
        expect(body.user.permissions).toEqual([]);
        expect(body.user.status).toBe('active');
    });

    it('returns the access fields held in app_metadata', async () => {
        signInAs({
            user_metadata: USER_SET,
            app_metadata: {
                tenant_id: 'tenant-123',
                is_sysadmin: true,
                role_name: 'viewer',
                permissions: ['review.read'],
            },
        });

        const body = await (await GET(supabaseSessionRequest())).json();

        expect(body.tenant_id).toBe('tenant-123');
        expect(body.user.is_sysadmin).toBe(true);
        expect(body.user.role_name).toBe('viewer');
        expect(body.user.permissions).toEqual(['review.read']);
    });

    it('requires is_sysadmin to be the boolean true', async () => {
        signInAs({ app_metadata: { is_sysadmin: 'false' } });

        const body = await (await GET(supabaseSessionRequest())).json();

        expect(body.user.is_sysadmin).toBe(false);
    });
});
