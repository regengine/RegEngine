# Cloudflare R2 provisioning runbook

Unblocks the `/v1/ingest/{url,file,direct,regulation}` endpoints (currently
returning 503 per #2348 because `OBJECT_STORAGE_*` env vars are unset).
The `/api/v1/webhooks/ingest` quickstart path does NOT depend on R2 for
plain event posts — it ingests events directly without document storage.

File uploads are different. An upload that carries a source file (CSV
template import, EDI file, supplier-remediation manifest) stores its bytes
in the `partner-uploads` bucket through the same `OBJECT_STORAGE_*`
credentials (`partner_file_storage.PARTNER_UPLOADS_BUCKET`). In production
such an upload returns 503 while object storage is unconfigured, and 500 if
the credentials are set but cannot write to `partner-uploads`. Step 1
therefore provisions both buckets.

## Prereqs

- Cloudflare account with R2 enabled (one-time, requires billing on file)
- Railway CLI authenticated to `RegEngine-Prod`
- DPA / Trust subprocessor disclosure: **already current** ([trust/page.tsx:415](frontend/src/app/trust/page.tsx#L415), [dpa/page.tsx:115](frontend/src/app/dpa/page.tsx#L115)). No customer-notice clock to manage — disclosure landed ahead of provisioning per PR sequence in `project_session_2026_05_13.md`.

## Step 1 — Cloudflare console

1. Cloudflare dashboard → R2 → Create bucket.
   - Name: `regengine-ingest-raw` (matches `s3_utils.RAW_INGEST_BUCKET`)
   - Location: Automatic (R2 picks)
   - No public access (default)
2. Create a second bucket the same way.
   - Name: `partner-uploads` (matches `partner_file_storage.PARTNER_UPLOADS_BUCKET`)
   - Location: Automatic
   - No public access (default). Do not attach a public domain or enable
     the `r2.dev` URL: this bucket holds partner files.
   - Do this by hand. The backend tries to create a missing bucket on its
     first write, but an Object Read & Write token cannot create buckets.
   - The `partner-uploads` bucket in
     `supabase/migrations/20261028100010_partner_uploads_bucket.sql` is a
     Supabase Storage bucket. It creates nothing on R2. The backend writes
     to the endpoint in `OBJECT_STORAGE_ENDPOINT_URL` only.
3. R2 → Manage R2 API Tokens → Create API Token.
   - Permissions: **Object Read & Write** (the retention job also deletes
     objects in `partner-uploads`; Object Read & Write covers delete)
   - Specify buckets: `regengine-ingest-raw` **and** `partner-uploads`
   - TTL: no expiration (rotate manually)
   - A token that already exists and is scoped to `regengine-ingest-raw`
     alone must be edited to add `partner-uploads`, or replaced, **before**
     the release that writes uploads to `partner-uploads` is deployed.
     Otherwise every file upload fails with 500.
4. Copy the four values shown ONCE:
   - Access Key ID
   - Secret Access Key
   - Endpoint (looks like `https://<account-id>.r2.cloudflarestorage.com`)
   - Account ID (used to construct the endpoint if not shown directly)

## Step 2 — Set Railway env vars

```bash
railway link --project RegEngine-Prod --environment production
railway service RegEngine

# Set all four — Railway prompts before applying
railway variables set OBJECT_STORAGE_ENDPOINT_URL="https://<account-id>.r2.cloudflarestorage.com"
railway variables set OBJECT_STORAGE_REGION="auto"
railway variables set OBJECT_STORAGE_ACCESS_KEY_ID="<from step 1>"
railway variables set OBJECT_STORAGE_SECRET_ACCESS_KEY="<from step 1>"
```

Railway auto-redeploys after env changes. Watch the deploy with
`railway logs --follow`.

## Step 3 — Verify

```bash
# Confirm vars are set (values masked)
railway variables --json | python3 -c "import json,sys,re; v=json.load(sys.stdin); p=re.compile(r'OBJECT_STORAGE',re.I); print({k: '***SET***' if v[k] else '<empty>' for k in v if p.search(k)})"

# Hit the live endpoints (the smoke script defaults to localhost, so the
# production base must be set explicitly, with --allow-production)
REGENGINE_API_BASE=https://regengine.co/api/ingestion REGENGINE_API_KEY=rge_live_... ./scripts/smoke_test_ingest.sh --allow-production
```

Expected: all `/v1/ingest/*` endpoints return 200 (not 503). The smoke
test script already encodes this — exit 0 means provisioning succeeded.
A localhost pass does not count for this step: without REGENGINE_API_BASE
and --allow-production the script probes the operator laptop, not Railway.

The smoke script does not write to `partner-uploads`. To check that
bucket, upload one synthetic CSV through a file-upload path in staging
(never a real partner file) and confirm a `public.partner_files` row with
`storage_bucket = 'partner-uploads'` and no `s3_put_failed` line in the
logs.

## Step 4 — Lifespan probe

On startup, [s3_utils.is_object_storage_configured](services/ingestion/app/s3_utils.py#L40) is logged by
the FastAPI lifespan. Look for the `object_storage_not_configured` warning
to disappear from logs after redeploy.

## Rollback

If R2 misbehaves and you need to revert to the 503 gate:

```bash
railway variables remove OBJECT_STORAGE_ACCESS_KEY_ID
railway variables remove OBJECT_STORAGE_SECRET_ACCESS_KEY
```

The endpoints return 503 (not 500) automatically — no code rollback
needed. See #2348.

## Cost guard

R2 has no egress fees but charges per Class A/B operation and storage.
For pilot scale (≤ 100 documents/day, ≤ 10 GB total), expect <$1/month.
Set a Cloudflare billing alert at $50/month as a safety net.
