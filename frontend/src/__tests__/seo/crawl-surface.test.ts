import { describe, it, expect } from 'vitest';
import fs from 'fs';
import path from 'path';
import sitemap from '@/app/sitemap';
import robots from '@/app/robots';
import { BLOG_POST_SLUGS } from '@/lib/blog-posts';

/**
 * Invariants for what we tell crawlers.
 *
 * Every case here is a defect that actually shipped: a static public/robots.txt
 * shadowing the route handler, four live posts missing from the sitemap,
 * redirect stubs advertised as canonical URLs (one of them a client-side
 * useEffect redirect into a disallowed path), and a duplicated <url> entry.
 * They drifted because nothing asserted any of it.
 */

const APP_DIR = path.join(process.cwd(), 'src', 'app');
const BASE_URL = 'https://regengine.co';

const entries = sitemap();
const paths = entries.map((e) => e.url.replace(BASE_URL, '') || '/');

const CTE_PAGE = path.join(APP_DIR, 'fsma-204', '[cte]', 'page.tsx');

/**
 * Slugs the dynamic /fsma-204/[cte] route serves: the keys of CTE_DATA, which
 * is also what generateStaticParams returns. Any other slug reaches notFound().
 */
function readCteSlugs(): string[] {
    if (!fs.existsSync(CTE_PAGE)) return [];
    const src = fs.readFileSync(CTE_PAGE, 'utf8');
    const table = src.match(/const CTE_DATA[^=]*=\s*\{\n([\s\S]*?)\n\};/);
    if (!table) return [];
    return [...table[1].matchAll(/^ {2}["']?([A-Za-z0-9_-]+)["']?:\s*\{$/gm)].map((m) => m[1]);
}

// Read once: every sitemap path asks for this list, several times per test.
let cachedCteSlugs: string[] | null = null;
function cteSlugs(): string[] {
    cachedCteSlugs ??= readCteSlugs();
    return cachedCteSlugs;
}

/** The slug of a /fsma-204/:slug path that the dynamic route serves, if any. */
function servedCteSlug(urlPath: string): string | null {
    const parts = urlPath.split('/').filter(Boolean);
    if (parts.length !== 2 || parts[0] !== 'fsma-204') return null;
    return cteSlugs().includes(parts[1]) ? parts[1] : null;
}

/** Locate the page module backing a sitemap path, if any. */
function pageFileFor(urlPath: string): string | null {
    const exact = path.join(APP_DIR, urlPath === '/' ? '' : urlPath, 'page.tsx');
    if (fs.existsSync(exact)) return exact;
    // /fsma-204/:slug → fsma-204/[cte]/page.tsx, only for a slug it serves.
    return servedCteSlug(urlPath) ? CTE_PAGE : null;
}

/** Metadata can live on the page or on a layout in the same segment. */
function segmentSource(urlPath: string): string {
    const dirs = [path.join(APP_DIR, urlPath === '/' ? '' : urlPath)];
    if (servedCteSlug(urlPath)) dirs.push(path.dirname(CTE_PAGE));
    const files: string[] = [];
    for (const dir of dirs) {
        for (const f of ['page.tsx', 'layout.tsx', 'opengraph-image.tsx']) {
            const full = path.join(dir, f);
            if (fs.existsSync(full)) files.push(full);
        }
    }
    return files.map((f) => fs.readFileSync(f, 'utf8')).join('\n');
}

/** opengraph-image.tsx for a listed path, including dynamic [cte] routes. */
function openGraphImageFor(urlPath: string): string | null {
    const exact = path.join(APP_DIR, urlPath === '/' ? '' : urlPath, 'opengraph-image.tsx');
    if (fs.existsSync(exact)) return exact;
    if (servedCteSlug(urlPath)) {
        const cte = path.join(path.dirname(CTE_PAGE), 'opengraph-image.tsx');
        if (fs.existsSync(cte)) return cte;
    }
    return null;
}

describe('dynamic /fsma-204/[cte] resolution', () => {
    it('reads the served slugs from the page', () => {
        const slugs = cteSlugs();
        expect(slugs).toHaveLength(7);
        expect(slugs).toEqual(expect.arrayContaining(['harvesting', 'cooling', 'shipping', 'receiving', 'transformation']));
    });

    it('backs only slugs the page serves', () => {
        expect(pageFileFor('/fsma-204/harvesting')).toBe(CTE_PAGE);
        expect(openGraphImageFor('/fsma-204/harvesting')).not.toBeNull();
        // The module existing is not enough: an unknown slug is a 404.
        expect(pageFileFor('/fsma-204/not-a-cte')).toBeNull();
        expect(openGraphImageFor('/fsma-204/not-a-cte')).toBeNull();
        // The other spelling of a slug is not backed either: it is a 404, or
        // at best an alias of the canonical URL, and neither belongs here.
        for (const slug of cteSlugs()) {
            const other = slug.includes('_') ? slug.replaceAll('_', '-') : slug.replaceAll('-', '_');
            if (other !== slug) expect(pageFileFor(`/fsma-204/${other}`)).toBeNull();
        }
    });

    it('lists CTE pages in the sitemap', () => {
        expect(paths.filter((p) => servedCteSlug(p) !== null).length).toBeGreaterThanOrEqual(5);
    });
});

describe('sitemap', () => {
    it('lists every URL exactly once', () => {
        const duplicated = paths.filter((p, i) => paths.indexOf(p) !== i);
        expect(duplicated).toEqual([]);
    });

    it('lists only URLs backed by a real page', () => {
        expect(paths.filter((p) => pageFileFor(p) === null)).toEqual([]);
    });

    it('lists no redirect stubs — server-side or client-side', () => {
        const redirecting = paths.filter((p) => {
            const file = pageFileFor(p);
            if (!file) return false;
            const src = fs.readFileSync(file, 'utf8');
            return /\bredirect\(/.test(src) || /router\.(replace|push)\(/.test(src);
        });
        expect(redirecting).toEqual([]);
    });

    it('lists every published blog post', () => {
        for (const slug of BLOG_POST_SLUGS) {
            expect(paths).toContain(`/blog/${slug}`);
        }
    });

    it('gives every listed page a social card image', () => {
        // Next derives twitter:* from openGraph and only upgrades the card to
        // summary_large_image when an image is present, so a page with no
        // image is shared as a small card. Segment image files are NOT
        // inherited by child segments — each listed route needs its own.
        const cardless = paths.filter((p) => {
            if (p === '/') return false; // homepage ships the designed static PNG
            const hasFile = openGraphImageFor(p) !== null;
            const declaresImage = /openGraph:[\s\S]*?images:/.test(segmentSource(p));
            return !hasFile && !declaresImage;
        });
        expect(cardless).toEqual([]);
    });

    it('restates url in every openGraph block a listed page declares', () => {
        // A segment's openGraph REPLACES the inherited root block wholesale,
        // so declaring one without `url` silently drops og:url (root's
        // relative './' is lost). All 10 blog pages shipped that way.
        const dropped = paths.filter((p) => {
            const src = segmentSource(p);
            const og = src.match(/openGraph:\s*\{[\s\S]*?\n\s*\},/);
            return og !== null && !/\burl:/.test(og[0]);
        });
        expect(dropped).toEqual([]);
    });

    it('gives every listed page its own openGraph block', () => {
        // Without one, a page inherits the root layout's card and advertises
        // the homepage's title and description as its own.
        const inheriting = paths.filter((p) => p !== '/' && !segmentSource(p).includes('openGraph'));
        expect(inheriting).toEqual([]);
    });
});

describe('structured data', () => {
    it('renders BlogPosting JSON-LD on every published post', () => {
        for (const slug of BLOG_POST_SLUGS) {
            const src = fs.readFileSync(path.join(APP_DIR, 'blog', slug, 'page.tsx'), 'utf8');
            expect(src, `/blog/${slug} must render blogPostingJsonLd`).toContain('blogPostingJsonLd(');
        }
    });
});

describe('robots', () => {
    const rules = robots();
    const rule = Array.isArray(rules.rules) ? rules.rules[0] : rules.rules;
    const disallow = ([] as string[]).concat(rule.disallow ?? []);

    it('is served from the route handler, not a static file that would shadow it', () => {
        // public/* resolves before metadata routes in production, so a static
        // copy silently wins and goes stale.
        expect(fs.existsSync(path.join(process.cwd(), 'public', 'robots.txt'))).toBe(false);
    });

    it('keeps authenticated and transactional surfaces out of the index', () => {
        for (const prefix of ['/api/', '/admin/', '/dashboard/', '/settings/', '/login', '/signup', '/checkout', '/onboarding/', '/records', '/developer/', '/auth/', '/design-system']) {
            expect(disallow).toContain(prefix);
        }
    });

    it('does not disallow anything the sitemap advertises', () => {
        const blocked = paths.filter((p) => disallow.some((d) => p.startsWith(d)));
        expect(blocked).toEqual([]);
    });

    it('points at the canonical sitemap', () => {
        expect(rules.sitemap).toBe(`${BASE_URL}/sitemap.xml`);
    });
});
