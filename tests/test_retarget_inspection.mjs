import assert from "node:assert/strict";
import { registerHooks } from "node:module";
import { test } from "node:test";
import { Bone, Group, Quaternion, Vector3 } from "../tools/web/static/vendor/three/three.module.min.js";

const three = new URL("../tools/web/static/vendor/three/three.module.min.js", import.meta.url).href;
registerHooks({resolve(specifier, context, next) {
  return specifier === "three" ? {url:three, shortCircuit:true} : next(specifier,context);
}});
const { createBoneInspection } = await import("../tools/web/static/js/retarget-inspection.js");

const { correctionTargets } = await import("../tools/web/static/js/retarget-profile.js");

test("3D correction picks follow the bound pivot and the limb, independent of names or screen depth", () => {
  const bone = (parent, x, z=0) => ({parent, position:[x,0,z]});
  const bones = [
    bone(-1,0), bone(0,1), bone(1,1), bone(2,2), bone(3,2), // shoulder and arm with coincident helpers
    bone(4,2.5), bone(5,3), {...bone(4,2.3), rotationDriver:5}, // twist, elbow, twist follower
    bone(0,2,1), bone(4,2,-1), // projected overlap with a different limb and an accessory
    {...bone(0,3), rotationDriver:6},
  ];
  const map = [0,2,4,6,8];
  const hits = correctionTargets(bones,map);
  assert.equal(hits.get(1),2);
  assert.equal(hits.get(3),4);
  assert.equal(hits.get(4),4);
  assert.equal(hits.get(5),4);
  assert.equal(hits.get(7),4);
  assert.equal(hits.get(8),8);
  assert.equal(hits.has(9),false);
  assert.equal(hits.get(10),6);
  // An explicit remap must take precedence over the previous alias.
  map[2] = 3;
  assert.equal(correctionTargets(bones,map).get(3),3);
});

function fixture() {
  const mesh=new Group(), bones=[];
  for(const x of [0, 2]) {
    const base=new Bone(), tip=new Bone();
    base.position.x=x;
    tip.position.y=1;
    mesh.add(base);
    base.add(tip);
    bones.push(base,tip);
  }
  const asset={kind:"fbx",clone:()=>mesh,getRig:()=>({manualBones:bones}),releaseClone(){}};
  const view=createBoneInspection(asset,null);
  view.align([new Vector3(1,0,0),new Vector3(0,1,0),new Vector3(0,0,1)],new Vector3());
  const correction=angle=>({rotation:[0,0,angle],translation:[0,0,0]});
  return {view,correction};
}

function close(actual, x, y) {
  assert.ok(actual.distanceTo(new Vector3(x,y,0)) < 1e-9, actual.toArray().join(","));
}

test("switching joints, changing the view basis, and resetting one joint preserve other corrections", () => {
  const {view,correction}=fixture();
  const first=new Map([[0,correction(90)]]);
  view.setCorrections(first);
  view.begin(2,"rotate");
  close(view.pose().positions[1],-1,0);
  view.end();
  view.setCorrections(new Map([...first,[2,correction(-90)]]));
  close(view.pose().positions[1],-1,0);
  close(view.pose().positions[3],3,0);

  view.align([new Vector3(1,0,0),new Vector3(0,1,0),new Vector3(0,0,1)],new Vector3(1,0,0));
  close(view.pose().positions[1],-2,0);
  close(view.pose().positions[3],2,0);
  view.setCorrections(new Map([[2,correction(-90)]]));
  close(view.pose().positions[1],-1,1);
  close(view.pose().positions[3],2,0);
});

test("committing a drag reproduces the inspected pose on top of existing offsets", () => {
  const {view,correction}=fixture();
  const camera={getWorldQuaternion:q=>q.setFromAxisAngle(new Vector3(0,1,0),.4)};
  const offsets=new Map([[0,correction(45)],[2,{rotation:[10,-25,30],translation:[.15,.2,0]}]]);
  view.setCorrections(offsets);
  for(const [mode,group] of [["rotate","rotations"],["move","translations"]]) {
    view.begin(2,mode);
    view.drag(22,-16,camera,.003);
    const expected=view.pose().positions.map(p=>p.clone());
    const edit=view.edit();
    assert.equal(edit.group,group);
    view.end();
    assert.equal(view.edit(),undefined);
    offsets.get(2)[mode==="rotate"?"rotation":"translation"]=edit.values;
    view.setCorrections(offsets);
    view.pose().positions.forEach((p,i)=>assert.ok(p.distanceTo(expected[i])<1e-8));
  }
});

test("a temporary probe layers on accumulated corrections and exits without replacing them", () => {
  const {view,correction}=fixture();
  view.setCorrections(new Map([[0,correction(90)],[2,correction(-90)]]));
  view.begin(2,"move");
  const camera={getWorldQuaternion:q=>q.copy(new Quaternion())};
  view.drag(1,0,camera,.25);
  close(view.pose().positions[1],-1,0);
  close(view.pose().positions[3],3.25,0);
  view.drag(1,0,camera,.25);
  close(view.pose().positions[3],3.25,0);
  view.end();
  close(view.pose().positions[1],-1,0);
  close(view.pose().positions[3],3,0);
});
