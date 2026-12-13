import assert from 'node:assert/strict';
import { test } from 'node:test';
import { samBatchLabel } from '../tools/web/static/js/progress.js';
import { catalogs, t } from '../tools/web/static/js/i18n.js';

const batch = {
  requested: null, actual: 1, streaming: true, separate_hands: true,
  free_mib: 4096, driver_free_mib: 2048, allocator_free_mib: 512, total_mib: 8192,
};

test('SAM shows the actual low memory mode and tightest free memory budget', () => {
  const text = samBatchLabel(batch, 'running');
  assert.ok(text.includes(t('progress.vram_free', { free: '0.5', total: '8.0' })));
  for (const key of ['progress.sam_streaming', 'progress.sam_split']) {
    assert.ok(text.includes(t(key)));
    for (const [id, catalog] of Object.entries(catalogs)) assert.ok(catalog[key], id);
  }
});

test('reusing features does not report a previous job’s live memory or fallback', () => {
  const text = samBatchLabel({ ...batch, reused: true }, 'done');
  assert.ok(text.includes(t('progress.sam_reused')));
  assert.ok(!text.includes('0.5'));
  assert.ok(!text.includes(t('progress.sam_streaming')));
  assert.ok(!text.includes(t('progress.sam_split')));
});

test('older manual records still use the driver limit', () => {
  const text = samBatchLabel({ requested: 4, actual: 4, free_mib: 4096, driver_free_mib: 2048, total_mib: 8192 }, 'done');
  assert.ok(text.includes(t('common.manual')));
  assert.ok(text.includes(t('progress.vram_free', { free: '2.0', total: '8.0' })));
});
