# FDA Recall Response Runbook

**Severity:** SEV1 by default -- any recall-related failure is critical
**Owner:** On-call engineer
**Last Updated:** 2026-04-08
**FSMA 204 deadline to respond:** 24 hours from FDA records request

> **The clock starts when the FDA calls or sends a records request.
> Everything in this runbook is optimized for speed under that constraint.**

---

## Table of Contents

1. [Overview: What Happens During a Recall](#1-overview)
2. [Phase 1: Intake -- FDA Request Received (T+0)](#2-phase-1-intake)
3. [Phase 2: Records Assembly -- Generate the FDA Package](#3-phase-2-records-assembly)
4. [Phase 3: Verify Data Integrity Before Submission](#4-phase-3-verify-data-integrity)
5. [Phase 4: Tenant Isolation Check](#5-phase-4-tenant-isolation-check)
6. [Phase 5: Submit to FDA](#6-phase-5-submit)
7. [When Export Hangs or Fails](#7-when-export-hangs)
8. [Emergency: Data Integrity Failure](#8-emergency-data-integrity-failure)
9. [Emergency: Manual Export](#9-emergency-manual-export)
10. [Post-Submission Checklist](#10-post-submission)
11. [Reference: Key Files and Endpoints](#11-reference)

---

## 1. Overview

RegEngine's core promise: **"When the FDA calls, produce compliant traceability records within 24 hours."**

The recall response flows through these stages:

```
FDA Records Request
  |
  v
[1] Intake: Create request case, define scope (affected TLCs, products, date range)
  |
  v
[2] Records Assembly: Query canonical events, generate FDA package (CSV + PDF + ZIP)
  |                    Services: ingestion-service (port 8000) on Railway
  |                    Database: fsma.cte_events + fsma.hash_chain on Railway PostgreSQL
  |
  v
[3] Verify Integrity: Hash chain verification, KDE completeness check, blocking defect scan
  |                    Code: CTEPersistence.verify_chain() in services/shared/cte_persistence.py
  |
  v
[4] Tenant Isolation: Confirm RLS is enforcing -- no cross-tenant data in the export
  |                    Database: Row-Level Security policies on all fsma.* tables
  |
  v
[5] Submit: Check blocking defects, obtain signoffs, submit FDA package
            API: POST /api/v1/requests/{id}/submit via request_workflow_router.py
```

### Services Involved

| Service | Host | Role in Recall |
|---------|------|----------------|
| **Frontend** | Vercel (Next.js 15) | Recall dashboard UI, drill simulator |
| **Ingestion** | Railway (port 8000) | FDA export endpoints, package generation |
| **Admin** | Railway (port 8400) | Tenant auth, user management |
| **Compliance** | Railway (port 8500) | Scoring, rule evaluation, blocking defects |
| **Scheduler** | Railway (port 8600) | 5-minute deadline monitor cron |
| **PostgreSQL** | Railway | Canonical events, hash chain, audit log |

---

## 2. Phase 1: Intake -- FDA Request Received (T+0)

**Goal:** Create the request case and start the 24-hour clock.

### 2.1 Create the Request Case

Via the dashboard recall page or API:

```bash
# API: Create a new request case
curl -X POST https://<railway-url>/api/v1/requests \
  -H "Authorization: Bearer <token>" \
  -H "Content-Type: application/json" \
  -d '{
    "tenant_id": "<tenant_id>",
    "requesting_party": "FDA",
    "scope_description": "Records request for <product> traced by TLC <lot_code>",
    "response_due_at": "<ISO8601 timestamp, 24h from now>"
  }'
```

### 2.2 Verify the Deadline Monitor Picks It Up

The scheduler runs `check_request_deadlines()` every 5 minutes (`services/scheduler/main.py`). It classifies urgency as:

| Hours Remaining | Urgency | Log Level |
|-----------------|---------|-----------|
| < 0 | `overdue` | `logger.error` |
| < 2 | `critical` | `logger.warning` |
| < 6 | `urgent` | Normal |
| >= 6 | `normal` | Normal |

**Check it's working:**
```bash
# Via API
curl https://<railway-url>/api/v1/requests/deadlines \
  -H "Authorization: Bearer <token>" \
  -H "X-Tenant-Id: <tenant_id>"
```

Expected response includes `hours_remaining`, `urgency`, and `countdown_display`.

### 2.3 Define Scope

Identify the affected Traceability Lot Codes (TLCs), products, date ranges, and facilities. The scope determines what the export will contain.

```sql
-- Quick assessment: how many events exist for the affected TLCs?
SELECT traceability_lot_code, event_type, count(*) as event_count,
       min(event_timestamp) as earliest, max(event_timestamp) as latest
FROM fsma.cte_events
WHERE tenant_id = '<tenant_id>'
  AND traceability_lot_code IN ('<tlc1>', '<tlc2>')
GROUP BY traceability_lot_code, event_type
ORDER BY traceability_lot_code, event_type;
```

> **Checkpoint:** If the total event count exceeds 5,000, see [Section 7: When Export Hangs](#7-when-export-hangs) before proceeding.

---

## 3. Phase 2: Records Assembly -- Generate the FDA Package

**Goal:** Produce the FDA-oriented export package (CSV + PDF + ZIP).

### 3.1 Generate via API

The primary export endpoint is `GET /api/v1/fda/export` on the ingestion service (`services/ingestion/app/fda_export/router.py`):

```bash
# Single TLC export (most common in a recall)
curl -G "https://<railway-url>/api/v1/fda/export" \
  --data-urlencode "tlc=<lot_code>" \
  --data-urlencode "tenant_id=<tenant_id>" \
  --data-urlencode "format=package" \
  --data-urlencode "start_date=2026-01-01" \
  --data-urlencode "end_date=2026-04-08" \
  -H "Authorization: Bearer <token>" \
  -o fda_package.zip
```

**Format options:**
| Format | Output | Use When |
|--------|--------|----------|
| `package` | ZIP bundle (CSV + chain verification JSON + evidence context JSON + manifest + README; a validation log when KDEs are missing) | **Default for FDA submission** |
| `csv` | Raw FDA-format CSV only | Quick inspection |
| `pdf` | Human-readable PDF summary (landscape A4, subset of columns) | Reviewer walkthrough |

### 3.2 What's in the Package

The ZIP bundle (`_build_fda_package()` in `services/ingestion/app/fda_export_service.py`) contains:

| File | Contents |
|------|----------|
| `fda_spreadsheet_<scope>_<timestamp>.csv` | FDA-oriented spreadsheet, one row per event (`FDA_COLUMNS`) |
| `chain_verification_<scope>_<timestamp>.json` | Hash chain verification result, row hash coverage, completeness summary, redaction flag |
| `evidence_context_<scope>_<timestamp>.json` | Rule catalog and the rule versions that evaluated these events, enforcement mode at export time, and a known-gaps section (KDE coverage, unchecked event types, missing hashes, whether the coverage gate was bypassed with `allow_incomplete`). Before treating the rule-version evidence as complete, check `rule_versions.catalog_status` and `rule_versions.evaluated_status` (also mirrored as `known_gaps.rules_catalog_status` / `known_gaps.rules_evaluated_status`): `ok` means the read succeeded, `unavailable` means the export could not read that table and the section is empty for that reason, `not_requested` means no evaluations were looked up. |
| `VALIDATION_ERRORS_<scope>_<timestamp>.log` | Only when events are missing required KDEs: one line per affected event, built from the completeness summary's `missing_required_events` list, which is capped at 250 entries. When more events are affected than the log lists, `known_gaps.missing_required_events_truncated` in the evidence context is `true` and `known_gaps.missing_required_events_listed` gives the count written; `events_with_missing_required_fields` is the full count |
| `manifest.json` | Package metadata, per-file sizes and SHA-256 digests, Merkle root over the hashed members, pointer to the evidence context file. The manifest is not one of its own Merkle leaves. |
| `README.txt` | Human-readable description of the package and how to verify it |

The PDF format is a separate response (`format=pdf`), not a member of the ZIP. Every member except
`manifest.json` is hashed and listed in `manifest.files`. The browser verifier and
`services/admin/scripts/verify_audit_pack.py` compare each member against the per-file hashes and the
Merkle root in `manifest.json`, so a change to any member, the known-gaps section included, without a
matching manifest update fails both. These checks establish that the package is internally consistent;
they do not authenticate the issuer, so a package rebuilt with a regenerated manifest passes them. To
tie a ZIP to the original export, compare it against the `X-Package-Hash` value captured when it was
downloaded (section 3.4).

### 3.3 FDA CSV Column Specification

The export uses 34 columns defined in `FDA_COLUMNS` (`fda_export_service.py`):

**Core fields:** TLC, Product Description, Quantity, UOM, Event Type (CTE), Event Date/Time, Location GLN/Name, Ship From/To, Immediate Previous Source, TLC Source, Source Document

**Integrity fields:** Record Hash (SHA-256), Chain Hash

**KDE fields:** Reference Document Number, Receive/Ship/Harvest/Cooling/Packing/Transformation/Landing Date, Receiving Location, Temperature, Carrier, Growing Area, Additional KDEs (JSON)

**FSMA 204 required:** System Entry Timestamp (when the record was entered into the system, maps to `ingested_at` column)

**Open Data Gaps:** always the last column. It names the data gaps open on that row's lot and CTE when the export was generated, for example `missing_kde: tlc_source_reference`. Blank means none was open. If the gaps cannot be read, the export stops with a 503.

### 3.4 Check Response Headers

The export endpoint returns compliance metadata in response headers:

```
X-Export-Hash:          SHA-256 of the CSV content
X-Package-Hash:         SHA-256 of the ZIP bundle (package format only)
X-Record-Count:         Number of events in the export
X-Chain-Integrity:      VERIFIED or UNVERIFIED
X-KDE-Coverage:         0.0 to 1.0 (fraction of required KDEs present)
X-KDE-Warnings:         Count of events with missing required KDEs
X-Compliance-Warning:   Present only if KDE coverage < 80%
```

**Stop and investigate if:**
- `X-Chain-Integrity: UNVERIFIED` -- do NOT submit. See [Section 8](#8-emergency-data-integrity-failure).
- `X-KDE-Coverage` < 0.80 -- the FDA may reject incomplete records. Assess whether missing KDEs can be backfilled before submission.

### 3.5 Export All Events (Full Tenant Export)

For broad recalls affecting multiple TLCs:

```bash
curl -G "https://<railway-url>/api/v1/fda/export/all" \
  --data-urlencode "tenant_id=<tenant_id>" \
  --data-urlencode "format=package" \
  --data-urlencode "event_type=SHIPPING" \
  -H "Authorization: Bearer <token>" \
  -o fda_full_export.zip
```

> **Warning:** The `/export/all` endpoint has a hard limit of 10,000 events per query (`query_all_events(..., limit=10000)` in `services/ingestion/app/fda_export/router.py`). For tenants with more events, filter by date range or event type to stay under the limit.

---

## 4. Phase 3: Verify Data Integrity Before Submission

**Goal:** Prove the export is tamper-free and complete before sending to the FDA.

### 4.1 Hash Chain Verification via API

```bash
# Verify a previous export's integrity
curl -X POST "https://<railway-url>/api/v1/fda/export/verify" \
  -H "Authorization: Bearer <token>" \
  -H "Content-Type: application/json" \
  -d '{"export_hash": "<hash_from_X-Export-Hash_header>", "tenant_id": "<tenant_id>"}'
```

### 4.2 Hash Chain Verification via SQL

The hash chain lives in `fsma.hash_chain`. Each entry links to the previous via SHA-256:

```
chain_hash = SHA-256( previous_chain_hash | event_hash )
```

The genesis entry uses `'GENESIS'` as the seed (see `compute_chain_hash()` in `cte_persistence.py:142-149`).

**Full chain verification query:**

```sql
-- Step 1: Check for sequence gaps (should return 0 rows)
WITH chain AS (
    SELECT sequence_num,
           event_hash,
           previous_chain_hash,
           chain_hash,
           LAG(chain_hash) OVER (ORDER BY sequence_num) AS expected_prev,
           LAG(sequence_num) OVER (ORDER BY sequence_num) AS prev_seq
    FROM fsma.hash_chain
    WHERE tenant_id = '<tenant_id>'
    ORDER BY sequence_num
)
SELECT sequence_num, 'SEQUENCE_GAP' AS error_type,
       format('Expected sequence %s, got %s', prev_seq + 1, sequence_num) AS detail
FROM chain
WHERE prev_seq IS NOT NULL AND sequence_num != prev_seq + 1

UNION ALL

-- Step 2: Check previous_chain_hash linkage (should return 0 rows)
SELECT sequence_num, 'CHAIN_BREAK' AS error_type,
       format('stored prev %s != expected %s',
              left(previous_chain_hash, 16), left(expected_prev, 16)) AS detail
FROM chain
WHERE prev_seq IS NOT NULL AND previous_chain_hash != expected_prev

UNION ALL

-- Step 3: Check genesis entry has null previous (should return 0 rows)
SELECT sequence_num, 'GENESIS_ERROR' AS error_type,
       'Genesis entry has non-null previous_chain_hash' AS detail
FROM chain
WHERE prev_seq IS NULL AND previous_chain_hash IS NOT NULL

ORDER BY sequence_num;
```

> **If any rows are returned, STOP. See [Section 8](#8-emergency-data-integrity-failure).**

**Recompute and verify chain hashes** (requires application code because the hash formula is `SHA-256(prev_hash|event_hash)`):

```python
# Run from project root with database access
from shared.cte_persistence import CTEPersistence
from shared.database import SessionLocal

session = SessionLocal()
persistence = CTEPersistence(session)
result = persistence.verify_chain(tenant_id="<tenant_id>")

print(f"Valid: {result.valid}")
print(f"Chain length: {result.chain_length}")
print(f"Checked at: {result.checked_at}")
if result.errors:
    for error in result.errors:
        print(f"  ERROR: {error}")
session.close()
```

The `verify_chain()` method (`cte_persistence.py:966-1030`) walks the entire chain from genesis to head, recomputing each `chain_hash` as `SHA-256(previous_chain_hash|event_hash)` and comparing to the stored value. Any mismatch means tampering or corruption.

### 4.3 Merkle Tree Verification (Supplemental)

For O(log n) inclusion proofs (useful for proving a specific event is in the chain without walking the whole thing):

```python
merkle_result = persistence.verify_chain_merkle(tenant_id="<tenant_id>")
print(f"Merkle root: {merkle_result.merkle_root}")
print(f"Tree depth: {merkle_result.tree_depth}")
print(f"Valid: {merkle_result.valid}")
```

### 4.4 KDE Completeness Check

The export includes a completeness summary computed by `_build_completeness_summary()` (`fda_export_service.py:251-294`). It checks each event's KDEs against `REQUIRED_KDES_BY_CTE` for its CTE type.

```sql
-- Quick check: events missing critical KDEs
SELECT e.id, e.event_type, e.traceability_lot_code,
       e.event_timestamp, e.validation_status
FROM fsma.cte_events e
WHERE e.tenant_id = '<tenant_id>'
  AND e.validation_status = 'warning'
ORDER BY e.event_timestamp DESC;
```

### 4.5 Check Blocking Defects

Before submission, the request workflow checks 7 blocking conditions via `check_blocking_defects()` (`services/shared/request_workflow/assembly.py:458-722`):

```bash
curl "https://<railway-url>/api/v1/requests/<request_case_id>/blockers" \
  -H "Authorization: Bearer <token>" \
  -H "X-Tenant-Id: <tenant_id>"
```

**Blocking conditions:**

| # | Blocker Type | What It Means | Resolution |
|---|-------------|---------------|------------|
| 1 | `critical_rule_failure` | A severity=critical FSMA rule failed for an event | Fix the data or waive the exception with documented justification |
| 2 | `unresolved_critical_exception` | A critical exception case is still open | Resolve or waive via exception queue |
| 3 | `unevaluated_event` | An in-scope event has zero rule evaluations | Run compliance evaluation on the event |
| 4 | `missing_signoff` | Required signoffs not obtained | Obtain `scope_approval` and `final_approval` |
| 5 | `identity_ambiguity` | Entity matches >= 85% confidence are unresolved | Resolve in identity review queue |
| 6 | `stale_evaluations` | Event was modified or rule version changed after evaluation | Re-run compliance evaluation |
| 7 | _(warnings only)_ | Non-critical rule failures | Document but don't block |

**Required signoffs** (enforced by `REQUIRED_SIGNOFF_TYPES` constant):
- `scope_approval` -- confirms the scope of the recall response
- `final_approval` -- authorizes FDA submission

```bash
# Add a required signoff
curl -X POST "https://<railway-url>/api/v1/requests/<request_case_id>/signoffs" \
  -H "Authorization: Bearer <token>" \
  -H "Content-Type: application/json" \
  -d '{
    "signoff_type": "scope_approval",
    "signed_by": "user@company.com",
    "notes": "Scope confirmed: all Shipping and Receiving events for TLC ABC-123"
  }'
```

---

## 5. Phase 4: Tenant Isolation Check

**Goal:** Confirm the export contains ONLY the target tenant's data.

### 5.1 Verify RLS Is Active

```sql
-- Check that RLS is enabled on the critical tables
SELECT schemaname, tablename, rowsecurity
FROM pg_tables
WHERE schemaname = 'fsma'
  AND tablename IN ('cte_events', 'hash_chain', 'cte_kdes',
                     'request_cases', 'request_signoffs', 'fda_export_log')
ORDER BY tablename;
-- Expect six rows, all with rowsecurity = true
```

### 5.2 Test Tenant Isolation

```sql
-- Connect as a non-superuser role, set tenant context
SET app.current_tenant = '<tenant_id>';

-- Verify: query for events from a DIFFERENT tenant (should return 0)
SELECT count(*) FROM fsma.cte_events
WHERE tenant_id != current_setting('app.current_tenant');
-- MUST return 0. If it returns > 0, STOP. RLS is broken.

-- Verify: the export query returns only our tenant's data
SELECT count(*), count(DISTINCT tenant_id)
FROM fsma.cte_events
WHERE tenant_id = '<tenant_id>';
-- count(DISTINCT tenant_id) MUST be exactly 1
```

### 5.3 Cross-Check Export Content

After generating the package, spot-check that the CSV contains only the target tenant's events:

```bash
# Extract and check the CSV
unzip -p fda_package.zip '*.csv' | head -5
# Verify TLCs match the expected scope
unzip -p fda_package.zip '*.csv' | cut -d',' -f1 | sort -u | head -20
```

---

## 6. Phase 5: Submit to FDA

**Goal:** Submit the verified package through the request workflow.

### 6.1 Submit via API

```bash
curl -X POST "https://<railway-url>/api/v1/requests/<request_case_id>/submit" \
  -H "Authorization: Bearer <token>" \
  -H "Content-Type: application/json" \
  -d '{"force": false}'
```

If `force: false` (default), submission is blocked if any of the 7 blocking defect types are present. The endpoint returns HTTP 422 with the blocker details.

### 6.2 Force Submit (Emergency Override)

If the 24-hour deadline is imminent and blocking defects cannot be resolved in time:

```bash
curl -X POST "https://<railway-url>/api/v1/requests/<request_case_id>/submit" \
  -H "Authorization: Bearer <token>" \
  -H "Content-Type: application/json" \
  -d '{"force": true}'
```

> **Warning:** `force: true` bypasses blocking defects but logs the override in the audit trail. Use only when the cost of missing the FDA deadline exceeds the cost of submitting with known defects. Document the justification.

### 6.3 Verify Submission

```bash
# Check the export audit log
curl "https://<railway-url>/api/v1/fda/export/history" \
  -H "Authorization: Bearer <token>" \
  -G --data-urlencode "tenant_id=<tenant_id>"
```

---

## 7. When Export Hangs or Fails

### 7.1 The 5,000+ Event Threshold

The FDA export loads all matching events into memory, generates CSV via `csv.DictWriter`, and (for package format) also generates a PDF and ZIP. The bottlenecks at scale:

| Event Count | Expected Behavior | Likely Issue |
|------------|-------------------|--------------|
| < 1,000 | Completes in < 5s | No issues |
| 1,000 - 5,000 | Completes in 5-30s | May hit Railway request timeout |
| 5,000 - 10,000 | May timeout | Memory pressure, PDF generation slow |
| > 10,000 | Hard limit reached | `/export/all` caps at 10,000 (`limit=10000`) |

### 7.2 Diagnosis

```bash
# Check Railway logs for the ingestion service
# Look for: fda_export_generated (success) or fda_export_failed (failure)

# Check active database queries
psql $DATABASE_URL -c "
  SELECT pid, now() - query_start AS duration, state, left(query, 100) AS query
  FROM pg_stat_activity
  WHERE state != 'idle' AND query ILIKE '%cte_events%'
  ORDER BY duration DESC;
"

# Check for lock contention (bulk import running during recall?)
psql $DATABASE_URL -c "
  SELECT blocked_locks.pid AS blocked_pid,
         blocking_locks.pid AS blocking_pid,
         blocked_activity.query AS blocked_query
  FROM pg_catalog.pg_locks blocked_locks
  JOIN pg_catalog.pg_locks blocking_locks
    ON blocking_locks.locktype = blocked_locks.locktype
    AND blocking_locks.database IS NOT DISTINCT FROM blocked_locks.database
    AND blocking_locks.relation IS NOT DISTINCT FROM blocked_locks.relation
  JOIN pg_catalog.pg_stat_activity blocked_activity
    ON blocked_activity.pid = blocked_locks.pid
  WHERE NOT blocked_locks.granted;
"
```

### 7.3 Mitigations for Large Exports

**Option A: Filter the scope.** Reduce the date range or filter by event type:
```bash
curl -G "https://<railway-url>/api/v1/fda/export" \
  --data-urlencode "tlc=<lot_code>" \
  --data-urlencode "tenant_id=<tenant_id>" \
  --data-urlencode "format=csv" \
  --data-urlencode "start_date=2026-03-01" \
  --data-urlencode "end_date=2026-04-08" \
  -H "Authorization: Bearer <token>" \
  -o partial_export.csv
```

**Option B: Export CSV only (skip PDF).** PDF generation (`fpdf`) is the slowest part -- it renders each row into positioned cells. Use `format=csv` instead of `format=package`:
```bash
# CSV-only export skips PDF generation entirely
curl -G "https://<railway-url>/api/v1/fda/export" \
  --data-urlencode "tlc=<lot_code>" \
  --data-urlencode "tenant_id=<tenant_id>" \
  --data-urlencode "format=csv" \
  -H "Authorization: Bearer <token>" \
  -o fda_export.csv
```

**Option C: Export in batches by TLC.** The `/export/all` endpoint deduplicates by fetching per-TLC batches of 50 (`services/ingestion/app/fda_export/router.py`). If this is too slow, export one TLC at a time using `/export?tlc=<each_tlc>`.

**Option D: Export without the API (emergency).** See [Section 9](#9-emergency-manual-export).

### 7.4 If Railway Request Timeout Hits

Railway's default request timeout may be shorter than a large export needs.

1. Check Railway dashboard for the ingestion service's request timeout setting
2. If the export takes > 60s, it's likely timing out at the reverse proxy layer
3. Mitigation: use `format=csv` (faster), narrow the date range, or run the export outside the API ([Section 9](#9-emergency-manual-export))

---

## 8. Emergency: Data Integrity Failure

**This is a P0 incident.** If hash chain verification fails, the export cannot be trusted.

### 8.1 Triage

```python
# Run full verification to identify the exact break point
from shared.cte_persistence import CTEPersistence
from shared.database import SessionLocal

session = SessionLocal()
persistence = CTEPersistence(session)
result = persistence.verify_chain(tenant_id="<tenant_id>")

if not result.valid:
    print(f"CHAIN BROKEN - {len(result.errors)} errors found:")
    for error in result.errors:
        print(f"  {error}")
        # Errors have three patterns:
        #   "Sequence gap: expected N, got M"
        #   "Chain break at seq=N: stored prev X != expected Y"
        #   "Tamper detected at seq=N: recomputed chain_hash X != stored Y"
session.close()
```

### 8.2 Classify the Break

| Error Pattern | Likely Cause | Severity |
|---------------|-------------|----------|
| `Sequence gap` | Event deleted or migration error | Critical -- data loss |
| `Chain break` | Concurrent write race condition or manual DB edit | Critical -- chain corrupted |
| `Tamper detected` | Event hash changed after insertion or malicious tampering | Critical -- integrity violated |
| `Genesis entry has non-null previous_chain_hash` | Migration or seed data error | High -- chain root invalid |

### 8.3 Determine Blast Radius

```sql
-- How many events are affected?
-- Find the first broken sequence number from the verify_chain output
-- All events AT or AFTER that sequence are suspect
SELECT count(*) AS affected_events
FROM fsma.hash_chain
WHERE tenant_id = '<tenant_id>'
  AND sequence_num >= <first_broken_sequence>;

-- What TLCs are affected?
SELECT DISTINCT e.traceability_lot_code
FROM fsma.cte_events e
JOIN fsma.hash_chain h ON h.cte_event_id = e.id::text AND h.tenant_id = e.tenant_id
WHERE h.tenant_id = '<tenant_id>'
  AND h.sequence_num >= <first_broken_sequence>;
```

### 8.4 Do NOT Attempt

- **Do NOT delete hash chain entries.** The chain is append-only.
- **Do NOT update event hashes directly.** This makes the tampering permanent.
- **Do NOT submit the export to the FDA with `UNVERIFIED` chain integrity.**

### 8.5 Escalation

1. Notify the compliance officer immediately
2. Document the exact error output from `verify_chain()`
3. Determine if the break affects events in the FDA request scope
4. If the break is OUTSIDE the request scope, the export for unaffected TLCs may still be valid -- verify by checking per-TLC event hashes individually
5. If the break is INSIDE the scope, note the integrity gap in the FDA submission. [Section 9: Manual Export](#9-emergency-manual-export) does not get around the break: its script runs the same chain verification and reports `UNVERIFIED`

---

## 9. Emergency: Manual Export

**Use only when:** The application export endpoint is down/hanging AND the 24-hour FDA deadline is imminent.

The script in 9.2 runs the application's own export code against the production database, without the API server. It builds the same ZIP package as `format=package` ([3.2](#32-whats-in-the-package)), records the export in `fsma.fda_export_log` and adds an entry for the run to the audit log (`public.audit_logs`). Because it runs the same code on the same tables, it cannot help when the fault is in the export code or in the database.

### 9.1 Prepare

Work from a checkout of the commit that is deployed to production, so the code matches the database schema. (A commit from before the `Open Data Gaps` column fails at the script's imports, before anything is written.) From the repository root, install the production dependencies:

```bash
python3.11 -m venv .venv && .venv/bin/pip install --require-hashes -r requirements.lock
```

Set `DATABASE_URL` to the production PostgreSQL on Railway (not Supabase), using the application's runtime role `regengine`. Paste it at a silent prompt, then press Enter, so it stays out of the shell history:

```bash
read -rs DATABASE_URL && export DATABASE_URL
```

- A `*.railway.internal` host is reachable only inside Railway. From your machine, use the database's public (TCP proxy) host and port.
- In a URL you put together by hand, write an `@` inside the password as `%40`. Otherwise the connection error prints part of the password, so the script refuses a URL with a second `@`.
- The script runs the application's startup check for its `regengine` connection, the catalog check included. It refuses every other login, so neither the database's admin URL nor the `regengine_sysadmin` URL works. The catalog check compares row-level security, policies and privileges on a fixed set of tables with what the checked-out commit expects. A mismatch stops this script, as it stops the application from starting in production. The set does not include the export tables, which [5.1](#51-verify-rls-is-active) lists.
- A sealed Railway variable cannot be read back: keep the `regengine` password somewhere you can reach during an incident.
- If the production service sets `RULES_ENGINE_ENFORCE` or `CHAIN_VERIFY_READ_CANONICAL`, export the same values here. The package records the first, and the second selects the chain verifier.

### 9.2 Run the Export

Run it once per lot code, from the repository root. Replace the three values on the first line. Keep the quotes, and leave any apostrophe out of your name, which would break the quoting.

```bash
TENANT_ID='<tenant_id>' LOT_CODE='<lot_code>' OPERATOR='<your name>' \
PYTHONPATH="$PWD:$PWD/services" .venv/bin/python - <<'PY'
import hashlib
import os
import sys
import uuid
from datetime import datetime, timezone
from pathlib import Path

if not os.environ.get("DATABASE_URL"):
    sys.exit("DATABASE_URL is not set (see 9.1).")
if os.environ["DATABASE_URL"].count("@") > 1:
    sys.exit("Write an @ inside the database password as %40 (see 9.1).")

from sqlalchemy import text

from services.admin.app.audit import AuditLogger
from services.ingestion.app.fda_export.coverage import _enforce_kde_coverage_gate
from services.ingestion.app.fda_export.queries import _verify_chain_for_export, attach_open_gaps
from services.ingestion.app.fda_export_service import (
    _build_chain_verification_payload,
    _build_completeness_summary,
    _build_fda_package,
    _generate_csv,
    _rule_versions_for_events,
    _safe_filename_token,
)
from shared.cte_persistence import CTEPersistence
from shared.database import SessionLocal, check_rls_posture
from shared.tenant_context import set_rls_tenant_id

tenant_id = str(uuid.UUID(os.environ["TENANT_ID"]))  # one spelling, however it was typed
tlc = os.environ["LOT_CODE"]
operator = os.environ["OPERATOR"]
if operator.startswith("<") or not operator.strip():
    sys.exit("Set OPERATOR to your name: it is recorded in the audit log.")
start = os.environ.get("START_DATE") or None
end = os.environ.get("END_DATE") or None
include_pii = True  # keeps location names; the API redacts them by default

if check_rls_posture(expected_role="regengine") != "enforced":
    sys.exit("DATABASE_URL did not pass the row-level security check for the regengine role (see 9.1).")

set_rls_tenant_id(tenant_id)  # applies the tenant to every transaction below
db = SessionLocal()
persistence = CTEPersistence(db)
events = persistence.query_events_by_tlc(tenant_id=tenant_id, tlc=tlc, start_date=start, end_date=end)
if not events:
    sys.exit(f"No records for lot {tlc!r}. Check TENANT_ID, LOT_CODE and any dates.")

generated_at = attach_open_gaps(db, tenant_id, events)
csv_content = _generate_csv(events, include_pii=include_pii)
csv_hash = hashlib.sha256(csv_content.encode("utf-8")).hexdigest()
chain = _verify_chain_for_export(persistence, db, tenant_id)
completeness = _build_completeness_summary(events)
gate_bypassed = _enforce_kde_coverage_gate(
    completeness_summary=completeness,
    allow_incomplete=os.environ.get("ALLOW_INCOMPLETE") == "1",
    identity={"user_id": operator, "request_id": None},
    tenant_id=tenant_id,
    export_scope=f"tlc:{tlc}",
)

# The export log row and the audit log entry commit together. Without them there is no package.
export_id = persistence.log_export(
    tenant_id=tenant_id,
    export_hash=csv_hash,
    record_count=len(events),
    query_tlc=tlc,
    query_start_date=start,
    query_end_date=end,
    generated_by=f"manual_emergency_export:{operator}",
    export_type="fda_spreadsheet_package",
    include_pii=include_pii,
    generated_at=generated_at,
)
# log_export keeps one row for identical exports, so each run is also recorded here.
# Writes for the tenant hold the same lock as the audit log, so do not wait for ever.
db.execute(text("SET LOCAL lock_timeout = '60s'"))
audit_id = AuditLogger.log_event(
    db,
    tenant_id=uuid.UUID(tenant_id),
    event_type="fda.export.manual",
    action="export",
    event_category="data_access",
    resource_type="fda_export_log",
    resource_id=export_id,
    metadata={
        "actor_label": operator,
        "traceability_lot_code": tlc,
        "start_date": start,
        "end_date": end,
        "record_count": len(events),
        "export_hash": csv_hash,
        "include_pii": include_pii,
        "coverage_gate_bypassed": gate_bypassed,
        "chain_verified": chain.valid,
    },
)
if audit_id is None:
    db.rollback()
    sys.exit("Could not write the audit log entry, so there is no package.")
db.commit()

chain_payload = _build_chain_verification_payload(
    tenant_id=tenant_id,
    tlc=tlc,
    events=events,
    csv_hash=csv_hash,
    chain_verification=chain,
    completeness_summary=completeness,
    include_pii=include_pii,
)
package, meta = _build_fda_package(
    events=events,
    csv_content=csv_content,
    csv_hash=csv_hash,
    chain_payload=chain_payload,
    completeness_summary=completeness,
    tenant_id=tenant_id,
    tlc=tlc,
    query_start_date=start,
    query_end_date=end,
    include_pii=include_pii,
    rule_versions=_rule_versions_for_events(db, tenant_id, events),
    coverage_gate_bypassed=gate_bypassed,
)
stamp = datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S")
path = Path(f"fda_traceability_package_{_safe_filename_token(tlc)}_{stamp}.zip")
path.write_bytes(package)

print("Package:      ", path.resolve())
print("Records:      ", len(events))
print("CSV hash:     ", csv_hash)
print("Package hash: ", meta["package_hash"])
print("Export log id:", export_id)
print("Audit log id: ", audit_id)
print("KDE coverage: ", completeness["required_kde_coverage_ratio"])
print("Chain:        ", "VERIFIED" if chain.valid else "UNVERIFIED")
if not chain.valid:
    sys.exit("\n".join(["Do not submit: see Section 8.", *chain.errors[:10]]))
PY
```

Optional variables, set the same way as `TENANT_ID`:

| Variable | Effect |
|----------|--------|
| `START_DATE`, `END_DATE` | `YYYY-MM-DD` bounds, as on the API |
| `ALLOW_INCOMPLETE=1` | Export although required-KDE coverage is below 80%. The package records the bypass |

The package includes location names (`include_pii=True`). The API redacts them unless the request passes `include_pii=true`.

The script writes no package if no records match, if required-KDE coverage is below 80% without `ALLOW_INCOMPLETE=1`, if the open data gaps cannot be read, or if the export log row or the audit log entry cannot be written. The audit log entry waits up to 60 seconds for a write that is still open for the tenant. After that the script stops with a `lock timeout` error; run it again once that write has finished.

### 9.3 Check the Result

- The package is `fda_traceability_package_<lot>_<timestamp>.zip` in the repository root (ZIP files are git-ignored).
- If the chain is `UNVERIFIED`, do not submit the package. Go to [Section 8](#8-emergency-data-integrity-failure).
- The record count can differ from a count of the lot's rows in `fsma.cte_events`: the export follows transformation links to other lots and leaves out rejected events.
- The `fsma.fda_export_log` row has `generated_by` = `manual_emergency_export:<OPERATOR>`. If an earlier package export had the same lot, dates and CSV, the script prints that row's id and adds none, as the API does, and the row keeps its earlier `generated_by`.
- Each run that passes the checks also adds an `fda.export.manual` entry to `public.audit_logs`, a repeat of an earlier export included. It is committed just before the package is built and holds the operator's name (`actor_label`), the time and the export log id.
- Afterwards, run `unset DATABASE_URL`.

---

## 10. Post-Submission Checklist

- [ ] Export audit log entry exists (`GET /api/v1/fda/export/history`)
- [ ] Hash chain verification passed (`verify_chain()` returned `valid: true`)
- [ ] Tenant isolation confirmed (RLS check passed)
- [ ] All blocking defects resolved (or force-submitted with documented justification)
- [ ] Both required signoffs obtained (`scope_approval` + `final_approval`)
- [ ] Package hash recorded for tamper detection of the submitted artifact
- [ ] If the Section 9 script was used, its export appears in `fda_export_log` and each run has an `fda.export.manual` entry in `audit_logs` (the script writes both)
- [ ] Deadline monitor shows the case status as `submitted`
- [ ] Postmortem scheduled if any failures occurred during the process

---

## 11. Reference: Key Files and Endpoints

### Endpoints

| Endpoint | Method | Service | Purpose |
|----------|--------|---------|---------|
| `/api/v1/fda/export` | GET | Ingestion (8000) | Generate FDA export for a TLC |
| `/api/v1/fda/export/all` | GET | Ingestion (8000) | Export all events (limit 10K) |
| `/api/v1/fda/export/history` | GET | Ingestion (8000) | Export audit log |
| `/api/v1/fda/export/verify` | POST | Ingestion (8000) | Verify export integrity |
| `/api/v1/requests` | POST | Ingestion (8000) | Create request case |
| `/api/v1/requests/{id}/blockers` | GET | Ingestion (8000) | Check blocking defects |
| `/api/v1/requests/{id}/submit` | POST | Ingestion (8000) | Submit FDA package |
| `/api/v1/requests/{id}/signoffs` | POST | Ingestion (8000) | Add required signoff |
| `/api/v1/requests/deadlines` | GET | Ingestion (8000) | Check all deadline statuses |

### Source Files

| File | What It Does |
|------|-------------|
| `services/ingestion/app/fda_export/router.py` | HTTP endpoints for FDA export |
| `services/ingestion/app/fda_export_service.py` | CSV/PDF/ZIP generation, FDA column spec, completeness analysis |
| `services/ingestion/app/request_workflow_router.py` | Request lifecycle endpoints (blockers, submit, signoffs) |
| `services/shared/request_workflow/assembly.py` | `check_blocking_defects()` (7 checks), `add_signoff()`, `check_deadline_status()` |
| `services/shared/request_workflow/submission.py` | `submit_package()` with force override |
| `services/shared/cte_persistence.py` | `verify_chain()`, `verify_chain_merkle()`, `query_events_by_tlc()`, `log_export()` |
| `services/shared/audit_logging.py` | `AuditIntegrity.verify_chain()` (HMAC-SHA256), `AuditLogger` |
| `services/shared/canonical_event.py` | `TraceabilityEvent` model, normalization functions |
| `services/shared/exception_queue.py` | `ExceptionQueueService` for blocking exception management |
| `services/shared/identity_resolution.py` | `IdentityResolutionService` for entity disambiguation |
| `services/scheduler/main.py` | 5-minute `check_request_deadlines()` cron |
| `services/scheduler/app/compliance_integration.py` | FDA recall alert matching (3-tier: lot code, supplier, FTL keyword) |

### Database Tables

| Table | Role in Recall |
|-------|----------------|
| `fsma.cte_events` | Canonical traceability events (source of truth) |
| `fsma.cte_kdes` | Key Data Elements per event |
| `fsma.hash_chain` | SHA-256 chain (sequence_num, event_hash, previous_chain_hash, chain_hash) |
| `fsma.request_cases` | FDA request lifecycle (10-stage state machine) |
| `fsma.request_signoffs` | Required approvals (scope_approval, final_approval) |
| `fsma.rule_evaluations` | Compliance rule results per event |
| `fsma.exception_cases` | Blocking exceptions requiring resolution |
| `fsma.identity_review_queue` | Ambiguous entity matches (>= 85% confidence) |
| `fsma.fda_export_log` | Audit trail of all exports |
| `fsma.compliance_alerts` | FDA recall/warning alerts matched to tenants |

### Hash Chain Formula

```
event_hash   = SHA-256(event_id | event_type | tlc | product | qty | uom | gln | location | timestamp | json(kdes))
chain_hash   = SHA-256(previous_chain_hash | event_hash)     -- or SHA-256('GENESIS' | event_hash) for first entry
```

Implementation: `compute_event_hash()` and `compute_chain_hash()` in `services/shared/cte_persistence.py:115-149`.
