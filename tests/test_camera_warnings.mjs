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

test('missing motion and missing camera have separate source frame ranges', () => {
  const coverage = {status: 'partial', valid_frames: 79, total_frames: 100,
    missing_source_ranges: [[1167,1188]], missing_motion_ranges: [[1167,1179]],
    camera_only_gaps: [[1179,1188]]};
  assert.equal(localize(cameraQualityMessage(null, coverage)), [
    t('camera.partial_coverage', {valid: 79, total: 100}),
    t('camera.motion_gap', {start:1168, end:1179}),
    t('camera.missing_range', {start:1180, end:1188}),
  ].join(' '));
  assert.equal(localize(cameraQualityMessage(null, {...coverage, camera_only_gaps: []})), [
    t('camera.partial_coverage', {valid: 79, total: 100}),
    t('camera.motion_gap', {start:1168, end:1179}),
  ].join(' '));
});

test('an incompatible join points to the problem interval without recommending a blind retry', async () => {
  const {cameraStatusMessage} = await import('../tools/web/static/js/camera-messages.js');
  const error = 'ValueError: 同一镜头中的人物轨迹片段无法与同一机位可靠对齐。原视频第 130–161 帧的典型投影误差为50.2 像素';
  assert.equal(localize(cameraStatusMessage({camera_state:'failed',error})),
    t('camera.join_failed',{start:130,end:161}));
  assert.equal(localize(cameraStatusMessage({camera_state:'failed',error,available:true})),
    t('camera.recompute_failed_old'));
});
