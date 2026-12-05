export interface AtfConceptContent {
  headline: string;
  subhead: string;
  visual: {
    label: string;
    description: string;
  };
  cta: {
    label: string;
    /** Existing app route rendered as a normal link. */
    href: string;
  };
}

/** States shown in the concept 10 table. Each maps to a StatusBadge state. */
export type Concept10GapState = 'needs-correction' | 'blocked' | 'corrected' | 'committed';

export type Concept10SortKey = 'record' | 'gap' | 'owner' | 'state';

export type Concept10SortDirection = 'ascending' | 'descending';

export interface Concept10Link {
  label: string;
  /** Existing app route rendered as a normal link. */
  href: string;
}

export interface Concept10FileCard {
  id: string;
  fileName: string;
  /** Gap chip text. Always rendered as text beside an icon. */
  gap: string;
}

export interface Concept10GapRow {
  id: string;
  /** Sample record the gap belongs to. Fake values only. */
  record: string;
  gap: string;
  /** A role, never a person. */
  owner: string;
  state: Concept10GapState;
}

export interface Concept10Content {
  headline: string;
  subhead: string;
  primaryCta: Concept10Link;
  verifyCta: Concept10Link;
  bookCallCta: Concept10Link & { placement: string };
  ctaGroupLabel: string;
  /** Visible label repeated on every card and every table row. */
  sampleLabel: string;
  before: {
    heading: string;
    ariaLabel: string;
    caption: string;
    files: readonly Concept10FileCard[];
  };
  after: {
    heading: string;
    ariaLabel: string;
    tableCaption: string;
    columns: readonly { key: Concept10SortKey; label: string }[];
    rows: readonly Concept10GapRow[];
    stateLabels: Record<Concept10GapState, string>;
    directionLabels: Record<Concept10SortDirection, string>;
    /**
     * Text for the polite live region after a sort. `{column}` and
     * `{direction}` are replaced with the column and direction labels.
     */
    sortAnnouncement: string;
    disclaimer: string;
  };
}
