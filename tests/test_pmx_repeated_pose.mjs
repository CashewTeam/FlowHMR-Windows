import assert from 'node:assert/strict';
import { registerHooks } from 'node:module';
import { test } from 'node:test';
import { Bone, Group, Quaternion, Vector3 } from '../tools/web/static/vendor/three/three.module.min.js';

const three = new URL('../tools/web/static/vendor/three/three.module.min.js', import.meta.url).href;
const hook = registerHooks({
  resolve(name, context, next) {
    return name === 'three' ? { url:three, shortCircuit:true } : next(name, context);
  },
});
const { fingerPlayback } = await import('../tools/web/static/js/pmx-finger-contact.js');
const { interpolateRig } = await import('../tools/web/static/js/interpolate-rig.js');
hook.deregister();

test('holding an authored finger contact does not introduce a pulse between keys', () => {
  const root = new Group(), bone = new Bone();
  root.add(bone);
  const nodes = Array(52).fill(null);
  nodes[22] = bone;
  const rest = new Float32Array(52 * 4);
  rest[22 * 4 + 3] = 1;
  const original = new Quaternion().setFromAxisAngle(new Vector3(1,0,0), .6);
  const guard = fingerPlayback(root, nodes, rest, () => {
    const counts = new Uint16Array(20);
    counts[0] = bone.quaternion.angleTo(original) < .01 ? 1 : 0;
    return counts;
  });
  const rig = interpolateRig({fingerPlayback:guard, apply() {
    bone.quaternion.copy(original);
    return true;
  }}, root, 2);
  for (const frame of [0, .25, .5, .75, 1, .5, 0]) {
    assert.ok(rig.apply(frame));
    assert.ok(bone.quaternion.angleTo(original) < 1.e-6, 'frame ' + frame);
  }
});
