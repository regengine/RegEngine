import { createRequire } from 'node:module';
import { describe, expect, it } from 'vitest';

const require = createRequire(import.meta.url);
const config = require('../../../next.config.js');

describe('camera permissions policy', () => {
    it('denies camera by default and grants only intended same-origin capture routes', async () => {
        const rules = await config.headers();
        const policy = (rule: { headers: { key: string; value: string }[] }) =>
            rule.headers.find(header => header.key === 'Permissions-Policy')?.value;
        expect(policy(rules.find((rule: { source: string }) => rule.source === '/(.*)'))).toContain('camera=()');
        const grants = rules.filter((rule: Parameters<typeof policy>[0]) => policy(rule)?.includes('camera=(self)'));
        expect(grants.map((rule: { source: string }) => rule.source).sort()).toEqual([
            '/fsma/field-capture', '/tools/scan',
        ]);
    });
});
