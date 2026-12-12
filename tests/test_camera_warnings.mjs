import assert from 'node:assert/strict';
import { test } from 'node:test';
import { cameraQualityMessage } from '../tools/web/static/js/camera-messages.js';
import { catalogs, localize, t } from '../tools/web/static/js/i18n.js';

test('projection warnings convert half-open source frames to inclusive display frames', () => {
  const quality = { degraded: false, projection_warning: [0, 12] };
  const notice = cameraQualityMessage(quality, { status: 'complete' });
  assert.equal(localize(notice), t('camera.projection_warning', { start: 1, end: 12 }));
  for (const [id, catalog] of Object.entries(catalogs)) {
    const template = catalog['camera.projection_warning'];
    assert.match(template, /\{start\}/, id);
    assert.match(template, /\{end\}/, id);
  }
});

test('alignment, missing frames and gravity warnings remain visible together', () => {
  const quality = { degraded: true, reason: 'weights_missing', projection_warning: [120, 144] };
  const coverage = { status: 'partial', valid_frames: 179, total_frames: 193 };
  assert.equal(localize(cameraQualityMessage(quality, coverage)), [
    t('camera.gravity_weights_missing'), t('camera.partial_coverage', { valid: 179, total: 193 }),
    t('camera.projection_warning', { start: 121, end: 144 }),
  ].join(' '));
});

test('old jobs without projection diagnostics keep their existing messages', () => {
  assert.equal(localize(cameraQualityMessage(undefined, undefined)), '');
  assert.equal(localize(cameraQualityMessage({ degraded: false }, { status: 'complete' })), '');
  const old = { degraded: true, reason: 'camera_coverage' };
  assert.equal(localize(cameraQualityMessage(old)), t('camera.confidence_hint'));
});
