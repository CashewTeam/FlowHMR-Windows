import { Matrix4, Quaternion, Vector3 } from "../vendor/three/three.module.min.js";

const EPSILON = 1e-8;
const PALM_DIGITS = [0, 3, 9, 6]; // index, middle, ring, little

function palmFromDirections(along, across) {
  if (along.lengthSq() < EPSILON) return null;
  along.normalize();
  across.addScaledVector(along, -across.dot(along));
  if (across.lengthSq() < EPSILON) return null;
  across.normalize();
  return new Quaternion().setFromRotationMatrix(
    new Matrix4().makeBasis(across, along, across.clone().cross(along)),
  );
}

export function palmBasis(points, wrist, index, middle, little) {
  if ([wrist, index, middle, little].some(i => !points[i])) return null;
  return palmFromDirections(points[middle].clone().sub(points[wrist]), points[index].clone().sub(points[little]));
}

function mappedPalm(points, wrist, bases, middle) {
  if (bases.length < 2) return null;
  const centre = points[middle]?.clone() ?? bases.reduce((sum, i) => sum.add(points[i]), new Vector3())
    .divideScalar(bases.length);
  return palmFromDirections(centre.sub(points[wrist]), points[bases[0]].clone().sub(points[bases.at(-1)]));
}

function fingerBasis(direction, palm) {
  const along = direction.clone().normalize();
  const normal = new Vector3(0, 0, 1).applyQuaternion(palm);
  normal.addScaledVector(along, -normal.dot(along));
  if (normal.lengthSq() < EPSILON) {
    normal.set(1, 0, 0).applyQuaternion(palm);
    normal.addScaledVector(along, -normal.dot(along));
  }
  normal.normalize();
  return new Quaternion().setFromRotationMatrix(
    new Matrix4().makeBasis(along, normal.clone().cross(along), normal),
  );
}

/** Calibrate each phalanx from its reference axis and palm normal, as in FlowHMR 2 MMR. */
export function fingerRestCorrections({ map, source, target, tailDirection, descends }) {
  const corrections = new Map();
  for (let side = 0; side < 2; side++) {
    const wrist = 20 + side, first = 22 + side * 15;
    const landmarks = [wrist, first, first + 3, first + 6];
    const fromPalm = palmBasis(source, ...landmarks);
    const toPalm = palmBasis(target, ...landmarks.map(j => map[j]));
    if (!fromPalm || !toPalm || landmarks.slice(1).some(j => !descends(map[j], map[wrist]))) continue;
    for (let joint = first; joint < first + 15; joint++) {
      const i = map[joint], part = (joint - first) % 3;
      if (i < 0 || !descends(i, map[wrist])) continue;
      // Match the source FBX display convention, where the terminal bone
      // extends along its incoming shaft. Target rigs may author a different tail.
      const from = part < 2 ? source[joint + 1].clone().sub(source[joint])
        : source[joint].clone().sub(source[joint - 1]);
      // A helper or display tail can point away from the next phalanx.
      // Use the bound chain first and retain authored tips at its end.
      const next = map[joint + 1], previous = map[joint - 1];
      let to = part < 2 && next >= 0 && descends(next, i)
        ? target[next].clone().sub(target[i]) : null;
      if (!(to?.lengthSq() >= EPSILON)) to = tailDirection(i);
      if (!(to?.lengthSq() >= EPSILON) && part > 0 && previous >= 0 && descends(i, previous)) {
        to = target[i].clone().sub(target[previous]);
      }
      if (!(from.lengthSq() >= EPSILON && to?.lengthSq() >= EPSILON)) continue;
      corrections.set(joint, fingerBasis(from, fromPalm).multiply(fingerBasis(to, toPalm).invert()).normalize());
    }
  }
  return corrections;
}

const MAX_SPREAD = 5 * Math.PI / 180;

/**
 * Fit the knuckle spacing in the reference hand. When an adjacent pair is
 * substantially closer for its finger lengths, share the correction across
 * both digits. Each digit rotates as one chain around its authored pivot.
 */
export function fingerSpreadRotations({ map, source, target, descends }) {
  const spread = new Map();
  for (let side = 0; side < 2; side++) {
    const wrist = 20 + side, first = 22 + 15 * side;
    const landmarks = [wrist, first, first + 3, first + 6];
    const fromPalm = palmBasis(source, ...landmarks);
    const toPalm = palmBasis(target, ...landmarks.map(j => map[j]));
    if (!fromPalm || !toPalm || landmarks.slice(1).some(j => !descends(map[j], map[wrist]))) continue;
    const fromAcross = new Vector3(1, 0, 0).applyQuaternion(fromPalm);
    const toAcross = new Vector3(1, 0, 0).applyQuaternion(toPalm);
    const normal = new Vector3(0, 0, 1).applyQuaternion(fromPalm);

    // Thumb opposition uses a different pivot and is independent of the
    // transverse knuckle spacing of the other four fingers.
    const length = (points, a, b, c) => points[a].distanceTo(points[b]) + points[b].distanceTo(points[c]);
    const digits = PALM_DIGITS.map((offset) => {
      const j = first + offset;
      const [a, b, c] = [map[j], map[j + 1], map[j + 2]];
      if (a < 0 || b < 0 || c < 0 || !descends(a, map[wrist]) || !descends(b, a) || !descends(c, b)) return null;
      const fromLength = length(source, j, j + 1, j + 2), toLength = length(target, a, b, c);
      return fromLength > 1e-5 && toLength > 1e-5 ? { j, a, fromLength, toLength, yaw: 0 } : null;
    });
    for (let i = 1; i < digits.length; i++) {
      const a = digits[i - 1], b = digits[i];
      if (!a || !b) continue;
      const fromGap = source[a.j].clone().sub(source[b.j]).dot(fromAcross);
      const toGap = target[a.a].clone().sub(target[b.a]).dot(toAcross);
      if (fromGap <= 1e-5 || toGap <= 1e-5) continue;
      const scaledGap = fromGap * (a.toLength + b.toLength) / (a.fromLength + b.fromLength);
      const deficit = scaledGap - 1.20 * toGap;
      if (deficit <= 0) continue;
      // Approximate the correction at 80% of the distance to the last
      // knuckle. This leaves space near the fingertips with a small turn.
      const correction = deficit / (.8 * (a.toLength ** 2 + b.toLength ** 2));
      a.yaw -= correction * a.toLength;
      b.yaw += correction * b.toLength;
    }
    for (const { j, yaw } of digits.filter(Boolean)) {
      const angle = Math.max(-MAX_SPREAD, Math.min(MAX_SPREAD, yaw));
      if (Math.abs(angle) > EPSILON) spread.set(j, new Quaternion().setFromAxisAngle(normal, angle));
    }
  }
  return spread;
}

/** Sample the fixed standard-pose spread in the captured wrist frame. */
export function fingerPoseSampler(motion, spread) {
  if (!spread.size) return (frame) => motion.quaternions.subarray(frame * 52 * 4, (frame + 1) * 52 * 4);
  const sampled = new Float32Array(52 * 4);
  const wrists = [new Quaternion(), new Quaternion()];
  const inverse = [new Quaternion(), new Quaternion()];
  const rotation = new Quaternion(), turn = new Quaternion();
  let lastFrame = -1;
  return (frame) => {
    if (frame === lastFrame) return sampled;
    sampled.set(motion.quaternions.subarray(frame * 52 * 4, (frame + 1) * 52 * 4));
    lastFrame = frame;
    for (let side = 0; side < 2; side++) {
      wrists[side].fromArray(sampled, (20 + side) * 4).normalize();
      inverse[side].copy(wrists[side]).invert();
    }
    for (const [joint, basis] of spread) {
      const side = joint < 37 ? 0 : 1;
      turn.copy(wrists[side]).multiply(basis).multiply(inverse[side]);
      for (let j = joint; j < joint + 3; j++) {
        rotation.fromArray(sampled, j * 4).premultiply(turn).toArray(sampled, j * 4);
      }
    }
    return sampled;
  };
}

/**
 * Use the target skin to check the reference fit against representative
 * gestures. Select a constant amount per hand for the whole clip.
 */
export function selectFingerSpread(motion, spread, measure) {
  const fit = new Map();
  if (!spread.size || !measure) return fit;
  const original = fingerPoseSampler(motion, fit);
  const half = new Map(Array.from(spread, ([j, q]) => [j, new Quaternion().slerp(q, .5)]));
  const samplers = [original, fingerPoseSampler(motion, half), fingerPoseSampler(motion, spread)];
  const handMask = Array.from(spread.keys()).reduce((mask, joint) => mask | (joint < 37 ? 1 : 2), 0);
  const probes = Math.min(motion.frames, 48);
  const scores = samplers.map(() => [0, 0]);
  const affected = samplers.map(() => [0, 0]);
  const neutral = new Float32Array(52 * 4);
  for (let i = 3; i < neutral.length; i += 4) neutral[i] = 1;
  const referenceMotion = { quaternions: neutral };
  const reference = [neutral, fingerPoseSampler(referenceMotion, half)(0),
    fingerPoseSampler(referenceMotion, spread)(0)].map(rotations => measure(rotations, handMask));
  for (let i = 0; i < probes; i++) {
    const frame = Math.round(i * (motion.frames - 1) / Math.max(1, probes - 1));
    samplers.forEach((sample, k) => {
      const counts = measure(sample(frame), handMask);
      for (let side = 0; side < 2; side++) {
        let total = 0;
        for (let p = side * 10; p < side * 10 + 10; p++) total += counts[p];
        scores[k][side] += total;
        affected[k][side] += Number(total > 0);
      }
    });
  }
  const accepted = [0, 1].map(side => {
    let best = 0;
    for (let k = 1; k < samplers.length; k++) {
      // Require an improvement on both the extent and frequency of
      // crossings, and prefer the smaller correction when scores are close.
      const intersectsAtRest = reference[k].slice(side * 10, side * 10 + 10)
        .some((count, pair) => count > reference[0][side * 10 + pair]);
      if (!intersectsAtRest && affected[k][side] <= affected[0][side] && scores[k][side] < .95 * scores[best][side]) best = k;
    }
    return best;
  });
  for (const [joint, q] of spread) {
    const k = accepted[joint < 37 ? 0 : 1];
    if (k) fit.set(joint, k === 1 ? half.get(joint) : q);
  }
  return fit;
}
