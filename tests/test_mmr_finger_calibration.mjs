import assert from "node:assert/strict";
import { test } from "node:test";
import { Quaternion, Vector3 } from "../tools/web/static/vendor/three/three.module.min.js";
import { fingerPoseSampler, fingerRestCorrections, fingerSpreadRotations, selectFingerSpread } from "../tools/web/static/js/retarget-hand-pose.js";

const pitch = radians => new Quaternion().setFromAxisAngle(new Vector3(1, 0, 0), radians);
const roll = radians => new Quaternion().setFromAxisAngle(new Vector3(0, 1, 0), radians);

function hand() {
  const source = Array.from({ length: 52 }, () => new Vector3());
  const map = new Int32Array(52).fill(-1);
  const parents = new Int32Array(52).fill(-1);
  map[20] = 20;
  for (const [first, across] of [[22, .04], [25, 0], [28, -.04], [31, -.02]]) {
    for (let k = 0; k < 3; k++) {
      const joint = first + k;
      map[joint] = joint;
      parents[joint] = k === 0 ? 20 : joint - 1;
      source[joint].set(across, .08 + k * .02, 0);
    }
  }
  const heading = roll(.53);
  const target = source.map(p => p.clone().multiplyScalar(.8).applyQuaternion(heading));
  return { map, source, target, parents, heading,
    descends(i, ancestor) {
      for (let parent = parents[i]; parent >= 0; parent = parents[parent]) {
        if (parent === ancestor) return true;
      }
      return false;
    },
  };
}

test("standard-pose axes preserve roll and use the authored terminal direction", () => {
  const rig = hand();
  const tailReference = rig.heading.clone().multiply(pitch(.18));
  const tail = new Vector3(0, .02, 0).applyQuaternion(tailReference);
  const result = fingerRestCorrections({ ...rig, tailDirection: i => i === 33 ? tail : null });

  for (const angle of [0, .25, .8, -.63]) {
    const sourcePose = pitch(angle).multiply(roll(angle / 2));
    const targetPose = sourcePose.clone().multiply(result.get(33)).multiply(tailReference);
    assert.ok(sourcePose.angleTo(targetPose.normalize()) < 1e-7);
  }
  assert.ok(result.get(32).angleTo(rig.heading.clone().invert()) < 1e-7);
});

test("missing and unrelated finger anchors fall back without inventing axes", () => {
  const rig = hand();
  const args = { ...rig, tailDirection: () => null };
  rig.parents[31] = -1;
  assert.equal(fingerRestCorrections(args).has(33), false);
  rig.map[25] = -1;
  assert.equal(fingerRestCorrections(args).size, 0);
});

test("a compressed pair shares a fixed correction while preserving the digit's articulation", () => {
  const rig = hand();
  assert.equal(fingerSpreadRotations(rig).size, 0);
  // Move the entire ring chain in its authored hand plane, leaving bone length intact.
  const shift = new Vector3(.009, 0, 0).applyQuaternion(rig.heading);
  for (const j of [31, 32, 33]) rig.target[j].add(shift);
  const spread = fingerSpreadRotations(rig);
  assert.deepEqual([...spread.keys()], [25, 31]);
  assert.ok(new Vector3(0, 1, 0).applyQuaternion(spread.get(25)).x > 0);
  assert.ok(new Vector3(0, 1, 0).applyQuaternion(spread.get(31)).x < 0);
  assert.ok(spread.get(31).angleTo(new Quaternion()) <= 5 * Math.PI / 180 + 1e-7);

  const quaternions = new Float32Array(2 * 52 * 4);
  const wrist = roll(.65), proximal = wrist.clone().multiply(pitch(.32));
  for (let f = 0; f < 2; f++) {
    for (let j = 0; j < 52; j++) wrist.toArray(quaternions, (52 * f + j) * 4);
    proximal.toArray(quaternions, (52 * f + 31) * 4);
    proximal.clone().multiply(pitch(.18 + .55 * f)).toArray(quaternions, (52 * f + 32) * 4);
  }
  const sample = fingerPoseSampler({ quaternions }, spread);
  for (let f = 0; f < 2; f++) {
    const original = quaternions.subarray(f * 208, (f + 1) * 208), adapted = sample(f);
    const relative = (rotations) => new Quaternion().fromArray(rotations, 31 * 4).normalize().invert()
      .multiply(new Quaternion().fromArray(rotations, 32 * 4).normalize());
    assert.ok(relative(original).angleTo(relative(adapted)) < 1e-6);
    assert.deepEqual(adapted.slice(34 * 4, 37 * 4), original.slice(34 * 4, 37 * 4));
  }
});

test("reference fitting rejects a new neutral collision even when sampled frames improve", () => {
  const candidate = new Map([[31, new Quaternion().setFromAxisAngle(new Vector3(0, 0, 1), .06)]]);
  const quaternions = Float32Array.from(Array.from({ length: 52 }, () => pitch(.25).toArray()).flat());
  const motion = { quaternions, frames: 1 };
  const measure = (rotations) => {
    const counts = new Uint16Array(20);
    const hasMotion = Math.abs(rotations[0]) > .01;
    const frame = new Quaternion().fromArray(rotations, 31 * 4);
    const baseline = hasMotion ? pitch(.25) : new Quaternion();
    const adapted = frame.normalize().angleTo(baseline) > .01;
    counts[4] = hasMotion && !adapted ? 10 : (!hasMotion && adapted ? 1 : 0);
    return counts;
  };
  assert.equal(selectFingerSpread(motion, candidate, measure).size, 0);
  const fit = selectFingerSpread(motion, candidate, rotations => Math.abs(rotations[0]) > .01
    ? measure(rotations) : new Uint16Array(20));
  assert.ok(Math.abs(fit.get(31).angleTo(new Quaternion()) - .03) < 1e-7);
});

test("mapped phalanges take priority over off-axis helper tails", () => {
  const rig = hand();
  const stray = new Vector3(.03, 0, 0);
  const result = fingerRestCorrections({ ...rig, tailDirection: i => i === 22 || i === 23 ? stray : null });
  for (const joint of [22, 23]) assert.ok(result.get(joint).angleTo(rig.heading.clone().invert()) < 1e-7);
  rig.target[23].copy(rig.target[22]);
  const tail = new Vector3(0, .02, 0).applyQuaternion(rig.heading);
  const fallback = fingerRestCorrections({ ...rig, tailDirection: () => tail });
  assert.ok(fallback.get(22).angleTo(rig.heading.clone().invert()) < 1e-7);
});
