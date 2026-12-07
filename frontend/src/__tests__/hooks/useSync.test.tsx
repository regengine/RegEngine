import { beforeEach, describe, expect, it, vi } from 'vitest';
import { act, renderHook, waitFor } from '@testing-library/react';

const fetchWithCsrfMock = vi.hoisted(() => vi.fn());
const mockUseAuth = vi.hoisted(() => vi.fn());
const mockToast = vi.hoisted(() => vi.fn());
const mockMutateAsync = vi.hoisted(() => vi.fn());
const dbMocks = vi.hoisted(() => ({
    markScanSynced: vi.fn(),
    markPhotoSynced: vi.fn(),
    markScanSyncFailed: vi.fn(),
    markPhotoSyncFailed: vi.fn(),
    getPendingUploads: vi.fn(),
    cleanupOfflineRecords: vi.fn(),
}));

vi.mock('@/lib/fetch-with-csrf', () => ({
    fetchWithCsrf: (...args: any[]) => fetchWithCsrfMock(...args),
}));

vi.mock('@/lib/auth-context', () => ({
    useAuth: () => mockUseAuth(),
}));

vi.mock('@/components/ui/use-toast', () => ({
    useToast: () => ({ toast: mockToast }),
}));

vi.mock('@/hooks/use-api', () => ({
    useIngestFile: () => ({
        mutateAsync: (...args: any[]) => mockMutateAsync(...args),
    }),
}));

vi.mock('@/lib/db', () => ({
    markScanSynced: (...args: any[]) => dbMocks.markScanSynced(...args),
    markPhotoSynced: (...args: any[]) => dbMocks.markPhotoSynced(...args),
    markScanSyncFailed: (...args: any[]) => dbMocks.markScanSyncFailed(...args),
    markPhotoSyncFailed: (...args: any[]) => dbMocks.markPhotoSyncFailed(...args),
    getPendingUploads: (...args: any[]) => dbMocks.getPendingUploads(...args),
    cleanupOfflineRecords: (...args: any[]) => dbMocks.cleanupOfflineRecords(...args),
    // Mirror of the real scanIdempotencyKey contract: stored key wins,
    // otherwise a stable key derived from the record identity.
    scanIdempotencyKey: (scan: { id?: number; timestamp: number; idempotencyKey?: string }) =>
        scan.idempotencyKey ?? `offline-scan-${scan.id ?? 'local'}-${scan.timestamp}`,
}));

vi.mock('@/lib/api-config', () => ({
    getServiceURL: () => '/api/ingestion',
}));

import { useSync } from '@/hooks/use-sync';

function setOnlineState(isOnline: boolean) {
    Object.defineProperty(window.navigator, 'onLine', {
        configurable: true,
        value: isOnline,
    });
}

describe('useSync', () => {
    beforeEach(() => {
        vi.clearAllMocks();
        setOnlineState(false);
        mockUseAuth.mockReturnValue({
            isAuthenticated: true,
            tenantId: 'tenant-123',
            user: { id: 'user-123' },
        });
        dbMocks.cleanupOfflineRecords.mockResolvedValue(undefined);
        dbMocks.markScanSynced.mockResolvedValue(undefined);
        dbMocks.markPhotoSynced.mockResolvedValue(undefined);
        dbMocks.markScanSyncFailed.mockResolvedValue(undefined);
        dbMocks.markPhotoSyncFailed.mockResolvedValue(undefined);
        dbMocks.getPendingUploads.mockResolvedValue({
            scans: [],
            photos: [],
        });
        fetchWithCsrfMock.mockResolvedValue({
            ok: true,
        });
        mockMutateAsync.mockResolvedValue({ job_id: 'job-123' });
    });

    it('replays pending scans through the cookie-backed ingest proxy without browser auth headers', async () => {
        const timestamp = 1_700_000_000_000;
        dbMocks.getPendingUploads.mockResolvedValue({
            scans: [
                {
                    id: 1,
                    tenantId: 'tenant-123',
                    ownerId: 'user-123',
                    payload: JSON.stringify({
                        source: 'mobile_scanner_pwa',
                        tenant_id: 'tenant-123',
                        events: [{ cte_type: 'receiving', traceability_lot_code: 'LOT-123' }],
                    }),
                    timestamp,
                    cteType: 'receiving',
                    content: 'LOT-123',
                },
            ],
            photos: [],
        });

        const { result } = renderHook(() => useSync());

        setOnlineState(true);
        await act(async () => {
            await result.current.manualSync();
        });

        await waitFor(() => expect(fetchWithCsrfMock).toHaveBeenCalledTimes(1));

        const [url, init] = fetchWithCsrfMock.mock.calls[0] as [string, RequestInit];
        const headers = new Headers(init?.headers);
        expect(url).toBe('/api/ingestion/api/v1/webhooks/ingest');
        expect(init?.method).toBe('POST');
        expect(init?.credentials).toBe('include');
        expect(headers.get('Content-Type')).toBe('application/json');
        expect(headers.get('X-RegEngine-API-Key')).toBeNull();
        expect(headers.get('X-Tenant-ID')).toBeNull();
        // Legacy record with no stored key gets a stable derived key.
        expect(headers.get('Idempotency-Key')).toBe(`offline-scan-1-${timestamp}`);
    });

    it('reuses the stored idempotency key so replays deduplicate against the live attempt', async () => {
        dbMocks.getPendingUploads.mockResolvedValue({
            scans: [
                {
                    id: 2,
                    tenantId: 'tenant-123',
                    ownerId: 'user-123',
                    payload: JSON.stringify({
                        source: 'mobile_scanner_pwa',
                        tenant_id: 'tenant-123',
                        events: [{ cte_type: 'shipping', traceability_lot_code: 'LOT-999' }],
                    }),
                    timestamp: 1_700_000_000_001,
                    cteType: 'shipping',
                    content: 'LOT-999',
                    idempotencyKey: 'scan-key-from-capture',
                },
            ],
            photos: [],
        });

        const { result } = renderHook(() => useSync());

        setOnlineState(true);
        await act(async () => {
            await result.current.manualSync();
        });

        await waitFor(() => expect(fetchWithCsrfMock).toHaveBeenCalledTimes(1));

        const [, init] = fetchWithCsrfMock.mock.calls[0] as [string, RequestInit];
        expect(new Headers(init?.headers).get('Idempotency-Key')).toBe('scan-key-from-capture');
        expect(dbMocks.markScanSynced).toHaveBeenCalledWith(2);
    });

    it('quarantines legacy raw-only scans instead of inventing ownership and event data', async () => {
        const timestamp = 1_700_000_000_002;
        dbMocks.getPendingUploads.mockResolvedValue({
            scans: [
                {
                    id: 3,
                    timestamp,
                    cteType: 'receiving',
                    content: 'RAW-123',
                },
            ],
            photos: [],
        });

        const { result } = renderHook(() => useSync());

        setOnlineState(true);
        await act(async () => {
            await result.current.manualSync();
        });

        expect(fetchWithCsrfMock).not.toHaveBeenCalled();
        expect(dbMocks.markScanSyncFailed).not.toHaveBeenCalled();
        expect(dbMocks.markScanSynced).not.toHaveBeenCalled();
        expect(mockToast).toHaveBeenLastCalledWith(expect.objectContaining({
            title: 'Offline Data Retained',
            description: expect.stringContaining('ownership or replayable evidence'),
        }));
    });

    it('retains photos rather than submitting JPEG bytes to CSV intake', async () => {
        dbMocks.getPendingUploads.mockResolvedValue({
            scans: [],
            photos: [
                {
                    id: 7,
                    blob: new Blob(['fake-photo'], { type: 'image/jpeg' }),
                    timestamp: Date.now(),
                },
            ],
        });

        const { result } = renderHook(() => useSync());

        setOnlineState(true);
        await act(async () => {
            await result.current.manualSync();
        });

        expect(mockMutateAsync).not.toHaveBeenCalled();
        expect(dbMocks.markPhotoSynced).not.toHaveBeenCalled();
        expect(dbMocks.markPhotoSyncFailed).not.toHaveBeenCalled();
        expect(mockToast).toHaveBeenLastCalledWith(expect.objectContaining({
            title: 'Offline Data Retained',
            description: expect.stringContaining('automatic photo sync is unavailable'),
            variant: 'default',
        }));
    });

    it('quarantines a previous tenant scan instead of replaying it under the new session', async () => {
        dbMocks.getPendingUploads.mockResolvedValue({
            scans: [
                {
                    id: 3,
                    payload: JSON.stringify({
                        source: 'mobile_scanner_pwa',
                        tenant_id: 'tenant-a',
                        events: [{ cte_type: 'receiving', traceability_lot_code: 'LOT-A' }],
                    }),
                    timestamp: Date.now(),
                    cteType: 'receiving',
                    content: 'LOT-A',
                },
            ],
            photos: [],
        });
        mockUseAuth.mockReturnValue({ isAuthenticated: true, tenantId: 'tenant-b', user: { id: 'user-b' } });

        const { result } = renderHook(() => useSync());
        setOnlineState(true);
        await act(async () => {
            await result.current.manualSync();
        });

        expect(fetchWithCsrfMock).not.toHaveBeenCalled();
        expect(dbMocks.markScanSyncFailed).not.toHaveBeenCalled();
        expect(dbMocks.markScanSynced).not.toHaveBeenCalled();
    });

    it('replays a scan whose stored tenant still matches the session', async () => {
        dbMocks.getPendingUploads.mockResolvedValue({
            scans: [
                {
                    id: 4,
                    tenantId: 'tenant-123',
                    ownerId: 'user-123',
                    payload: JSON.stringify({
                        source: 'mobile_scanner_pwa',
                        tenant_id: 'tenant-123',
                        events: [{ cte_type: 'receiving', traceability_lot_code: 'LOT-1' }],
                    }),
                    timestamp: Date.now(),
                    cteType: 'receiving',
                    content: 'LOT-1',
                },
            ],
            photos: [],
        });

        const { result } = renderHook(() => useSync());
        setOnlineState(true);
        await act(async () => {
            await result.current.manualSync();
        });

        await waitFor(() => expect(fetchWithCsrfMock).toHaveBeenCalledTimes(1));
        expect(dbMocks.markScanSynced).toHaveBeenCalledWith(4);
    });

    it.each(['unmount', 'account-switch'])('cancels deferred replay on %s', async (change) => {
        let resolveUploads!: (value: unknown) => void;
        dbMocks.getPendingUploads.mockReturnValue(new Promise(resolve => { resolveUploads = resolve; }));
        const hook = renderHook(() => useSync());
        setOnlineState(true);
        let running!: Promise<void>;
        await act(async () => { running = hook.result.current.manualSync(); });
        await waitFor(() => expect(dbMocks.getPendingUploads).toHaveBeenCalledTimes(1));
        if (change === 'unmount') hook.unmount();
        else {
            mockUseAuth.mockReturnValue({
                isAuthenticated: true, tenantId: 'tenant-123', user: { id: 'different-owner' },
            });
            hook.rerender();
        }
        await act(async () => {
            resolveUploads({ scans: [{
                id: 20, tenantId: 'tenant-123', ownerId: 'user-123',
                payload: JSON.stringify({ tenant_id: 'tenant-123', events: [] }),
                timestamp: Date.now(), content: 'synthetic',
            }], photos: [] });
            await running;
        });
        expect(fetchWithCsrfMock).not.toHaveBeenCalled();
        expect(dbMocks.markScanSynced).not.toHaveBeenCalled();
    });

    it('does not sync when the user is signed out', async () => {
        mockUseAuth.mockReturnValue({
            isAuthenticated: false,
            tenantId: 'tenant-123',
        });
        setOnlineState(true);

        const { result } = renderHook(() => useSync());

        await act(async () => {
            await result.current.manualSync();
        });

        expect(fetchWithCsrfMock).not.toHaveBeenCalled();
        expect(mockMutateAsync).not.toHaveBeenCalled();
        expect(dbMocks.getPendingUploads).not.toHaveBeenCalled();
    });

    it('starts the new owner queue once an aborted read releases the busy guard', async () => {
        let resolveOldRead!: (value: unknown) => void;
        const oldRead = new Promise(resolve => { resolveOldRead = resolve; });
        dbMocks.getPendingUploads.mockReturnValueOnce(oldRead).mockResolvedValue({
            scans: [{
                id: 41, tenantId: 'tenant-123', ownerId: 'new-owner',
                payload: JSON.stringify({ tenant_id: 'tenant-123', events: [] }),
                timestamp: Date.now(), content: 'new-owner-scan',
            }], photos: [],
        });
        const hook = renderHook(() => useSync());
        setOnlineState(true);
        let running!: Promise<void>;
        await act(async () => { running = hook.result.current.manualSync(); });
        await waitFor(() => expect(dbMocks.getPendingUploads).toHaveBeenCalledTimes(1));
        mockUseAuth.mockReturnValue({
            isAuthenticated: true, tenantId: 'tenant-123', user: { id: 'new-owner' },
        });
        hook.rerender();
        await act(async () => {
            resolveOldRead({ scans: [], photos: [] });
            await running;
        });
        await waitFor(() => expect(dbMocks.markScanSynced).toHaveBeenCalledWith(41));
        expect(dbMocks.getPendingUploads).toHaveBeenCalledTimes(2);
        expect(fetchWithCsrfMock).toHaveBeenCalledTimes(1);
    });

    it('does not count quarantine or local photos as retryable failures beside a successful scan', async () => {
        const ownedScan = {
            id: 50, tenantId: 'tenant-123', ownerId: 'user-123',
            payload: JSON.stringify({ tenant_id: 'tenant-123', events: [] }),
            timestamp: Date.now(), content: 'owned',
        };
        dbMocks.getPendingUploads.mockResolvedValue({
            scans: [ownedScan, { ...ownedScan, id: 51, ownerId: 'another-owner' },
                { ...ownedScan, id: 52, tenantId: 'another-tenant' },
                { ...ownedScan, id: 53, payload: 'invalid-json' }],
            photos: [{ id: 54, timestamp: Date.now(), blob: new Blob(['local']) }],
        });
        const hook = renderHook(() => useSync());
        setOnlineState(true);
        await act(async () => { await hook.result.current.manualSync(); });
        expect(fetchWithCsrfMock).toHaveBeenCalledTimes(1);
        expect(dbMocks.markScanSynced).toHaveBeenCalledWith(50);
        expect(dbMocks.markScanSyncFailed).not.toHaveBeenCalled();
        expect(dbMocks.markPhotoSyncFailed).not.toHaveBeenCalled();
        expect(mockToast).toHaveBeenLastCalledWith(expect.objectContaining({
            title: 'Offline Data Retained', variant: 'default',
            description: expect.stringContaining('1 uploaded. 3 scans retained locally'),
        }));
    });

    it('only increments retry metadata for an attempted scan that failed', async () => {
        dbMocks.getPendingUploads.mockResolvedValue({
            scans: [{
                id: 60, tenantId: 'tenant-123', ownerId: 'user-123',
                payload: JSON.stringify({ tenant_id: 'tenant-123', events: [] }),
                timestamp: Date.now(), content: 'owned',
            }], photos: [{ id: 61, timestamp: Date.now(), blob: new Blob(['local']) }],
        });
        fetchWithCsrfMock.mockResolvedValue({ ok: false, status: 503 });
        const hook = renderHook(() => useSync());
        setOnlineState(true);
        await act(async () => { await hook.result.current.manualSync(); });
        expect(dbMocks.markScanSyncFailed).toHaveBeenCalledWith(60, expect.any(Error));
        expect(dbMocks.markPhotoSyncFailed).not.toHaveBeenCalled();
        expect(mockToast).toHaveBeenLastCalledWith(expect.objectContaining({
            title: 'Sync Partially Complete',
            description: expect.stringContaining('1 scan remain queued for retry'),
        }));
    });

    it('FE-004 does not replay a previous tenant photo after an account switch', async () => {
        // A legacy ownerless entry survives logout but must remain local.
        dbMocks.getPendingUploads.mockResolvedValue({
            scans: [],
            photos: [{
                id: 9,
                blob: new Blob(['tenant-a-label'], { type: 'image/jpeg' }),
                timestamp: Date.now(),
            }],
        });
        mockUseAuth.mockReturnValue({ isAuthenticated: true, tenantId: 'tenant-a', user: { id: 'user-a' } });
        const previousAccount = renderHook(() => useSync());
        previousAccount.unmount();

        // A signs out while offline; B next opens field capture on the same
        // browser. The old photo must not be assigned to B.
        mockUseAuth.mockReturnValue({ isAuthenticated: true, tenantId: 'tenant-b', user: { id: 'user-b' } });
        const { result } = renderHook(() => useSync());
        setOnlineState(true);
        await act(async () => {
            await result.current.manualSync();
        });

        // Ownerless legacy entries must be quarantined until ownership can be
        // established; never submit them with the next account's session.
        expect(mockMutateAsync).not.toHaveBeenCalled();
    });
});
