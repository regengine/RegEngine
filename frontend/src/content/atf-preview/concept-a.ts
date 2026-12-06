import type { AtfConceptContent } from './types';

export const conceptA = {
  headline: 'FDA can ask for a sortable spreadsheet in 24 hours. Supplier files do not arrive that way.',
  subhead: 'RegEngine, in Preview and Beta, checks those files for missing traceability fields, sends each gap to an owner, and keeps accepted records in a ledger you can export to support a response.',
  visual: {
    label: 'Sample visual (sample data, not a customer file)',
    description: 'A split of a generic supplier spreadsheet and the same rows after a check. Highlight missing lot code or date cells on the left. On the right, show gap, owner, and status. Label it as sample data, not a customer file.',
  },
  cta: {
    label: 'See the fields your records need',
    href: '/tools/kde-checker',
  },
} satisfies AtfConceptContent;
