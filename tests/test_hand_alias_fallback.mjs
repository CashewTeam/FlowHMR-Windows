import assert from "node:assert/strict";
import { registerHooks } from "node:module";
import { test } from "node:test";

const three = new URL("../tools/web/static/vendor/three/three.module.min.js", import.meta.url).href;
registerHooks({
  resolve(specifier, context, next) {
    return specifier === "three" ? { url: three, shortCircuit: true } : next(specifier, context);
  },
});
const { createHandNamePicker } = await import("../tools/web/static/js/retarget-hand-names.js");
const { mapBones } = await import("../tools/web/static/js/pmx-retarget.js");

const rig = entries => entries.map(([name, parent], index) => ({ name, parent, index }));
const empty = () => new Array(52).fill(-1);

test("rebinding a wrist keeps the PMX short thumb on the two phalanges", () => {
  const bones = rig([
    ["左手首", -1], ["左親指１", 0], ["左親指２", 1],
    ["右手首", -1], ["右親指1", 3], ["右親指2", 4],
  ]);
  const pick = createHandNamePicker(bones);
  const stock = mapBones(bones);
  const map = empty();
  map[20] = 0;
  for (const first of [34, 49]) {
    const expected = Array.from(stock.slice(first, first + 3));
    assert.equal(expected[0], -1);
    assert.deepEqual(pick(map).slice(first, first + 3), expected);
    map[first + 2] = expected[2];
    assert.deepEqual(pick(map).slice(first, first + 3), expected);
  }
  assert.equal(map[35], -1);
  map[34] = 1;
  assert.deepEqual(pick(map).slice(34, 37), [1, -1, 2]);
});

test("complete and non-PMX numeric chains keep their numbering", () => {
  for (const [names, expected] of [
    [["左親指０", "左親指１", "左親指２"], [1, 2, 3]],
    [["左親指１", "左親指２", "左親指３"], [1, 2, 3]],
    [["LeftHandThumb1", "LeftHandThumb2"], [1, 2, -1]],
    [["LeftThumbMetacarpal", "LeftThumbProximal", "LeftThumbDistal"], [1, 2, 3]],
    [["LeftThumbProximal", "LeftThumbIntermediate", "LeftThumbDistal"], [1, 2, 3]],
  ]) {
    const bones = rig([["左手首", -1], ...names.map((name, i) => [name, i])]);
    assert.deepEqual(createHandNamePicker(bones)(empty()).slice(34, 37), expected);
  }
});

test("a sibling or an ambiguous name is not evidence for a short thumb", () => {
  const bones = rig([["左手首", -1], ["左親指１", 0], ["左親指２", 0]]);
  assert.deepEqual(createHandNamePicker(bones)(empty()).slice(34, 37), [1, -1, -1]);
  bones.push({ name: "左親指２", parent: 1, index: 3 });
  assert.deepEqual(createHandNamePicker(bones)(empty()).slice(34, 37), [1, 3, -1]);
});
