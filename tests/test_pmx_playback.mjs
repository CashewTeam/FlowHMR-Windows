import assert from 'node:assert/strict';
import { registerHooks } from 'node:module';
import { after, test } from 'node:test';
import { Bone, Group, Quaternion } from '../tools/web/static/vendor/three/three.module.min.js';


const three = new URL('../tools/web/static/vendor/three/three.module.min.js', import.meta.url).href;
const hook = registerHooks({
  resolve(specifier, context, next) {
    return specifier === 'three' ? { url: three, shortCircuit: true } : next(specifier, context);
  },
});
after(() => hook.deregister());
const { mapBones } = await import('../tools/web/static/js/pmx-retarget.js');
const { normalizePmxThumbOffsets } = await import('../tools/web/static/js/pose-offsets.js');
const { reusablePresets, skeletonPaths } = await import('../tools/web/static/js/retarget-presets.js');
const { fingerPlayback } = await import('../tools/web/static/js/pmx-finger-contact.js');
const { interpolateRig } = await import('../tools/web/static/js/interpolate-rig.js');
const turn = (axis, angle) => new Quaternion().setFromAxisAngle({ x:axis[0], y:axis[1], z:axis[2] }, angle);

test('stock PMX 1/2 thumbs omit the metacarpal, while 0/1/2 thumbs retain it', () => {
  const bones = [
    ['左手首', -1], ['左親指１', 0], ['左親指２', 1],
    ['右手首', -1], ['右親指０', 3], ['右親指１', 4], ['右親指２', 5],
  ].map(([name, parent], index) => ({ name, parent, index }));
  const map = mapBones(bones);
  assert.deepEqual(Array.from(map.slice(34, 37)), [-1, 1, 2]);
  assert.deepEqual(Array.from(map.slice(49, 52)), [4, 5, 6]);
});

test('legacy stock thumb offsets stay on the original PMX bones after reload', () => {
  const before = { pmxBaselineVersion: 1, boneOffsets: { rotations: {34: [5, 0, 0], 35: [0, 7, 0], 49: [0, 0, 9]},
    translations: {34: [.1, 0, 0]} } };
  const upgraded = normalizePmxThumbOffsets(before, [34]);
  assert.deepEqual(upgraded.boneOffsets, { rotations: {35: [5, 0, 0], 36: [0, 7, 0], 49: [0, 0, 9]},
    translations: {35: [.1, 0, 0]} });
  assert.deepEqual(normalizePmxThumbOffsets(upgraded, [34]), upgraded);
  const custom = { version: 1, map: Array.from({ length: 52 }, (_, j) => j), ...before.boneOffsets };
  assert.deepEqual(normalizePmxThumbOffsets({...before, retarget:custom}, [34]).retarget.map, custom.map);
  assert.deepEqual(normalizePmxThumbOffsets({...before, retarget:custom}, [34]).retarget.rotations, custom.rotations);
});

test('legacy reusable PMX presets keep their matched thumb bones and offsets', () => {
  const bones = Array.from({ length: 52 }, (_, j) => ({name: `bone${j}`, parent: -1}));
  const skeleton = skeletonPaths(bones);
  const map = bones.map((_, j) => j === 34 ? -1 : j);
  const ik = {leftFoot: -1, rightFoot: -1, leftHand: -1, rightHand: -1};
  const native = {map, root: -1, ik};
  const links = map.map((id) => skeleton.paths[id] ?? null);
  [links[34], links[35], links[36]] = [links[35], links[36], null];
  const saved = {id: 'preset', name: 'PMX', version: 1, kind: 'pmx', builtin: 'pmx', links,
    ik: Object.fromEntries(Object.keys(ik).map((slot) => [slot, null])),
    offsets: {pmxBaselineVersion: 1, boneOffsets: {rotations: {34: [7, 0, 0]}}}};
  const [preset] = reusablePresets({saved}, {kind: 'pmx', bones, skeleton, builtin: 'pmx', native, shortThumbs: [34]});
  assert.deepEqual(preset.profile.map, map);
  assert.deepEqual(preset.offsets.boneOffsets.rotations, {35: [7, 0, 0]});
});

test('playback corrects contact with a small continuous arc and keeps the captured keys', () => {
  const root = new Group(), bone = new Bone();
  root.add(bone);
  const nodes = Array(52).fill(null);
  nodes[22] = bone;
  const baseline = new Float32Array(52 * 4);
  baseline[22 * 4 + 3] = 1;
  const angle = () => bone.quaternion.angleTo(new Quaternion());
  const guard = fingerPlayback(root, nodes, baseline, () => {
    const counts = new Uint16Array(20);
    counts[0] = angle() > .59 && angle() < .61 ? 1 : 0;
    return counts;
  });
  const rig = interpolateRig({ fingerPlayback: guard, apply(frame) {
    bone.quaternion.copy(turn([1, 0, 0], frame === 0 ? .4 : .8));
    return true;
  } }, root, 2);
  const clearance = Math.PI / 120;
  for (const [frame, expected] of [[0,.4], [.25,.5-clearance*.5625], [.5,.6-clearance],
    [.75,.7-clearance*.5625], [1,.8], [.5,.6-clearance], [0,.4]]) {
    assert.ok(rig.apply(frame));
    assert.ok(Math.abs(angle() - expected) < 1e-6);
  }
});

test('playback rejects a correction that adds contact next to the problem frame', () => {
  const root = new Group(), bone = new Bone();
  root.add(bone);
  const nodes = Array(52).fill(null);
  nodes[22] = bone;
  const baseline = new Float32Array(52 * 4);
  baseline[22 * 4 + 3] = 1;
  const angle = () => bone.quaternion.angleTo(new Quaternion());
  const guard = fingerPlayback(root, nodes, baseline, () => {
    const counts = new Uint16Array(20);
    const value = angle();
    counts[0] = value > .59 && value < .61 || value > .48 && value < .495 ? 1 : 0;
    return counts;
  });
  const rig = interpolateRig({ fingerPlayback: guard, apply(frame) {
    bone.quaternion.copy(turn([1, 0, 0], frame === 0 ? .4 : .8));
    return true;
  } }, root, 2);
  for (const [frame, expected] of [[.25,.5], [.5,.6], [.75,.7]]) {
    assert.ok(rig.apply(frame));
    assert.ok(Math.abs(angle() - expected) < 1e-6);
  }
});

test('unrelated and three-segment chains retain their mappings', () => {
  for (const names of [['左手首', '左親指１', '左親指２', '左親指３'], ['leftHand','leftThumb1','leftThumb2']]) {
    const bones = names.map((name, index) => ({name, index, parent:index-1}));
    assert.deepEqual([...mapBones(bones).slice(34, 37)], [1, 2, names.length === 4 ? 3 : -1]);
  }
  const detached = ['左手首','左親指１','左親指２'].map((name,index) => ({name,index,parent:-1}));
  assert.deepEqual([...mapBones(detached).slice(34,37)], [1,2,-1]);
});
