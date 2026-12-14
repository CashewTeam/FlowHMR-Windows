import assert from 'node:assert/strict';
import { test } from 'node:test';
import { createOverlayLoader, drawPose, overlayMatches } from '../tools/web/static/js/preview-overlay.js';

const job = { id: 'a', status: 'done', has_preview_video: true };
const pose = { start: 12, end: 13, fps: 30, image_size_hw: [480, 640],
  observed: [[[5, 6], [7, 8]], [null, null]], projected: [[[1, 2], [3, 4]], [null, null]] };

test('absolute source frame, letterboxing, hollow detections and no drawing over gaps', () => {
  assert.equal(overlayMatches(pose, { videoHeight: 480, videoWidth: 640 }), true);
  assert.equal(overlayMatches(pose, { videoHeight: 640, videoWidth: 480 }), false);
  const calls = [];
  const ctx = new Proxy({}, { get: (_, key) => (...values) => calls.push([key, ...values]) });
  const layout = { s: .5, ox: 20, oy: 0 };
  for (const frame of [0, 11, 13, 14]) drawPose(ctx, layout, pose, frame);
  assert.deepEqual(calls, []);
  drawPose(ctx, layout, pose, 12);
  assert.deepEqual(calls.slice(1, 3), [['translate', 20, 0], ['scale', .5, .5]]);
  assert.deepEqual(calls.filter(c => c[0] === 'arc').map(c => c.slice(1, 3)), [[1, 2], [3, 4], [5, 6], [7, 8]]);
  assert.equal(calls.filter(c => c[0] === 'fill').length, 1);
  assert.equal(calls.filter(c => c[0] === 'lineTo').length, 1);
  assert.equal(calls.at(-1)[0], 'restore');
});

test('late responses are ignored even on reopening the same job and camera changes refresh once', async () => {
  const requests = [], displayed = [];
  const load = createOverlayLoader((id, signal) => new Promise(resolve => requests.push({ id, signal, resolve })),
    data => displayed.push(data));
  const old = load(job);
  await load(null);
  const current = load(job);
  assert.ok(requests[0].signal.aborted);
  requests[1].resolve(pose);
  await current;
  requests[0].resolve(null);
  await old;
  assert.deepEqual(displayed.at(-1), [pose]);
  await load(job);
  assert.equal(requests.length, 2);
  const next = load({ ...job, camera_revision: 'new' });
  requests[2].resolve(null);
  await next;
  assert.deepEqual(displayed.at(-1), []);
});

test('only canonical completed previews request overlays, failures do not block other people', async () => {
  const ids = [];
  const load = createOverlayLoader(async id => {
    ids.push(id);
    if (id === 'b') throw new Error('missing');
    return pose;
  }, data => { if (data.length) assert.deepEqual(data, [pose]); });
  await load({ ...job, has_annotated_video: true });
  await load({ ...job, status: 'waiting_user' });
  await load({ ...job, has_preview_video: false });
  assert.deepEqual(ids, []);
  await load({ ...job, scene: { people: [{ id: 'a' }, { id: 'b' }] } });
  assert.deepEqual(ids, ['a', 'b']);
});

test('frames without a usable projection connect valid 2D points in white only', () => {
  for (const projected of [null, [[null, null, null]]]) {
    const lines = [], colors = [];
    const ctx = new Proxy({}, {
      get: (_, key) => (...args) => { if (key === 'lineTo') lines.push(args); },
      set: (_, key, value) => { if (key === 'strokeStyle') colors.push(value); return true; },
    });
    drawPose(ctx, { s: 1, ox: 0, oy: 0 }, {
      ...pose, end: 12, observed: [[[5, 6], [7, 8], null]], projected,
    }, 12);
    assert.deepEqual(lines, [[7, 8]]);
    assert.equal(colors[1], '#fff');
    assert.ok(!colors.includes('#2ff3ce'));
  }
});
