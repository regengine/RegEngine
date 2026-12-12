# Traceability file intake

How CSV, EPCIS, and EDI intake turn a file into FSMA Critical Tracking Events.
All three are on the production router allowlist (`csv`, `edi`,
`epcis_ingestion` in `server/router_policy.py`). Tenant identity comes from
the authenticated principal. A caller-supplied tenant id is only an
assertion and must match that principal.

| Surface | Route | Permission | What it emits |
| --- | --- | --- | --- |
| Partner CSV | `POST /api/v1/ingest/csv` | `webhooks.ingest` | One CTE per data row. Rejected rows stay in the response; a file with no valid rows is HTTP 400 |
| Excel workbook on the CSV route | `POST /api/v1/ingest/csv` | `webhooks.ingest` | `.xlsx` is converted to CSV text, then the existing CSV path runs |
| EPCIS 2.0 upload on `/ingest` | `POST /api/v1/epcis/events`, `/events/batch`, `/events/xml` | tenant context (`require_tenant_context`) | The dashboard tab posts JSON or XML to those routes |
| ASN and receiving advice lines | `POST /api/v1/ingest/edi` and `POST /api/v1/ingest/edi/document` | `edi.ingest` | X12 856 and 861, one CTE per item line |
| Warehouse advices | `POST /api/v1/ingest/edi/document` | `edi.ingest` | X12 944 and 945, one CTE per item line |
| Purchase order and invoice | `POST /api/v1/ingest/edi/document` | `edi.ingest` | X12 850 and 810 parse, then return 422: they have no ship date or shipping locations, so nothing is stored |

`POST /api/v1/ingest/edi` accepts a single 856 transaction set. 861, 944,
945, 850, and 810 belong on `/document`.

A non-persisting read of the same CSV or workbook is
`POST /api/v1/ingest/csv/diagnostic`. See
[JEV_PILOT_DIAGNOSTIC.md](JEV_PILOT_DIAGNOSTIC.md).

## Partner CSV row outcomes

`parse_csv_rows` in `services/ingestion/app/csv_templates.py` is the row
parser for a `.csv` upload and for the CSV text produced from an `.xlsx`
workbook. Workbook limits in the next section are applied first. The
converter writes comma-separated text (`csv.writer`), so the delimiter
check below does not see Excel's own storage. Excel date cells become
`YYYY-MM-DD` before this parser.

When at least one row becomes an event, those events are persisted and
the other rows are reported on the same response. The success body always
includes `row_disposition_log`. When no row becomes an event and the
parser recorded errors, the route is HTTP 400, nothing is stored, and
the body includes `row_disposition_log` when the log is non-empty. A
file with no data rows and no parse errors is HTTP 400 with the string
`CSV contained no data rows` and no log. The same empty case on a workbook
that produced formula warnings is HTTP 400 with `kde_warnings` and still
no disposition log.

Each physical data row has one exclusive outcome: `accepted` (reason
`ingested`), `rejected`, or `skipped`. A `flagged` entry is an extra
observation on that row. It does not replace the exclusive outcome.
Cell values are not copied into the log.

### File-level rejects

These return HTTP 400. No row is ingested.

| Condition | `reason` |
| --- | --- |
| Header line where semicolon, tab, or pipe occurs more often than commas, and at least once | `wrong_delimiter` |
| Two columns normalize to the same name | `duplicate_column` |
| First line has no column names | `missing_header` |
| Unclosed quote, CR-only line endings, or a field over the `csv` module size limit | `unreadable_csv` |
| Header cannot supply lot, quantity, unit, or event date | `missing_required_columns`, plus one `missing_column` per field |

Partner ingest is comma-separated. Re-export as CSV (comma), or replace
the delimiter. The missing-column error names the accepted aliases and,
when a present header is a near miss, a suggestion. A suggestion requires
both a similarity ratio of at least 0.85 and an edit distance of at most
2. `cte_type` is not a file-level required column. A file without it
fails later, per row. On this missing-column reject, rows past the 500-row
cap are `rejected` / `missing_required_columns`, not skipped.

`services/ingestion/app/gap_reasons.py` writes the reason sentence.
A known CTE cites 21 CFR Part 1 Subpart S. Shipping paragraph numbers
are added only for the shipping field names in that module, so an empty
ship date is `21 CFR 1.1340(a)(6)`. The file-level column name
`event_date` is not one of those names, so a missing date column cites
`21 CFR 1.1340(a)` with no paragraph. An unknown or empty CTE string
says the field is required by the application intake schema. Ingest
does not use the retailer wording. That wording is only for Albertsons
ASN fields inside `score_shipping_readiness`.

### Row rejects and skips

| Situation | Disposition | `reason` |
| --- | --- | --- |
| Blank physical line | skipped | `blank_physical_line` |
| Blank data row | skipped | `blank_row` |
| First cell starts with `#` | skipped | `comment_row` |
| More fields than the header, and one of the extras is non-blank. A trailing comma is ignored | rejected | `extra_fields` |
| Numeric date with both parts ≤ 12 and not equal (`05/06/2026`) | rejected | `ambiguous_date` |
| Empty or unreadable date | rejected | `bad_date` |
| Value in a real CTE column is not a known CTE | rejected | `unknown_cte_type` |
| No CTE on the row and none on the upload | rejected | `missing_cte_type` |
| Unit cell empty | rejected | `missing_unit_of_measure` |
| Quantity empty | rejected | `missing_quantity` |
| Quantity not numeric, not finite, or not greater than 0 | rejected | `bad_quantity` |
| Lot shorter than 3 characters | rejected | `bad_tlc` |
| GLN fails the check digit (`STRICT_GLN_VALIDATION` defaults to true) | rejected | `invalid_gln` |
| Input quantities cannot be aligned with input lots | rejected | `bad_input_quantities` |
| Data row 501 (`MAX_CSV_ROWS` is 500) | rejected | `row_limit_exceeded` |
| Rows after that, when the header itself was acceptable | skipped | `row_limit_overflow` |
| Unread tail past the cap that the parser cannot count | rejected | `unreadable_overflow_tail` |
| Ingest duplicate in the same file (same CTE, TLC, timestamp, and location) | rejected | `duplicate` |
| Rules-engine reject. Only when `RULES_ENGINE_ENFORCE` is `cte_only` or `all`. The default `off` does not reject | rejected | `rule_violation` |
| Other ingest rejection, including a missing required KDE | rejected | `ingest_rejected` |

Use `YYYY-MM-DD`. `05-05-2026` is not ambiguous, because both orders are
the same day. ISO timestamps and dates with a day greater than 12 are
parsed. An unreadable date does not become `1970-01-01`. Rows stored
before that change may still carry that placeholder.

A guessed column whose value is not a CTE is `flagged` /
`mapped_cte_not_recognized`, and the upload's `cte_type` is used. A row
with no CTE of its own is `flagged` / `cte_type_from_upload` when the
form supplied one. An applied header suggestion is `flagged` /
`header_guess_applied`; the cell value is omitted from the log. A parsed
date that needed a guess is `flagged` / `date_guessed`. Lot codes with
`O` or `I` next to a digit, and all-letter lots longer than 3 characters,
are `flagged` (`lot_code_possible_character_swap`, `lot_code_no_digits`)
and still ingest. Location abbreviations and mapped units are flagged
(`location_normalized`, `unit_normalized`) and the normalized value is
what is stored. An unrecognized column is flagged once
(`unrecognized_column`, `row_number` 0) and its values are kept as KDEs.
A receiving row whose same-lot shipping row was rejected is `flagged` /
`broken_shipment_link`. That flag does not reject the receiving row.

### KDE warnings are not the final disposition

`_validate_kde_completeness` records missing KDEs on `kde_warnings` and
still builds the event. `ingest_events` then runs
`_validate_event_kdes` in
`services/ingestion/app/webhook_router_v2/validation.py`.

`shared.rules.ftl.is_ftl_food` decides whether that list applies:

- `false` when `ftl_covered` is false, or a category string was sent and
  it is not an FTL category. The required-KDE list is skipped.
- `true` when the product is explicitly on the FTL.
- `null` when the row carries no FTL hint. The required-KDE list still
  applies. A partner file that omits `ftl_covered` is in this case.

A miss rejects the event. The disposition reason is `ingest_rejected`,
and the warning text is attached to that entry. The list is
`REQUIRED_KDES_BY_CTE` in `services/ingestion/app/webhook_models.py`.
Initial packing also requires harvest-location phone and address, a
human-readable growing area or field name, and an explicit `cooled`
yes/no. Cooling location and cooling date are required only when
`cooled` is yes.

A transformation `inputs` list that has a lot, a quantity, and a unit
on every input satisfies the contract-v3 quantity KDEs. Those KDEs are
still named `input_quantities` and `input_units_of_measure` on
`REQUIRED_KDES_BY_CTE`. A transformation that names input lots and omits
quantities is flagged `missing_input_quantity_data` and still parses.

`dry_run_shipping_csv` and `score_shipping_readiness` in
`services/ingestion/app/supplier_readiness/shipping.py` reuse
`missing_field_reason` and score `pass`, `gap`, or `failure`. They do
not ingest, and they are not mounted on a route. Buyer fields GTIN, PO
number, SSCC, and product date are labeled "asked for by the retailer
(Albertsons ASN field list)", not as a 21 CFR requirement.

## Excel `.xlsx` on `POST /api/v1/ingest/csv`

`services/ingestion/app/shared/xlsx_rows.py` turns the workbook into the CSV
text a "Save as CSV" would produce. `parse_csv_rows`, Jev header and
file-CTE suggestions, row validation, and persistence then run unchanged.
The ingestion run keeps the original workbook bytes. When the form `source`
is left at its default `csv_upload`, the recorded source becomes
`xlsx_upload`.

```bash
curl -X POST "$BASE/api/v1/ingest/csv" \
  -H "X-RegEngine-API-Key: $REGENGINE_API_KEY" \
  -F "file=@events.xlsx;type=application/vnd.openxmlformats-officedocument.spreadsheetml.sheet" \
  -F "sheet_name=Shipping" \
  -F "cte_type=shipping"
```

`cte_type` is optional when the sheet has a `cte_type` or `event_type`
column, same as CSV. `sheet_name` selects a worksheet. Omit it to read the
first sheet. A name that is not in the workbook is HTTP 400 and the detail
lists the sheet names.

### What is read

- The first non-empty row is the header. Fully empty rows are skipped.
- At most 200 columns. More is HTTP 400.
- At most 500 data rows (`MAX_CSV_ROWS`). One extra data row is still read
  so the CSV parser can report the row-limit error.
- The reader stops after 20,000 scanned rows, blanks included. Cells past
  that window are not read and do not raise their own error.
- The upload itself is capped at 5 MB (`MAX_CSV_FILE_SIZE_BYTES`). The
  declared uncompressed size of the xlsx zip is capped at 100 MB before
  openpyxl opens it.
- Dates at midnight with no timezone become `YYYY-MM-DD`. Other datetimes
  become ISO 8601. Booleans become `TRUE` / `FALSE`. Whole-number floats
  become integers (`10.0` becomes `10`).
- Formula cells are read with `data_only=True`. Only Excel's last cached
  value is kept. A formula with no cached value is blank, and the response
  `kde_warnings` names the cells (up to 20, then a count). Recalculate and
  save in Excel, then upload again. Files written by libraries that never
  store a cached value hit this on every formula cell.

### What is rejected

| Upload | Status | Detail |
| --- | --- | --- |
| `.xls`, `.xlsm`, `.xlsb`, `.xltm`, macro content type, or a zip that contains `xl/vbaProject.bin` | 415 | Save as `.xlsx` (Excel Workbook) or CSV UTF-8 |
| Not a zip, a bad package, or a password-protected workbook | 400 | Same save-as guidance |
| Declared uncompressed size over 100 MB, or more than 200 columns | 400 | Named limit |

An `.xlsx` file name always selects the workbook reader. The OOXML content
type selects it only when the bytes start with ZIP magic (`PK`), so a CSV
sent with a wrong content type stays on the CSV decoder. The generic
`application/vnd.ms-excel` type does not select the workbook reader: Windows
browsers send it for ordinary `.csv` files.

Inbound email does not accept workbooks. That channel still requires a
`.csv` attachment. See
[EMAIL_INGESTION.md](EMAIL_INGESTION.md).

## EPCIS 2.0 on the dashboard ingest page

`/ingest` has an EPCIS 2.0 tab (`frontend/src/app/ingest/page.tsx`).
`frontend/src/lib/epcis-upload.ts` chooses the route. The API key is stored
first, the same way as a CSV upload, and the browser proxy sends it. The
tab does not pass `mode`.

| File | Request |
| --- | --- |
| EPCIS 2.0 JSON document (`epcisBody.eventList`) | `POST /api/v1/epcis/events/batch` with `{ "events": [ ... ] }` |
| JSON array of event objects | same batch route |
| One JSON event object | `POST /api/v1/epcis/events` |
| `.xml` | `POST /api/v1/epcis/events/xml` with the file text and `Content-Type: application/xml` |

Validate-only calls `POST /api/v1/epcis/validate` once per JSON event and
does not ingest. XML has no validate-only path; the tab tells the operator
to ingest the XML file directly.

Empty documents, empty arrays, and non-JSON text fail in the browser. No
request is sent.

### All or nothing, by default

CSV ingest keeps the good rows and reports the bad ones. EPCIS batch and
XML default to atomic mode (`EPCIS_BATCH_TRANSACTIONAL` defaults to true in
`services/ingestion/app/epcis/persistence.py`):

- Every event is validated first. Any failure is HTTP 400
  `batch_validation_failed`. Nothing is persisted. The detail lists
  per-event errors.
- If persistence fails mid-batch, the transaction rolls back and the
  response is HTTP 400 `batch_persistence_failed`.
- `?mode=partial`, or `EPCIS_BATCH_TRANSACTIONAL=false`, restores per-event
  processing and HTTP 207 when some events succeed. The dashboard does not
  send `mode`, so a tab upload follows the server default.

The consolidated app also rejects bodies over 10 MB
(`RequestSizeLimitMiddleware` in `server/main.py`). The XML route applies
the same 10 MB cap while reading the body. The tab's helper text says
5 MB; that label is stricter than the API cap, and the page does not
enforce it before the request.

A single-event POST is one event: HTTP 201, or the validation error for
that event. It is not a batch.

## X12 856 and 861, one CTE per item line

An 856 ship notice and an 861 receiving advice used to collapse every item
line into one event and add the quantities under one traceability lot code.
Both routes now keep each line. A failure on any line rejects the
interchange. 850 and 810 are unchanged: each ST/SE set is still one event,
and PO1 or IT1 quantities on that set are summed.

| | 856 ship notice | 861 receiving advice |
| --- | --- | --- |
| CTE | shipping | receiving |
| Item line | One CTE per SN1. SLN is not a CTE. | One CTE per RCD. SLN is not a CTE. |
| Quantity | SN102. Must be a finite number above 0 when the element is present. | RCD02, same rule |
| Unit | SN103, X12 element 355 | RCD03 |
| Lot | LIN `LT`, a `REF*LT` on that line, or an SLN `LT` pair | same |
| Product | LIN qualifiers `SK`, `UP`, `EN`, `VP`, `BP`, else PID05 | same |
| Date | BSN03, with BSN04 time when present | BRA02. BRA01 is the advice number. A purpose-code-first BRA (`BRA*00*...*date`) is HTTP 400 `invalid_edi_date`. |
| Parties | Ship-from is N1 `SF`, `SU`, or `SH`. Ship-to is N1 `ST`, `BT`, or `OB`. | Ship-from is the same. The receiving location uses the ship-to codes. |

A LIN before the quantity segment fills the next SN1 or RCD. A LIN after a
quantity segment that still has no product and no lot fills that line. A
later LIN starts the next item. PID text and `REF*LT` attach to the open
line, or to the draft when no line is open yet.

The line lot is the event TLC, copied verbatim. A GTIN or UPC on the line
does not prefix it. A line with no lot uses the required form field
`traceability_lot_code`. A lot that fails TLC format is HTTP 422
`fsma_validation_failed`, including a one-character lot. Two lines that
share a lot both persist. `edi_line_index` on the KDEs separates them.

N104 is stored as the location id whether or not N103 is `UL`. The event
`location_gln` is set only when that id is a 13-digit GS1 GLN with a valid
check digit. The 856 event location is the ship-from GLN. The 861 event
location is the receiving-location GLN.

The event timestamp is the source date in UTC. BSN04 is the time of day
when that element is present. A missing, unparseable, or future date is
HTTP 400 before the interchange number is reserved. See
[Event time](#event-time).

A stored EDI document is retained verbatim. Its `fsma.ingestion_runs` row has
source system `edi`, its bytes are in `fsma.manifest_blobs`, and each event
carries the run id.

A logged rejection is written to `fsma.edi_rejections` before its `rejection_id`
is returned. If that write fails, the response is HTTP 503 and no id is issued,
so retry the document.

Deploy Alembic v146 (`056ffd2f8045`) before the application. Until it is
applied the table does not exist, so every logged rejection is that 503
instead of its own answer. Documents that store are not affected. The table
holds each rejection's errors and the fields extracted from the document,
under forced RLS. The runtime role has SELECT and INSERT only, so the
application cannot change or remove a recorded rejection.

On `POST /api/v1/ingest/edi`, a line the event model refuses, such as a lot
code under three characters, is HTTP 422 `edi_invalid_event`. It's logged like
other rejections, and the ISA13 is freed for the corrected resend.
`quantity_override`, `unit_of_measure_override`, and `product_description` count
as the line's values during FSMA validation on `/document`.

### EDI response `status`

Both EDI routes return HTTP 201 once a document reaches `ingest_events`,
even if no event was stored. Read `status`, not the HTTP code:

| `status` | Stored | Where the errors are |
| --- | --- | --- |
| `accepted` | Every event | None |
| `partial` | Some events | `ingestion_result.events[]`, `status` and `errors` per event |
| `rejected` | Nothing | `ingestion_result.events[]`, or `rejection` for `?strict=false` |

`ingestion_result` and `rejection` are never both set. An interchange is
stored completely or not at all, so one rejected event leaves `accepted`
at 0 and `status` is `rejected`. `partial` is the status when some events
stayed stored. A stored shipping event can still list `open_gaps`.
`accepted` means the event was written, including one stored without a
TLC source reference.

A document refused before `ingest_events`, such as one missing a required
KDE, is an HTTP 4xx with an error body and has no `status`.

### `POST /api/v1/ingest/edi` (856 only)

One ST/SE set. A second set is HTTP 422 `multiple_transaction_sets`. The
error text still says `/document` emits one CTE per ST/SE pair. For 856
and 861, `/document` emits one CTE per item line.

Required segments are ISA, GS, ST, BSN, HL, SE, GE, and IEA. A missing
segment is HTTP 422 and names it. A BSN segment whose date element is
empty is HTTP 400 `missing_edi_date`, not a placeholder of today's date
and not `edi_856_missing_required_kdes`. Each line must carry a positive
quantity, a recognized unit, and a product id or description. The set
must carry a ship-from name and a ship-to name. A miss on those fields
is HTTP 422 `edi_856_missing_required_kdes`, the rejection is logged,
and nothing is persisted. The route does not fill quantity `1.0`, unit
`units`, product `EDI 856 Shipment`, or an unknown location.

X12 856 does not say who assigned the lot code, so the
`tlc_source_reference` form field is the only way to send it
(§1.1340(a)(7)). The route does not derive it from the ship-from party: a
pass-through distributor ships lots it did not assign. A shipment sent
without the field, or with a blank value, is stored with an open data gap,
and the event result lists `tlc_source_reference` under `open_gaps`. One
value cannot cover several lots: the field on a document that ships more
than one lot is HTTP 422 `edi_tlc_source_reference_with_multiple_lots`.
`/document` applies both rules to every 856 and 945 set, including with
`?strict=false`. A receipt (861 or 944) must carry the field: without it
the response is HTTP 422 `edi_<set>_missing_required_kdes`.

A set with no reference document (no `REF` `BM`, `SI`, `CN`, `PO`, or
`PK`, and no ASN number) is HTTP 422 `edi_856_missing_required_kdes`. Each
of these 422 rejections is logged, and the ISA13 is not reserved, so the
corrected resend is not a 409 replay.

`product_description`, `quantity_override`, `unit_of_measure_override`,
`ship_from_location_override`, and `ship_to_location_override` apply to
every line. More than one SN1 plus any of those fields is HTTP 422
`edi_overrides_with_multiple_line_items`.

A success body reports `extracted.event_count`. `extracted.quantity` and
`extracted.unit_of_measure` describe the first line. The response
`traceability_lot_code` is the first event's TLC.

### `POST /api/v1/ingest/edi/document`

856 and 861 join 944 and 945 as line-level sets. The same interchange
rules below apply: one transaction-set type, GE01 must match the ST/SE
count, and any FSMA failure keeps the whole interchange out of the
canonical stream.

An 856, 861, 944 or 945 on this route needs a positive quantity, a
recognized unit and a product on every line, plus the set's party names.
Anything missing or bad is HTTP 422 `edi_<set>_missing_required_kdes`
before the ISA13 is reserved, so a corrected resend is not a replay.

A recognized unit is an element-355 code this route maps (`CA` and `CS`
cases, `CT` cartons, `BX` boxes, `BG` bags, `LB` lbs, `KG` kg, `EA`
each, `UN` units, `PL` pallets, `PC` and `PK` pieces), a tolerated
non-X12 alias (`CAS`, `CTN`, `BOX`, `LBR`, `KGM`), or a value that is
already an FSMA unit name (`cases`, `cartons`, `lbs`, and the rest of
`VALID_UNITS_OF_MEASURE`). None of these are synthesized: a blank unit
is rejected rather than stored as `units`, and a set with no SN1 or RCD
is rejected rather than stored with quantity `1.0`.

Header KDEs are copied onto every line. 856 copies the ASN number
(BSN02), the carrier, and the reference document (`REF` `BM`, `SI`,
`CN`, `PO`, or `PK`, else the ASN number). The carrier is TD503, the
carrier identification code. TD505 routing text is used only when TD503
is empty. TD502 is the identification-code qualifier and is not stored
as the carrier. 861 copies the advice number,
the PO when `REF*PO` is present, the condition code (RCD05), and the
reference document (`PO`, `BM`, or `SI`, else the advice number).

`extracted.event_count` and `extracted.events` list one summary per line
(`line_index`, lot, quantity, TLC). `extracted.submitted_traceability_lot_code`
echoes the form field. The response `traceability_lot_code` is the first
event's TLC.

```bash
curl -X POST "$BASE/api/v1/ingest/edi/document" \
  -H "X-RegEngine-API-Key: $REGENGINE_API_KEY" \
  -H "X-Partner-ID: $PARTNER_ID" \
  -F "file=@asn_856.edi;type=application/edi-x12" \
  -F "tlc_source_reference=$TLC_SOURCE_GLN_OR_REFERENCE" \
  -F "traceability_lot_code=FALLBACK-TLC-WHEN-A-LINE-HAS-NO-LOT" # pragma: allowlist secret
```

## X12 944 and 945 on `POST /api/v1/ingest/edi/document`

The document route auto-detects the transaction set. Supported sets are
856, 850, 810, 861, 944, and 945. 944 is a receiving CTE (warehouse stock
transfer receipt advice). 945 is a shipping CTE (warehouse shipping
advice). 944 and 945 produce one CTE per item line, and a failure on any
line rejects the interchange. 850 and 810 stay one event per ST/SE set.

```bash
curl -X POST "$BASE/api/v1/ingest/edi/document" \
  -H "X-RegEngine-API-Key: $REGENGINE_API_KEY" \
  -H "X-Partner-ID: $PARTNER_ID" \
  -F "file=@receipt_944.edi;type=application/edi-x12" \
  -F "traceability_lot_code=UNUSED-FOR-944" \
  -F "tlc_source_reference=wh-receipt-source"
```

`traceability_lot_code` is still a required form field. For 944 and 945 it
is not the event TLC. Each line's warehouse lot is. The submitted value is
echoed as `extracted.submitted_traceability_lot_code`.
`tlc_source_reference` is copied onto each line's KDEs when present. A
944 (receiving) must carry it. A 945 (shipping) may omit it, and a 945
that ships several lots has to: the 856 section above gives the rules. A
shipping event that omits it is stored with an open gap; a receiving
event cannot omit it. See [Shipping without a TLC source
reference](#shipping-without-a-tlc-source-reference).

### Segments that become the CTE

Envelope segments ISA, GS, ST, SE, GE, and IEA are required on both sets.
944 also requires W17. 945 also requires W06. A missing required segment is
HTTP 422 and names the segment.

| | 944 receipt | 945 shipment |
| --- | --- | --- |
| Header | W17. Date is W1702. Receipt number is W1703. | W06. Ship date is W0603. Shipment id is W0604. |
| Item line | One CTE per W07 | One CTE per W12 |
| Quantity | W0701, quantity received. Must be > 0. | W1203, units shipped. Must be > 0. W1202 is quantity ordered and is stored as `quantity_ordered`. It is not the CTE quantity. |
| Unit | W0702 | W1205 |
| Lot | W0708 | W1209 |
| UPC seed | W0703 | W1206 |
| Description | G69 text on that line, else a product-id qualifier in SK, VN, BP, IN, VP, PI | same |

Product-id pairs are read as (qualifier, value): 944 uses W07 elements
(04,05), (06,07), (18,19), (20,21). 945 uses W12 elements (07,08),
(19,20), (21,22). `UP` fills UPC. `UK`, `EN`, `UI`, `UA`, `EO` fill GTIN.
W0708 and W1209 stay the lot; they are not product-id qualifiers.

A line with no lot, or a quantity that is missing, zero, or not numeric,
fails FSMA validation. In the default strict mode that is HTTP 422
`fsma_validation_failed` and no event from the interchange is persisted.
`?strict=false` or `EDI_STRICT_MODE=false` records the rejection and still
does not write the canonical stream.

If the lot is not already a valid TLC and the line has a GTIN of length
8, 12, 13, or 14, or a UPC of length 12 or 13, the event TLC becomes
`{item id padded to 14}-{lot}`.

### Parties, dates, and references

A GLN is taken from N1 only when N103 is `UL`. Qualifier `92` stays an
assigned id and the GLN stays empty.

- 944 receiving location is N1*WH. If that party is absent, N1 ship-to
  codes (`ST`, `BT`, `OB`) are used. Ship-from is N1*SF (also `SU`, `SH`);
  if none of those appear, the depositor (N1*DE) is the ship-from.
- 945 ship-from is N1*SF when present, otherwise the warehouse (N1*WH).
- The event date prefers the header date (W1702 or W0603). A G62 date is
  used only when that header date is empty. Normalization and rejection
  match the other sets. See [Event time](#event-time).
- 944 reference document number is the warehouse receipt number, else the
  shipment id. 945 uses the shipment id, else the depositor order number.
  N9 fills a blank reference (`BM`, `SI`, `PO`, `PK`, `CN`, in that order).
  An N9 `LT` reference is kept only on the line whose lot matches it.

### Interchange rules

- Identified EDI interchanges also reserve a PostgreSQL transaction lock and
  commit a tenant-scoped receipt in `fsma.edi_interchanges` with their events.
  A receipt lasts seven days. Redis loss, claim expiry, failed response cleanup,
  or a lost commit acknowledgement cannot admit another payload under that
  envelope during this window. Concurrent database attempts receive 503 with
  `Retry-After: 30`; a committed receipt returns 409, including for changed content.
  A transaction with no accepted events leaves no receipt, so correction is retryable.
  Database/receipt failures roll back event writes; they never fail open.
- Deploy Alembic v143 (`c4a9d2e761b0`) before the application. The runtime grant
  inventory preserves SELECT/INSERT and timestamp-only UPDATE across deploys;
  forced RLS scopes receipts to the authenticated tenant. Receipt rows are reused
  when an expired envelope is seen again. Distinct envelope rows are retained;
  a bounded retention job is separate from this change.
  Existing Redis markers remain honored. Pre-deploy interchanges cannot be
  backfilled reliably from event hashes; they retain only their existing cache
  and event-idempotency protection. Malformed envelopes lacking sender/ISA13
  retain the existing event-idempotency fallback. A receipt covers one
  envelope; a line sent again under a new ISA13 is handled by its line
  identity, below.
- Envelope checks run in this order, and a failure stops the request:
  1. ISA and GS sender or receiver are both present and disagree: HTTP 422
     `edi_envelope_mismatch`.
  2. GS sender is absent from `EDI_PARTNER_ALLOWLIST_{TENANT}`: HTTP 403
     `trading_partner_not_allowed`. The tenant id is uppercased and hyphens
     become underscores. An unset variable allows every GS sender. A missing
     GS sender skips this list. This variable is not `EDI_PARTNER_ALLOWLIST`,
     which checks the `X-Partner-ID` header, and it is not
     `EDI_REQUIRE_PARTNER_ID`.
  3. Event-date preflight, on the 856 route and on every transaction set
     of `/document`. A date rejection does not reserve ISA13. See
     [Event time](#event-time).
  4. The Redis ISA13 claim, then the PostgreSQL receipt lock inside the
     ingest transaction.
- ISA13 dedup is per tenant, sender, and receiver. Sender and receiver are
  the GS ids, or the ISA ids when the GS id is empty. The Redis key is
  `edi:interchange:{tenant}:{sender}:{receiver}:{isa13}`. The in-flight
  value is `pending:` and lasts 300 seconds. While it is pending, a
  retransmission gets HTTP 503 with `Retry-After: 30`: nothing is
  confirmed stored yet, so send it again. Once events are stored the
  value is `stored:` for 7 days, and a retransmission gets HTTP 409
  `duplicate_interchange` with `idempotent_replay` true. The message says
  no events were ingested. The PostgreSQL receipt returns that same 409
  when Redis has no marker, including when `REDIS_URL` is unset or Redis
  errors. The claim is deleted only while it still holds this request's
  token, and only when the request accepts no events. An exception after
  the database commit can drop the Redis marker; the receipt still rejects
  the resend.
- An interchange stores completely or not at all. If any line is rejected
  during ingest, nothing is stored, every event in `ingestion_result` is
  rejected, and the ISA13 is freed, so the corrected document can reuse it.
  A request with an `Idempotency-Key` header can get that layer's own 409
  `idempotency_request_in_progress` first.
- One functional group, one transaction-set type. A mix is HTTP 422
  `mixed_transaction_sets`.
- GE01 must match the number of ST/SE sets. A mismatch ingests nothing.
- The file must be UTF-8 or ISO-8859-1. Other bytes are HTTP 422
  `edi_decode_failed`. Empty or non-EDI content is HTTP 400. The file cap
  is 5 MB.
- `product_description`, `quantity_override`, `unit_of_measure_override`,
  and `location_override` are refused (HTTP 422) when the interchange has
  more than one transaction set
  (`edi_overrides_with_multiple_transaction_sets`), or when an 856, 861,
  944, or 945 has more item lines than transaction sets
  (`edi_overrides_with_multiple_line_items`). The line-item error text
  says "warehouse lines" for all four sets. Post one line, or omit the
  overrides.
- A 944/945 success body includes `extracted.event_count` and
  `extracted.events`, one summary per line (`line_index`, lot, quantity,
  GTIN, UPC). `document_type` is `X12_944` or `X12_945`.

## Event time

`_ship_timestamp_and_date` in
`services/ingestion/app/edi_ingestion/utils.py` is the clock for 856,
861, 850, 810, 944, and 945. The stored timestamp is the source event
time. It is not the time the file arrived.

| Input | Result |
| --- | --- |
| `CCYYMMDD` | That calendar date at UTC midnight, plus `HHMM` when 856 BSN04 is present |
| `YYMMDD` | `YY` below `EDI_CENTURY_PIVOT` (default 50) is 20YY. `YY` equal to the pivot or above is 19YY |
| Any past date, including older than 90 days | Kept. The ingest time is not substituted |
| Missing | HTTP 400 `missing_edi_date` |
| Not 6 or 8 digits, or not a real calendar day | HTTP 400 `invalid_edi_date` |
| BSN04 has at least four digits and is not a valid `HHMM` | HTTP 400 `invalid_edi_time`. Shorter time text is ignored |
| More than 24 hours ahead of now | HTTP 400 `edi_date_in_future` |

The date elements are BSN03 for 856, BRA02 for 861, the PO date (BEG05)
for 850, the invoice date (BIG01) for 810, W1702 for 944, and W0603 for
945. Only 856 reads a time element. The rejection is written to the EDI
rejection log with `needs_review` true, and the body includes
`rejection_id`. Nothing is persisted, and ISA13 is not reserved.

- An `edi_date_in_future` body also includes `timestamp`: the date as read,
  plus the 856 time when BSN04 was applied.
- A 944 or 945 date rejection is stored with no lot code, because its one
  date covers every lot line.
- The `edi_fsma_rejection_recorded` log line never shows a refused date or
  time as received, only its length. The exception is the `timestamp` of a
  future date that arrived as X12 digits (a 6- or 8-digit date and, when the
  document has a time, a 4-, 6-, 7- or 8-digit time) and is at most 366 days
  ahead. The stored rejection keeps the values as received.

### Line identity

Each stored EDI line is registered in `fsma.edi_line_identities` under an
identity that does not depend on the envelope or on the line's position
(`docs/architecture/decisions/ADR-007-edi-line-identity.md`). The event
idempotency keys do depend on both, so they cannot recognise a line that
arrives under a new ISA13 or after another line was removed.

The identity is the trading partner (sender and receiver), the transaction
set, the document number, the CTE type, the event date, the lot code exactly
as stored, the product (GTIN, else UPC, else the product text) and an
occurrence number among lines that match on all of those. The document
number is BSN02 for 856, BRA01 for
861, W1703 for 944 (else W1705, then W1704), W0604 for 945 (else W0602),
BEG03 for 850 and BIG02 for 810. Everything else on the event is its content,
except the envelope and position fields and four KDEs that only restate the
date or the ship-from party (`event_date`, `ship_date`, `receive_date`,
`immediate_previous_source`). An 856 is the same line with the same content
whichever of the two EDI endpoints receives it.

| A line arrives and its identity is | Result |
| --- | --- |
| Not registered | Stored and registered with the event. |
| Registered with the same content | Nothing is written. The response reports the line as accepted with the stored `event_id`. |
| Registered with different content | HTTP 409 `edi_line_content_conflict`. Nothing from the interchange is stored and the ISA13 stays free. |

- The 409 lists each conflicting line with its lot and `stored_event_id`,
  sets `needs_review`, and returns a `rejection_id` from the EDI rejection
  log. It never returns the stored values. The rejection record holds each
  refused line as submitted. It is a row in `fsma.edi_rejections`, so it
  survives a restart. If that row cannot be written, the response is HTTP 503
  instead of the 409, with no `rejection_id`. A resend does not change a
  stored record; superseding events are a later change.
- A line missing from a resend is not a retraction. Its stored event stays.
- Two lines with the same lot and product both persist, told apart by
  occurrence. If one of two such lines with different quantities is removed,
  the survivor is compared with the first stored line and refused.
- A line with no sender or no document number has no identity and relies on
  the event idempotency keys alone, as before.
- Lines stored before Alembic v145 are not registered and behave as before.
- Deploy Alembic v145 (`62355c37e367`) before the application. The table holds
  hashes and an event id, no business data, under forced RLS. The runtime role
  has SELECT and INSERT, and may update a row only when its event no longer
  exists. Registry failures roll back the event writes; they never fail open.
- Changing how an EDI field is extracted changes the content of lines parsed
  afterwards. A line stored before such a change and sent again is then
  refused as a conflict. `test_edi_line_identity.py` pins one 856 line and
  one 945 line as the route builds them, so such a change to those two sets
  is visible in review. 861, 944, 850 and 810 are not pinned.

### Shipping without a TLC source reference

X12 has no element for `tlc_source_reference` (21 CFR 1.1340(a)(7)). Both
EDI routes take it as one form field and copy that value onto every event.
A blank field is treated as absent.

The shipping documents that can be stored are 856 and 945. An event from
one of them that is missing only `tlc_source_reference` is stored. Its result lists
`open_gaps: ["tlc_source_reference"]`, and a `missing_kde` row is opened
in `public.data_gap_events` in the same savepoint as the event. If that
write fails, the savepoint rolls back and the event is rejected with
`Internal storage error (correlation: …)`. The interchange then stores
nothing and `status` is `rejected`. A stored incomplete record does not
close gaps already open for that lot and CTE. Any other missing KDE still
rejects the event, and the interchange stores nothing in that case too.

Receiving CTEs (861 and 944) keep the strict gate. A missing
`tlc_source_reference` rejects the interchange. The CSV route does not
defer this KDE. The exemption lives on the EDI routes
(`_EDI_DEFERRED_KDES` in `services/ingestion/app/edi_ingestion/routes.py`)
and is never read from the file or the form.

The form field is one value. When it is present and an 856 or 945 has
more than one distinct shipping lot, the route returns HTTP 422
`edi_tlc_source_reference_with_multiple_lots` before the ISA13 is reserved.
Nothing is stored. The body includes `lot_count` and a `rejection_id` from
the EDI rejection log. Send each lot in its own document, or omit the
field so each shipping lot is stored with an open gap. The check compares
the TLC as stored. A 945 lot that is not already a production TLC is
compared as `{item id padded to 14}-{lot}` when the line has a GTIN of
length 8, 12, 13, or 14, or a UPC of length 12 or 13, so one short lot on
two items is two lots. An 856 compares the line lot, or the required
`traceability_lot_code` form field when a line has none. Receiving
documents may share one reference, because refusing it would leave a
multi-lot receipt with no way in.

850 and 810 also map to the shipping CTE, but they never reach either
outcome. They have no source for the ship date or the shipping locations,
so `_preflight_document_required_kdes` returns HTTP 422
`edi_<set>_missing_required_kdes` before the ISA13 is reserved, with or
without `tlc_source_reference`. Nothing is stored and no gap is opened.

`RULES_ENGINE_ENFORCE=all` does not reject a warning that fails only on
this deferred KDE. The verdict stays `fail`, so the exception queue still
records it. A critical failure, or any other failure on the event, still
rejects. See `docs/architecture/RULES_ENFORCEMENT.md`.

## Idempotency-Key on file uploads

`Idempotency-Key` is optional. On a POST where the tenant comes from
authenticated context, `services/shared/idempotency.py` reserves
`idempotency:{tenant_id}:{key}` in Redis for 24 hours and replays a
stored 2xx. Requests with a cookie or `Authorization` header, and
`/auth` requests, skip this cache. A key with no authenticated tenant is
not cached.

A `multipart/form-data` upload is fingerprinted by its form. curl,
requests, and httpx draw a new boundary on every send, and that boundary
is in the `Content-Type` header and in every delimiter. Comparing those
raw bytes would treat a retry of the same CSV, XLSX, or EDI file as a
different request and return 409 `idempotency_key_conflict`. The
fingerprint is the media type and its parameters other than `boundary`,
then each part in order: its headers, and a SHA-256 of its bytes. The
parser is python-multipart, the same one Starlette uses, so two requests
match only when a route would read the same form from both.

The exact-byte fingerprint stays in force when the body is not
`multipart/form-data`, names no boundary, is not read through to its
closing delimiter, or contains more than 2000 delimiter lines. A form
the parser cannot read keeps the exact bytes as well. A form fingerprint
and an exact-byte fingerprint never compare equal. Method, URL, and
credential headers stay in the fingerprint either way. Non-multipart
bodies are still compared byte for byte, so cache entries for those
requests still match.

The body is capped at 10 MB before it is parsed. A larger body is HTTP
413 `payload_too_large`. A key whose stored fingerprint differs is HTTP
409 `idempotency_key_conflict`. A key reserved by a request still in
flight is HTTP 409 `idempotency_request_in_progress`.

Multipart entries written before this fingerprint carry the old bytes.
A retry of one conflicts until the 24-hour TTL expires. Redis loss
follows `IDEMPOTENCY_FAIL_MODE`: the default `degrade` runs the request,
and `closed` returns HTTP 503 `idempotency_backend_unavailable`.

## Tests

```bash
python3 -m pytest services/ingestion/tests/test_csv_xlsx_upload.py \
  services/ingestion/tests/test_csv_partner_file_hardening_sel549.py \
  services/ingestion/tests/test_csv_gap_report.py \
  services/ingestion/tests/test_a2190_kde_cte_ftl.py -q --no-cov
python3 -m pytest services/ingestion/tests/test_edi_warehouse_944_945.py \
  services/ingestion/tests/test_edi_golden.py \
  services/ingestion/tests/test_edi_wire_format_2974_2976_2978.py \
  services/ingestion/tests/test_edi_preserve_event_time.py \
  services/ingestion/tests/test_edi_date_reject_resend.py \
  services/ingestion/tests/test_edi_856_carrier_td5.py \
  services/ingestion/tests/test_edi_envelope_integrity.py \
  services/ingestion/tests/test_edi_atomic_interchange.py \
  services/ingestion/tests/test_edi_line_identity.py \
  services/ingestion/tests/test_edi_line_resend.py \
  services/ingestion/tests/test_edi_deferred_kdes.py \
  services/ingestion/tests/test_edi_856_required_kdes.py -q --no-cov
python3 -m pytest services/shared/tests/test_rules_enforcement_deferred_kdes.py \
  tests/shared/test_idempotency_middleware_1338.py -q --no-cov
cd frontend && npm run test:run -- src/__tests__/lib/epcis-upload.test.ts \
  src/__tests__/pages/ingest-epcis.test.tsx
```

`services/ingestion/tests/test_edi_interchange_pg.py` needs
`REGENGINE_MIGRATION_TEST_DB` pointed at a disposable Postgres. CI runs
it on the live Postgres gate.
