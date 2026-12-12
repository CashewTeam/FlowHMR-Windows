import { Box3, Matrix4, Quaternion, Ray, Vector3 } from "three";

const LEAF_SIZE = 8;
const NO_CONTACT = new Uint16Array(20);
// Index, middle, ring, little palm order. The pair columns use SMPL-H order.
const SPREAD_PAIRS = [[0, 0, 1], [1, 0, 2], [2, 0, 3], [4, 1, 2], [5, 1, 3], [7, 3, 2]];

function triangleTree(triangles) {
  const bounds = new Box3();
  if (triangles.length <= LEAF_SIZE) return { bounds, triangles };
  for (const triangle of triangles) bounds.expandByPoint(triangle.center);
  const { x, y, z } = bounds.getSize(new Vector3());
  const axis = x >= y && x >= z ? "x" : y >= z ? "y" : "z";
  triangles.sort((a, b) => a.center[axis] - b.center[axis]);
  const half = triangles.length >> 1;
  return { bounds, left: triangleTree(triangles.slice(0, half)), right: triangleTree(triangles.slice(half)) };
}

function refit(node) {
  node.bounds.makeEmpty();
  if (node.triangles) {
    for (const face of node.triangles) node.bounds.union(face.bounds.setFromPoints(face.points));
  } else {
    refit(node.left);
    refit(node.right);
    node.bounds.union(node.left.bounds).union(node.right.bounds);
  }
}

/** Compile triangles dominated by each digit; skin only those vertices per check. */
function fingerSurface(mesh, map, slots, localPoint) {
  const { attributes, index } = mesh.geometry ?? {};
  if (!attributes?.position || !attributes.skinIndex || !attributes.skinWeight) return null;
  const { position, skinIndex, skinWeight } = attributes;
  const byBone = new Int8Array(slots).fill(-1);
  for (let joint = 22; joint < map.length; joint++) {
    if (map[joint] >= 0) byBone[map[joint]] = Math.floor((joint - 22) / 3);
  }
  const labels = new Int8Array(position.count).fill(-1);
  const weights = new Float64Array(10);
  for (let i = 0; i < position.count; i++) {
    weights.fill(0);
    for (let k = 0; k < 4; k++) {
      const digit = byBone[skinIndex.getComponent(i, k)];
      if (digit >= 0) weights[digit] += skinWeight.getComponent(i, k);
    }
    labels[i] = weights.findIndex(weight => weight >= .65);
  }
  const faces = Array.from({ length: 10 }, () => []);
  const vertices = [new Map(), new Map()];
  const mergeProbes = !index && !mesh.geometry.morphAttributes?.position?.length;
  const point = new Vector3();
  for (let i = 0; i + 2 < (index?.count ?? position.count); i += 3) {
    const ids = index ? [index.getX(i), index.getX(i + 1), index.getX(i + 2)] : [i, i + 1, i + 2];
    const digit = labels[ids[0]];
    if (digit < 0 || ids.some(id => labels[id] !== digit)) continue;
    const probes = vertices[Math.floor(digit / 5)];
    const center = new Vector3();
    const points = ids.map(id => {
      center.add(point.fromBufferAttribute(position, id));
      // FBX triangle lists often repeat an identical weighted vertex for
      // every incident face. Share its evaluated point without changing faces.
      const key = mergeProbes ? [point.x, point.y, point.z,
        skinIndex.getX(id), skinIndex.getY(id), skinIndex.getZ(id), skinIndex.getW(id),
        skinWeight.getX(id), skinWeight.getY(id), skinWeight.getZ(id), skinWeight.getW(id)].join(",") : id;
      if (!probes.has(key)) {
        const influences = [];
        for (let k = 0; k < 4; k++) {
          const bone = skinIndex.getComponent(id, k), weight = skinWeight.getComponent(id, k);
          if (weight > 0 && bone < slots) influences.push({ bone, weight, local: localPoint(id, bone) });
        }
        probes.set(key, { influences, position: new Vector3() });
      }
      return probes.get(key).position;
    });
    faces[digit].push({ points, center, bounds: new Box3() });
  }
  if (!vertices.some(probes => probes.size)) return null;
  const trees = faces.map(triangleTree);

  const ray = new Ray(), hit = new Vector3(), sample = new Vector3();
  const measurements = new Uint16Array(20);
  function crosses(a, b) {
    for (let i = 0; i < 3; i++) {
      const start = a[i], end = a[(i + 1) % 3];
      ray.origin.copy(start);
      const length = ray.direction.subVectors(end, start).length();
      if (length === 0) continue;
      ray.direction.divideScalar(length);
      if (!ray.intersectTriangle(b[0], b[1], b[2], false, hit)) continue;
      const distance = hit.sub(start).dot(ray.direction);
      if (distance > length * 1e-5 && distance < length * (1 - 1e-5)) return true;
    }
    return false;
  }

  function intersectionCount(a, b) {
    if (a.bounds.isEmpty() || b.bounds.isEmpty() || !a.bounds.intersectsBox(b.bounds)) return 0;
    if (!a.triangles) return intersectionCount(a.left, b) + intersectionCount(a.right, b);
    if (!b.triangles) return intersectionCount(a, b.left) + intersectionCount(a, b.right);
    let count = 0;
    for (const x of a.triangles) for (const y of b.triangles) {
      if (x.bounds.intersectsBox(y.bounds) && (crosses(x.points, y.points) || crosses(y.points, x.points))) count++;
    }
    return count;
  }

  return (skinPoint, hands) => {
    for (let side = 0; side < 2; side++) if (hands & (1 << side)) {
      for (const { influences, position } of vertices[side].values()) {
        position.set(0, 0, 0);
        for (const { bone, weight, local } of influences) position.addScaledVector(skinPoint(sample.copy(local), bone), weight);
      }
      const first = 5 * side;
      for (let digit = first; digit < first + 5; digit++) refit(trees[digit]);
      let pair = side * 10;
      for (let a = first; a < first + 5; a++) for (let b = a + 1; b < first + 5; b++) {
        measurements[pair++] = Math.min(65535, intersectionCount(trees[a], trees[b]));
      }
    }
    return measurements.slice();
  };
}

export function pmxFingerContact(mesh, map, bindPosition, bindRotation, meshPosition, meshRotation, scale) {
  const inverse = bindRotation.map(rotation => rotation.clone().invert());
  const test = fingerSurface(mesh, map, inverse.length, (vertex, bone) =>
    new Vector3().fromBufferAttribute(mesh.geometry.attributes.position, vertex).multiplyScalar(scale)
      .applyQuaternion(meshRotation).add(meshPosition).sub(bindPosition[bone]).applyQuaternion(inverse[bone]));
  return test && ((positions, rotations, hands) =>
    test((point, bone) => point.applyQuaternion(rotations[bone]).add(positions[bone]), hands));
}

function crowdedDigits(before, after, hands, includeThumbs = true) {
  let mask = 0;
  for (let side = 0; side < 2; side++) {
    if (!(hands & (1 << side))) continue;
    let pair = side * 10;
    for (let a = 0; a < 5; a++) for (let b = a + 1; b < 5; b++, pair++) {
      if (b === 4 && !includeThumbs) continue;
      if (after[pair] > before[pair]) mask |= ((1 << a) | (1 << b)) << (side * 5);
    }
  }
  return mask;
}

/** Sample the skin after playback has interpolated the scene's bone transforms. */
export function posedFingerContact(root, bones, test) {
  const positions = bones.map(() => new Vector3()), rotations = bones.map(() => new Quaternion());
  const parentInverse = new Matrix4(), matrix = new Matrix4(), scale = new Vector3();
  return hands => {
    if (root.parent) parentInverse.copy(root.parent.matrixWorld).invert();
    else parentInverse.identity();
    for (const [i, bone] of bones.entries()) {
      matrix.multiplyMatrices(parentInverse, bone.matrixWorld).decompose(positions[i], rotations[i], scale);
    }
    return test(positions, rotations, hands);
  };
}

export function fingerPlayback(root, sources, baseline, measure) {
  if (!measure) return null;
  const joints = Array.from(sources.entries()).filter(([, bone]) => bone);
  const length = 52 * 4;
  const reference = new Float32Array(length), interpolated = new Float32Array(length);
  const offsets = sources.map(() => new Quaternion());
  const start = new Quaternion(), end = new Quaternion(), offset = new Quaternion();
  const probes = [.5, .25, .75];
  const maxTurn = Math.PI / 120;
  let active = 0;
  const updateBone = bone => { if (!bone.matrixAutoUpdate) bone.updateMatrix(); };

  function apply(t) {
    if (!active) return;
    // The adjustment and its slope go to zero at the original keys.
    const weight = (4 * t * (1 - t)) ** 2;
    for (const [i, bone] of joints) if (active & (i < 37 ? 1 : 2)) {
      bone.quaternion.premultiply(offset.identity().slerp(offsets[i], weight)).normalize();
      updateBone(bone);
    }
    root.updateMatrixWorld(true);
  }

  return {
    baseline,
    prepare(a, b, poseAt) {
      active = 0;
      const greatest = [0, 0], samples = [];
      const affected = new Uint8Array(20);
      for (const t of probes) {
        poseAt(t);
        let hands = 0;
        for (const [i, bone] of joints) {
          start.fromArray(a, i * 4).normalize().slerp(end.fromArray(b, i * 4).normalize(), t).toArray(reference, i * 4);
          bone.quaternion.toArray(interpolated, i * 4);
          if (Math.abs(start.dot(bone.quaternion)) < 1 - 1e-10) hands |= i < 37 ? 1 : 2;
        }
        // Record all three intermediate poses, including those with no adjustment.
        const regular = hands ? measure(hands) : null;
        samples.push({ t, hands, regular });
        if (!hands || !regular.some(Boolean)) continue;
        for (const [i, bone] of joints) {
          bone.quaternion.fromArray(reference, i * 4).normalize();
          updateBone(bone);
        }
        root.updateMatrixWorld(true);
        const prior = measure(hands);
        const crowded = crowdedDigits(prior, regular, hands);
        for (const side of [0, 1]) {
          const first = side * 10;
          if (!(hands & (1 << side))) continue;
          let score = 0;
          for (let pair = first; pair < first + 10; pair++) score += Math.max(0, regular[pair] - prior[pair]);
          if (score <= greatest[side]) continue;
          greatest[side] = score;
          for (let pair = first; pair < first + 10; pair++) affected[pair] = regular[pair] > prior[pair];
          for (const [i] of joints) if ((i < 37 ? 0 : 1) === side) {
            offsets[i].identity();
            if (!(crowded & (1 << Math.floor((i - 22) / 3)))) continue;
            start.fromArray(interpolated, i * 4).normalize();
            end.fromArray(reference, i * 4).normalize();
            offsets[i].copy(start).rotateTowards(end, maxTurn).multiply(start.invert()).normalize();
          }
          active |= 1 << side;
        }
      }
      // Preserve a contact already present on a captured key. In particular,
      // identical poses must not pulse as playback crosses the midpoint.
      for (const t of [0, 1]) {
        if (!active) break;
        poseAt(t);
        const authored = measure(active);
        for (let pair = 0; pair < 20; pair++) {
          if (affected[pair] && authored[pair]) active &= ~(pair < 10 ? 1 : 2);
        }
      }
      let improved = 0;
      for (const sample of samples) {
        if (!active) break;
        poseAt(sample.t);
        const regular = (sample.hands & active) === active ? sample.regular : measure(active);
        apply(sample.t);
        const softened = measure(active);
        for (const side of [0, 1]) if (active & (1 << side)) {
          const first = side * 10;
          for (let pair = first; pair < first + 10; pair++) {
            if (softened[pair] > regular[pair]) active &= ~(1 << side);
            if (softened[pair] < regular[pair]) improved |= 1 << side;
          }
        }
      }
      active &= improved;
    },
    apply,
  };
}
