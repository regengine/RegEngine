/** Banner and navigation shared by every route under /preview/atf. */
export const atfPreviewChrome = {
  banner: 'Internal preview - not the live homepage. Preview/Beta.',
  navLabel: 'Preview concepts',
  links: [
    { href: '/preview/atf', label: 'Concept 10' },
    { href: '/preview/atf/compare', label: 'Compare all concepts' },
  ],
} as const;
