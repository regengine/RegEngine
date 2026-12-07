import Dexie, { Table } from 'dexie';

const DAY_MS = 24 * 60 * 60 * 1000;

export const OFFLINE_SYNC_RETENTION = {
    syncedMaxAgeMs: 7 * DAY_MS,
    unsyncedMaxAgeMs: 30 * DAY_MS,
} as const;

export interface ScanRecord {
    id?: number;
    tenantId?: string;
    ownerId?: string;
    content: string;
    /** Structured payload for offline replay — mirrors the webhook ingest body */
    payload?: string; // JSON-serialized ingest event
    cteType?: string;
    /**
     * Stable per-scan key sent as the Idempotency-Key header when the scan
     * is ingested or replayed. One key per scan: the live attempt and every
     * offline replay share it, so a retry replays the first response instead
     * of recording the scan twice.
     */
    idempotencyKey?: string;
    timestamp: number;
    synced: number; // 0 = false, 1 = true
    syncAttempts?: number;
    lastSyncAttemptAt?: number;
    syncError?: string;
}

/**
 * Mint a fresh idempotency key for a newly captured scan.
 */
export function newScanIdempotencyKey(): string {
    try {
        if (typeof crypto !== 'undefined' && typeof crypto.randomUUID === 'function') {
            return crypto.randomUUID();
        }
    } catch {
        // Fall through to the Math.random fallback below.
    }
    return `scan-${Date.now()}-${Math.floor(Math.random() * 1_000_000_000)}`;
}

/**
 * Resolve the idempotency key for a stored scan record. Records saved before
 * keys existed carry no key, so derive a stable one from the record identity
 * (IndexedDB id plus capture timestamp). It never changes across retries.
 */
export function scanIdempotencyKey(scan: Pick<ScanRecord, 'id' | 'timestamp' | 'content'> & { idempotencyKey?: string }): string {
    if (scan.idempotencyKey) return scan.idempotencyKey;
    return `offline-scan-${scan.id ?? 'local'}-${scan.timestamp}`;
}

export interface PhotoRecord {
    id?: number;
    tenantId?: string;
    ownerId?: string;
    blob: Blob;
    timestamp: number;
    synced: number;
    syncAttempts?: number;
    lastSyncAttemptAt?: number;
    syncError?: string;
}

interface OfflineRecord {
    timestamp: number;
    synced: number;
}

interface OfflineRecordTable<T extends OfflineRecord> {
    where(index: string): {
        equals(value: number): {
            filter(predicate: (record: T) => boolean): {
                delete(): Promise<number>;
            };
        };
    };
}

interface OfflineDatabase {
    scans: OfflineRecordTable<ScanRecord>;
    photos: OfflineRecordTable<PhotoRecord>;
}

export interface OfflineRetentionOptions {
    now?: number;
    syncedMaxAgeMs?: number;
    unsyncedMaxAgeMs?: number;
    deleteUnsyncedRecords?: boolean;
}

export class MobileDatabase extends Dexie {
    scans!: Table<ScanRecord>;
    photos!: Table<PhotoRecord>;

    constructor() {
        super('RegEngineMobileDB');
        this.version(1).stores({
            scans: '++id, timestamp, synced', // Primary key and indexed props
            photos: '++id, timestamp, synced'
        });
    }
}

export const db = new MobileDatabase();

export async function saveScan(content: string, payload?: Record<string, unknown>, cteType?: string, idempotencyKey?: string, ownerId?: string) {
    await db.scans.add({
        content,
        tenantId: typeof payload?.tenant_id === 'string' ? payload.tenant_id : undefined,
        ownerId,
        payload: payload ? JSON.stringify(payload) : undefined,
        cteType,
        idempotencyKey,
        timestamp: Date.now(),
        synced: 0,
        syncAttempts: 0,
    });
}

export async function savePhoto(blob: Blob, tenantId?: string, ownerId?: string) {
    await db.photos.add({
        blob,
        tenantId,
        ownerId,
        timestamp: Date.now(),
        synced: 0,
        syncAttempts: 0,
    });
}

export async function getPendingUploads() {
    const scans = await db.scans.where('synced').equals(0).toArray();
    const photos = await db.photos.where('synced').equals(0).toArray();
    return { scans, photos };
}

export async function markScanSynced(id: number) {
    await db.scans.update(id, { synced: 1, syncError: undefined, lastSyncAttemptAt: Date.now() });
}

export async function markPhotoSynced(id: number) {
    await db.photos.update(id, { synced: 1, syncError: undefined, lastSyncAttemptAt: Date.now() });
}

function errorMessage(error: unknown): string {
    return error instanceof Error ? error.message : String(error || 'Unknown sync error');
}

export async function markScanSyncFailed(id: number, error: unknown, attemptedAt: number = Date.now()) {
    const record = await db.scans.get(id);
    await db.scans.update(id, {
        synced: 0,
        syncAttempts: (record?.syncAttempts || 0) + 1,
        lastSyncAttemptAt: attemptedAt,
        syncError: errorMessage(error),
    });
}

export async function markPhotoSyncFailed(id: number, error: unknown, attemptedAt: number = Date.now()) {
    const record = await db.photos.get(id);
    await db.photos.update(id, {
        synced: 0,
        syncAttempts: (record?.syncAttempts || 0) + 1,
        lastSyncAttemptAt: attemptedAt,
        syncError: errorMessage(error),
    });
}

async function deleteBySyncedAndCutoff<T extends OfflineRecord>(
    table: OfflineRecordTable<T>,
    synced: number,
    cutoff: number
) {
    if (!Number.isFinite(cutoff)) return 0;
    return table
        .where('synced').equals(synced)
        .filter((record) => record.timestamp < cutoff)
        .delete();
}

/**
 * Enforce client-side retention for offline field capture data.
 *
 * Synced records are short lived cache. Unsynced records are preserved by
 * default because they are the durable source of truth until the backend
 * acknowledges persistence. Callers must opt in before deleting stale
 * unsynced records.
 */
export async function cleanupOfflineRecords(
    options: OfflineRetentionOptions = {},
    database: OfflineDatabase = db
) {
    const now = options.now ?? Date.now();
    const syncedMaxAgeMs = options.syncedMaxAgeMs ?? OFFLINE_SYNC_RETENTION.syncedMaxAgeMs;
    const deleteUnsyncedRecords = options.deleteUnsyncedRecords === true;
    const unsyncedMaxAgeMs = options.unsyncedMaxAgeMs ?? OFFLINE_SYNC_RETENTION.unsyncedMaxAgeMs;
    const syncedCutoff = now - syncedMaxAgeMs;
    const unsyncedCutoff = now - unsyncedMaxAgeMs;

    const [
        deletedSyncedScans,
        deletedSyncedPhotos,
        deletedStaleUnsyncedScans,
        deletedStaleUnsyncedPhotos,
    ] = await Promise.all([
        deleteBySyncedAndCutoff(database.scans, 1, syncedCutoff),
        deleteBySyncedAndCutoff(database.photos, 1, syncedCutoff),
        deleteUnsyncedRecords ? deleteBySyncedAndCutoff(database.scans, 0, unsyncedCutoff) : Promise.resolve(0),
        deleteUnsyncedRecords ? deleteBySyncedAndCutoff(database.photos, 0, unsyncedCutoff) : Promise.resolve(0),
    ]);

    return {
        deletedSyncedScans,
        deletedSyncedPhotos,
        deletedStaleUnsyncedScans,
        deletedStaleUnsyncedPhotos,
    };
}

/**
 * Remove synced records older than `maxAgeMs` (default 7 days).
 * Prevents IndexedDB from growing indefinitely on mobile devices.
 */
export async function cleanupSyncedRecords(
    maxAgeMs: number = OFFLINE_SYNC_RETENTION.syncedMaxAgeMs,
    database: OfflineDatabase = db,
    now: number = Date.now()
) {
    const { deletedSyncedScans, deletedSyncedPhotos } = await cleanupOfflineRecords({
        now,
        syncedMaxAgeMs: maxAgeMs,
        unsyncedMaxAgeMs: Number.POSITIVE_INFINITY,
        deleteUnsyncedRecords: false,
    }, database);
    return { deletedScans: deletedSyncedScans, deletedPhotos: deletedSyncedPhotos };
}
