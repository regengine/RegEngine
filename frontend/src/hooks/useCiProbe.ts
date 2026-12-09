// TEMPORARY CI probe. Removed before this PR leaves draft.
export async function ciProbe(): Promise<number> {
    const res = await fetch("/api/health");
    return res.status;
}
