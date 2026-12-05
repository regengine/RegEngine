import type { AtfConceptContent } from './types';

export const conceptB = {
  headline: 'Upload a supplier file. See the gaps. Keep what passes.',
  subhead: 'RegEngine, in Preview and Beta, checks CSV uploads or JSON events for missing Critical Tracking Event and Key Data Element fields, then stores accepted records in a ledger you can export.',
  visual: {
    label: 'Sample visual (sample walkthrough, not a customer file)',
    description: 'A short sample walkthrough. The visitor picks Shipping or Receiving, sees a sample record with two missing fields, watches the gap get an owner, then sees accepted records enter the ledger and an export package marked drafted. Label every screen as a sample walkthrough, not a customer file.',
  },
  cta: {
    label: 'Verify an evidence bundle',
    href: '/verify',
  },
} satisfies AtfConceptContent;
