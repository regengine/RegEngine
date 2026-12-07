import { fetchWithCsrf } from '@/lib/fetch-with-csrf';

import { useCallback, useEffect, useRef, useState } from 'react';
import {
    markScanSynced,
    markScanSyncFailed,
    getPendingUploads,
    cleanupOfflineRecords,
    scanIdempotencyKey,
} from '@/lib/db';
import { useAuth } from '@/lib/auth-context';
import { useToast } from '@/components/ui/use-toast';
import { getServiceURL } from '@/lib/api-config';

/**
 * Tenant named inside a stored offline scan payload, if any. Legacy records
 * without a payload carry no owner and are handled by the caller.
 */
function storedScanTenantId(payload: string | undefined): string | undefined {
    if (!payload) return undefined;
    try {
        const parsed = JSON.parse(payload) as { tenant_id?: unknown };
        return typeof parsed?.tenant_id === 'string' ? parsed.tenant_id : undefined;
    } catch {
        return undefined;
    }
}

export function useSync() {
    const [isOnline, setIsOnline] = useState(true);
    const [isSyncing, setIsSyncing] = useState(false);
    const isSyncingRef = useRef(false);
    const { isAuthenticated, tenantId, user } = useAuth();
    const ownerId = user?.id;
    const currentIdentity = useRef({ tenantId, ownerId });
    const activeSync = useRef<AbortController | null>(null);
    const pendingSync = useRef(false);
    const latestSync = useRef<(() => Promise<void>) | null>(null);
    useEffect(() => {
        currentIdentity.current = { tenantId, ownerId };
        return () => {
            currentIdentity.current = { tenantId: null, ownerId: undefined };
            activeSync.current?.abort();
        };
    }, [tenantId, ownerId, isAuthenticated]);
    const { toast } = useToast();

    const syncEndpoint = useCallback(async (payload: string, idempotencyKey: string, signal: AbortSignal) => {
        const response = await fetchWithCsrf(`${getServiceURL('ingestion')}/api/v1/webhooks/ingest`, {
            method: 'POST',
            credentials: 'include', // Send HTTP-only cookies
            headers: {
                'Content-Type': 'application/json',
                // Stable per-scan key: retries replay the first response
                // instead of recording the scan twice.
                'Idempotency-Key': idempotencyKey,
            },
            body: payload,
            signal,
        });
        if (!response.ok) throw new Error(`Ingest failed: ${response.status}`);
    }, []);

    const sync = useCallback(async () => {
        if (!isAuthenticated || !tenantId || !ownerId || !navigator.onLine) return;
        if (isSyncingRef.current) {
            pendingSync.current = true;
            return;
        }

        isSyncingRef.current = true;
        const controller = new AbortController();
        activeSync.current = controller;
        setIsSyncing(true);
        let failedUploads = 0;
        let successfulUploads = 0;
        let localOnlyScans = 0;
        try {
            try {
                await cleanupOfflineRecords();
            } catch {
                // cleanup is best-effort
            }

            const { scans, photos } = await getPendingUploads();
            if (controller.signal.aborted) return;

            if (scans.length === 0 && photos.length === 0) {
                setIsSyncing(false);
                return;
            }

            toast({
                title: "Syncing Offline Data...",
                description: `Checking ${scans.length} scans. ${photos.length} photos remain local.`,
            });

            // Sync Scans — replay the stored ingest payload via webhook endpoint
            for (const scan of scans) {
                if (controller.signal.aborted) return;
                try {
                    const queuedTenantId = storedScanTenantId(scan.payload);
                    if (currentIdentity.current.ownerId !== ownerId ||
                        currentIdentity.current.tenantId !== tenantId) return;
                    if (!scan.ownerId || !scan.tenantId || scan.ownerId !== ownerId ||
                        scan.tenantId !== tenantId || !scan.payload || !queuedTenantId || queuedTenantId !== tenantId) {
                        // Quarantine is not an upload attempt. Preserve both
                        // the original and its retry metadata without assigning
                        // legacy evidence to the next signed-in user.
                        localOnlyScans += 1;
                        continue;
                    }
                    const idempotencyKey = scanIdempotencyKey(scan);
                    // Structured payload saved by FieldCaptureClient — replay directly.
                    await syncEndpoint(scan.payload, idempotencyKey, controller.signal);
                    if (controller.signal.aborted) return;
                    if (typeof scan.id === 'number') {
                        await markScanSynced(scan.id);
                    }
                    successfulUploads += 1;
                } catch (e) {
                    if (controller.signal.aborted) return;
                    failedUploads += 1;
                    if (typeof scan.id === 'number') {
                        await markScanSyncFailed(scan.id, e);
                    }
                    if (process.env.NODE_ENV !== 'production') {
                        console.error("Failed to sync scan", {
                            id: scan.id,
                            timestamp: scan.timestamp,
                            cteType: scan.cteType,
                        }, e);
                    }
                }
            }

            if (controller.signal.aborted) return;
            // Photos have no supported upload path. Merely observing these
            // local originals must not increment retry counters.
            const localNotice = [
                localOnlyScans > 0 ? `${localOnlyScans} scans retained locally; ownership or replayable evidence could not be confirmed.` : '',
                photos.length > 0 ? `${photos.length} photos retained locally; automatic photo sync is unavailable.` : '',
            ].filter(Boolean).join(' ');

            if (failedUploads > 0) {
                toast({
                    title: "Sync Partially Complete",
                    description: `${successfulUploads} uploaded. ${failedUploads} scan${failedUploads === 1 ? '' : 's'} remain queued for retry. ${localNotice}`.trim(),
                    variant: "destructive",
                });
            } else {
                toast({
                    title: localNotice ? "Offline Data Retained" : "Sync Complete",
                    description: localNotice ? `${successfulUploads} uploaded. ${localNotice}` : "All offline data has been uploaded.",
                    variant: "default"
                });
            }

            // Cleanup records created during this sync attempt.
            try {
                await cleanupOfflineRecords();
            } catch {
                // cleanup is best-effort
            }

        } catch (err) {
            if (process.env.NODE_ENV !== 'production') { console.error("Sync error", err); }
        } finally {
            if (activeSync.current === controller) activeSync.current = null;
            isSyncingRef.current = false;
            setIsSyncing(false);
            if (pendingSync.current) {
                pendingSync.current = false;
                // Never restart the closure belonging to the aborted owner.
                void latestSync.current?.();
            }
        }
    }, [isAuthenticated, syncEndpoint, tenantId, ownerId, toast]);

    useEffect(() => {
        latestSync.current = sync;
        return () => {
            latestSync.current = null;
            pendingSync.current = false;
        };
    }, [sync]);

    useEffect(() => {
        // Initial check
        setIsOnline(navigator.onLine);

        const handleOnline = () => {
            setIsOnline(true);
            sync();
        };

        const handleOffline = () => {
            setIsOnline(false);
        };

        window.addEventListener('online', handleOnline);
        window.addEventListener('offline', handleOffline);

        // Try verifying connection periodically or on mount
        if (navigator.onLine) {
            sync();
        }

        return () => {
            window.removeEventListener('online', handleOnline);
            window.removeEventListener('offline', handleOffline);
        };
    }, [sync]);

    useEffect(() => {
        if (!('serviceWorker' in navigator)) return;

        const handleServiceWorkerMessage = (event: MessageEvent) => {
            if (event.data?.type === 'REGENGINE_SYNC_OFFLINE_QUEUE') {
                sync();
            }
        };

        navigator.serviceWorker.addEventListener('message', handleServiceWorkerMessage);
        return () => {
            navigator.serviceWorker.removeEventListener('message', handleServiceWorkerMessage);
        };
    }, [sync]);

    return { isOnline, isSyncing, manualSync: sync };
}
