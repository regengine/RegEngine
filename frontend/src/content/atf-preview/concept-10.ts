import type { Concept10Content } from './types';

/**
 * Concept 10: split screen before and after.
 *
 * Every value below is sample data. Records, suppliers and owners are
 * placeholders (Supplier A, Supplier B, role names). Do not add customer
 * names, counts, percentages or prices.
 */
export const concept10 = {
  headline: 'From scattered supplier files to records you can sort.',
  subhead: 'RegEngine checks every supplier record for gaps, gives each gap an owner, and keeps accepted records in an append only ledger.',
  primaryCta: { label: 'See the fields your records need', href: '/tools/kde-checker' },
  verifyCta: { label: 'Verify an evidence bundle', href: '/verify' },
  bookCallCta: { label: 'Book a 30-min call', href: '/contact', placement: 'atf_preview_concept_10' },
  ctaGroupLabel: 'Next steps',
  sampleLabel: 'Sample data',
  before: {
    heading: 'Before',
    ariaLabel: 'Before: scattered supplier files, sample data',
    caption: 'Sample files and sample data',
    files: [
      { id: 'supplier-a-csv', fileName: 'supplier_a.csv', gap: 'Missing date' },
      { id: 'packing-list-pdf', fileName: 'packing list.pdf', gap: 'Missing lot code' },
      { id: 'email-thread', fileName: 'email thread', gap: 'Missing quantity' },
      { id: 'label-scan-png', fileName: 'label scan.png', gap: 'Missing location' },
      { id: 'supplier-b-csv', fileName: 'supplier_b.csv', gap: 'Date format differs' },
    ],
  },
  after: {
    heading: 'After',
    ariaLabel: 'After: each gap with an owner and a state, sample data',
    tableCaption: 'Sample data. Gaps in sample supplier records, each with an owner and a state. Select a column header to sort.',
    columns: [
      { key: 'record', label: 'Record' },
      { key: 'gap', label: 'Gap' },
      { key: 'owner', label: 'Owner' },
      { key: 'state', label: 'State' },
    ],
    rows: [
      { id: 'romaine-a', record: 'Lot 12 Romaine, Supplier A', gap: 'Missing date', owner: 'Shipping lead', state: 'needs-correction' },
      { id: 'spinach-a', record: 'Spinach delivery, Supplier A', gap: 'Missing lot code', owner: 'Receiving lead', state: 'blocked' },
      { id: 'kale-b', record: 'Lot 7 Kale, Supplier B', gap: 'Missing quantity', owner: 'Quality lead', state: 'needs-correction' },
      { id: 'cilantro-b', record: 'Lot 9 Cilantro, Supplier B', gap: 'Date format fixed', owner: 'Quality lead', state: 'corrected' },
      { id: 'parsley-b', record: 'Lot 3 Parsley, Supplier B', gap: 'All fields present', owner: 'None', state: 'committed' },
    ],
    stateLabels: {
      'needs-correction': 'Needs correction',
      blocked: 'Blocked',
      corrected: 'Corrected',
      committed: 'Committed',
    },
    directionLabels: { ascending: 'ascending', descending: 'descending' },
    sortAnnouncement: 'Sample data table sorted by {column}, {direction}.',
    disclaimer: 'Preview paths are in active development. Not legal advice. No FDA endorsement or certification.',
  },
} satisfies Concept10Content;
