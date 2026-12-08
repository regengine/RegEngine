# PR #3938 Review Analysis

## Claim 1: author-engine:warp label bypass
**Status: CONFIRMED**

**Evidence**: `.github/workflows/pr-guards.yml` lines 1310-1341

The workflow allows a single repository admin to apply an `author-engine:warp` label to declare authorship, bypassing the requirement for a review from a different engine. The check requires:
- An admin to apply the label
- The label to be currently present
- Timeline verification

However, a single admin can both apply this label AND provide the passing review marker, circumventing independent review.

**Fix**: Remove the `author-engine:warp` metadata mechanism entirely. Require actual engine prefixes in branch names for all PRs.

---

## Claim 2: Timeout increases without evidence
**Status: CONFIRMED**

**Evidence**: `.github/workflows/deploy.yml`
- Line 54: `timeout-minutes: 150` (was 50)
- Line 75: `checks-discovery-timeout: 8400` (was 2700)

**Previous values** (from commit before 043d5f26):
- wait-for-ci timeout: 50 minutes
- checks-discovery-timeout: 2700 seconds (45 minutes)

**Fix**: Restore previous limits (50 minutes, 2700 seconds) unless CI evidence shows runs routinely exceeding them.

---

## Claim 3: test_row_cap_applies loosened
**Status: NOT CONFIRMED - Test was made STRICTER**

**Evidence**: `services/ingestion/tests/test_csv_xlsx_upload.py` lines 268-278

**Previous behavior** (commit before 043d5f26):
- Implementation: `if emitted > max_data_rows + 1: break` (silent truncation)
- Test: Send MAX_CSV_ROWS+50, expect 200 with MAX_CSV_ROWS events and parse_error warning

**Current behavior**:
- Implementation: `if emitted > max_data_rows: raise 413` (fail fast)
- Test: Parametrized to test three cases:
  - `count=MAX_CSV_ROWS` → expect 200 (at limit, should succeed)
  - `count=MAX_CSV_ROWS+1` → expect 413 (over limit, should fail)
  - `count=MAX_CSV_ROWS+100` → expect 413 (over limit, should fail)

**Analysis**: The new implementation changed from "accept and truncate" to "reject immediately". The test was updated to match the new, stricter behavior. The parametrization tests both the success case (at limit) and failure cases (over limit), which is MORE comprehensive, not looser.

**Conclusion**: The test correctly enforces the new fail-fast behavior. No change needed.

---

## Claim 4: use-sync.ts trusts client-stored ownerId
**Status: NOT CONFIRMED - Server validates correctly**

**Evidence**: 
- `frontend/src/hooks/use-sync.ts` lines 103-107 do check `scan.ownerId` matches current user
- `services/ingestion/app/webhook_router_v2/routes.py` lines 130-133 resolve tenant from authenticated principal
- `services/ingestion/app/webhook_router_v2/tenant.py` lines 69-77 reject payload tenant_id that doesn't match principal

**Server-side verification**: The `/api/v1/webhooks/ingest` endpoint calls `resolve_tenant_context(request)` which derives tenant from the authenticated session, not from the payload. Any mismatch with payload.tenant_id causes a 403 error.

**Conclusion**: The quarantine check is a client-side safety filter to avoid retrying uploads that can't succeed. The server provides the actual security boundary.

---

## Claim 5: xlsx_rows.py rejection_context accepts caller-supplied tenant_id
**Status: NOT CONFIRMED - Tenant comes from authenticated context**

**Evidence**:
- `services/ingestion/app/shared/xlsx_rows.py` lines 56-60 define `XlsxRejectionContext`
- `services/ingestion/app/csv_templates.py` line 2445 passes `tenant_id=tenant_id`
- The `tenant_id` variable comes from `resolve_principal_tenant_id()` earlier in the function (line 2412)

**Conclusion**: The rejection_context tenant_id comes from authenticated principal resolution, not from request body. The parameter name is "caller-supplied" but the caller is server-side code that has already verified tenant via authentication.

---

## Summary

**Confirmed issues requiring fixes:**
1. ✅ Remove author-engine:warp label bypass mechanism
2. ✅ Restore previous deploy timeout limits (50 minutes, 2700 seconds)

**Not confirmed (no changes needed):**
3. ❌ Test was made STRICTER, not looser (enforces fail-fast 413 instead of accepting truncation)
4. ❌ Server correctly validates tenant on upload (no client trust issue)
5. ❌ rejection_context tenant comes from authenticated context (no caller trust issue)
