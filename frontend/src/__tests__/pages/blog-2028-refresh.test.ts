import { readFileSync } from 'node:fs';
import { resolve } from 'node:path';
import { describe, expect, it } from 'vitest';

const read = (p: string) => readFileSync(resolve(process.cwd(), p), 'utf8');
const RULE = read('src/app/blog/24-hour-rule/page.tsx');
const CHECKLIST = read('src/app/blog/fsma-204-compliance-checklist-2026/page.tsx');

describe('blog posts that send readers to /proof', () => {
    // /proof publishes no artifacts (see proof-no-sample.test.tsx), so a post
    // must not promise a CSV or any other artifact there.
    it('describes the verifier, not a published artifact', () => {
        for (const src of [RULE, CHECKLIST]) {
            expect(src).toContain('href="/proof"');
            expect(src).not.toMatch(/publishes an? [a-z ]*(CSV|artifact|bundle)/i);
            expect(src).not.toMatch(/Proof artifacts you can/i);
            expect(src).toMatch(/verifier/i);
        }
        expect(RULE).toContain('RegEngine publishes no public artifacts yet.');
    });
});

describe('FSMA 204 compliance checklist post', () => {
    it('names all seven Critical Tracking Events in the assessment step', () => {
        const step = CHECKLIST.match(/Audit what you already capture[^<]*/)?.[0] ?? '';
        for (const cte of [
            'harvesting',
            'cooling',
            'initial packing',
            'first land-based receiving',
            'shipping',
            'receiving',
            'transformation',
        ]) {
            expect(step).toContain(cte);
        }
    });

    it('includes the traceability plan required by 21 CFR 1.1315', () => {
        expect(CHECKLIST).toContain('Write the traceability plan that 21 CFR 1.1315 requires.');
        expect(CHECKLIST).toMatch(/point of contact/);
        expect(CHECKLIST).toMatch(/farm map/);
        expect(CHECKLIST).toMatch(/keep the previous version for 2 years after each update \(21 CFR 1\.1315\(b\)\)/);
    });
});

describe('blog post markup', () => {
    // Container as="article" already renders the <article> landmark, so a
    // second <article> inside it would nest two articles.
    it('renders one article landmark per post', () => {
        for (const src of [RULE, CHECKLIST]) {
            expect(src.match(/<Container as="article"/g)).toHaveLength(1);
            expect(src).not.toMatch(/<article[\s>]/);
        }
    });

    it('puts no space between a link and the punctuation after it', () => {
        for (const src of [RULE, CHECKLIST]) {
            expect(src).not.toMatch(/<\/(Link|a)> [,.;:]/);
        }
    });
});
