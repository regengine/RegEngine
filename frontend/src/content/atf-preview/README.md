# ATF preview content

Experimental, non-production preview for comparing approved homepage concepts.
This does not change the live homepage.

Edit `concept-a.ts`, `concept-b.ts`, or `concept-c.ts`. Each exports one object
checked against `AtfConceptContent` in `types.ts`. `index.ts` collects them for
the comparison page and supplies each concept's label. Each solo page looks up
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
3. Add `src/app/preview/atf/d/page.tsx` by copying one of the tiny solo pages.
   Change the lookup id to `d`, the component name to `ConceptDPage`, and the
   metadata title to `Concept D | ATF Preview/Beta`. Keep
   `robots: { index: false, follow: false }`.
4. Extend `src/__tests__/pages/atf-preview.test.tsx` with the approved copy and
   solo page metadata. The content guards already iterate over `atfConcepts`.

Visit `/preview/atf` to compare all three concepts (stacked on small screens,
three columns on wide screens), or `/preview/atf/a`, `/preview/atf/b`, and
`/preview/atf/c` for full-width heroes. These pages are publicly reachable for
review; the internal label and crawler exclusions are not access controls.
