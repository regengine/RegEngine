# ATF preview content

Experimental, non-production scaffold for comparing homepage concepts. All
concept copy is intentionally placeholder text. This does not change the live
homepage.

Edit `concept-a.ts`, `concept-b.ts`, or `concept-c.ts`. Each exports one object
checked against `AtfConceptContent` in `types.ts`. `index.ts` collects them for
the comparison page; each solo page uses the same content and renderer.

| Field | What to fill in later |
| --- | --- |
| `headline` | The concept's headline. |
| `subhead` | The supporting text below the headline. |
| `visual.label` | A short visual label, also used as image alt text. |
| `visual.description` | A description of the proposed visual or demo; this stays visible. |
| `visual.src` | Optional image URL beginning with `/`, backed by a file in `frontend/public/`. Omit until an image exists. |
| `cta.label` | The button text. |
| `cta.href` | The intended destination. The bracketed placeholder (or an empty value) keeps the button disabled. |

Keep unfinished fields visibly bracketed and labeled `PLACEHOLDER`. Do not add
marketing copy as part of this scaffold. Future copy must describe RegEngine as
Preview/Beta and comply with the repository's SEL-452 copy gate. Keep the
preview banner and noindex metadata in place. Use local images; the visual slot
does not embed executable demos or third-party frames.

Visit `/preview/atf` to compare all three concepts (stacked on small screens,
three columns on wide screens), or `/preview/atf/a`, `/preview/atf/b`, and
`/preview/atf/c` for full-width heroes. These pages are publicly reachable for
review; the internal label and crawler exclusions are not access controls.
