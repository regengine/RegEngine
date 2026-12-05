# ATF preview content

Experimental, non-production preview for comparing approved homepage concepts.
This does not change the live homepage.

Edit `concept-a.ts`, `concept-b.ts`, or `concept-c.ts`. Each exports one object
checked against `AtfConceptContent` in `types.ts`. `index.ts` collects them for
the comparison page at `/preview/atf/compare` and supplies each concept's label. Each solo page looks up
its entry by id and uses the same content, label, and renderer.

| Field | What to edit |
| --- | --- |
| `headline` | The concept's headline. |
| `subhead` | The supporting text below the headline. |
| `visual.label` | The sample visual label shown in the dashed slot. |
| `visual.description` | The visual brief, displayed as text in the dashed slot. |
| `cta.label` | The link text. |
| `cta.href` | An existing route under `src/app`, rendered as a normal link. |

Keep approved copy exact. Describe RegEngine only as Preview/Beta and comply
with the repository's SEL-452 copy gate. Keep the preview banner, noindex
metadata on every preview route, and the `/preview/` disallow in `robots.ts`.
The dashed visual slot shows only the label and description as text; it is a
brief, not a built demo. Keep headline, subhead, and CTA label free of hyphens,
en dashes, and em dashes.

To add concept D:

1. Add `concept-d.ts` beside the existing content files. Export `conceptD` with
   the same fields and `satisfies AtfConceptContent`.
2. Import it in `index.ts` and add one entry to `atfConcepts` with id `d`, its
   approved label, href `/preview/atf/d`, and content `conceptD`. The comparison
   page picks up the new entry automatically.
3. Add `src/app/preview/atf/(concepts)/d/page.tsx` by copying one of the tiny solo pages.
   Change the lookup id to `d`, the component name to `ConceptDPage`, and the
   metadata title to `Concept D | ATF Preview/Beta`. Keep
   `robots: { index: false, follow: false }`.
4. Extend `src/__tests__/pages/atf-preview.test.tsx` with the approved copy and
   solo page metadata. The content guards already iterate over `atfConcepts`.

## Concept 10: split screen before and after

`/preview/atf` renders concept 10. All of its copy and sample data live in
`concept-10.ts`, checked against `Concept10Content` in `types.ts`. The page is
built by `src/components/preview/Concept10Hero.tsx`, the sortable table by
`Concept10SortableTable.tsx`, and the sorting itself by the pure functions in
`concept10-sort.ts`.

| Field | What to edit |
| --- | --- |
| `headline`, `subhead` | Approved hero copy. Keep it exact. |
| `primaryCta`, `verifyCta` | Labels and routes reused from the live homepage. Primary goes to the field checklist. Secondary is Verify an evidence bundle. |
| `sampleLabel` | The label shown on every file card and every table row. |
| `before.files` | The file cards: a file name and one gap chip each. |
| `after.columns` | Column headers. Each one is a sort button. |
| `after.rows` | One gap per sample record, with an owner role and a state. |
| `after.stateLabels` | Text shown in each state chip. The State column sorts by this text. |
| `after.sortAnnouncement` | Live region text. `{column}` and `{direction}` are filled in. |

Rules for concept 10 content:

- Sample values only: Supplier A, Supplier B, produce names and role owners
  (Shipping lead, Receiving lead, Quality lead, None). No customers, counts,
  percentages or prices.
- Keep "sample data" in `sampleLabel`, `before.ariaLabel`, `after.ariaLabel`
  and at the start of `after.tableCaption`.
- Keep this copy in `src/content/`. The SEL-452 copy gate scans `src/app`,
  `src/components` and `src/lib`, and it flags the word "sample" there. The
  banner text in `chrome.ts` is here for the same reason.
- `src/__tests__/pages/atf-preview-concept-10.test.tsx` pins the approved copy,
  and `src/__tests__/components/concept10-sort.test.ts` covers the sorting.

## Routes

Visit `/preview/atf` for concept 10 and `/preview/atf/compare` to compare
concepts A, B and C (stacked on small screens, three columns on wide screens),
or `/preview/atf/a`, `/preview/atf/b`, and `/preview/atf/c` for full-width
heroes. The A, B, C and comparison pages sit in the `(concepts)` route group,
which adds their padded frame without changing their URLs. The banner in
`src/app/preview/atf/layout.tsx` links to concept 10 and to the comparison. These pages are publicly reachable for
review; the internal label and crawler exclusions are not access controls.
