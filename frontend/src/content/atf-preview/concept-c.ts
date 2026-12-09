import type { AtfConceptContent } from './types';

export const conceptC = {
  headline: 'A workbench for the records the Food Traceability Rule asks you to hold.',
  subhead: 'In Preview and Beta, RegEngine takes supplier records in, flags missing fields, gives every gap an owner, and stores accepted records for export when FDA or a buyer asks.',
  visual: {
    label: 'Sample visual (five step path)',
    description: 'The five step path already on the site, placed in the hero: Ingest, Check, Fix, Commit, Export. Keep the live Commit caveat visible: Commit is not a certification, not an FDA gate, and not a retailer gate. Show object states (blocked, needs correction, corrected, committed, exported) with the existing note that these statuses do not establish readiness for a recall, a retailer, or an FDA request.',
  },
  cta: {
    label: 'Talk it through',
    href: '/contact',
  },
} satisfies AtfConceptContent;
