export interface AtfConceptContent {
  headline: string;
  subhead: string;
  visual: {
    label: string;
    description: string;
    /** Optional local image path, relative to frontend/public. */
    src?: `/${string}`;
  };
  cta: {
    label: string;
    /** Bracketed placeholders render a disabled button until replaced. */
    href: string;
  };
}
