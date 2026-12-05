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
