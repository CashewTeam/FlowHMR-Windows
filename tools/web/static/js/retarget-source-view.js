import { drawFigure, drawHand } from "./retarget-figure.js";
import { el } from "./utils.js";
import { message as m, setAttr } from "./i18n.js";
import { sourceBodyReference } from "./retarget-reference.js";

// The diagram faces the viewer: the character's left is on screen right.
const BODY = [
  [15,90,15,"head"], [12,90,32,"neck"], [9,90,61,"chest"],
  [6,90,76,"spine"], [3,90,92,"waist"], [0,90,110,"pelvis"],
  [13,103,45,"clavicle","left"], [14,77,45,"clavicle","right"],
  [16,116,40,"upper_arm","left"], [17,64,40,"upper_arm","right"],
  [18,155,40,"elbow","left"], [19,25,40,"elbow","right"],
  [20,193,40,"wrist","left"], [21,-13,40,"wrist","right"],
  [1,101,124,"hip","left"], [2,79,124,"hip","right"],
  [4,105,180,"knee","left"], [5,75,180,"knee","right"],
  [7,104,240,"ankle","left"], [8,76,240,"ankle","right"],
  [10,116,253,"toes","left"], [11,64,253,"toes","right"],
  ["root",90,276,"root"],
];
const BODY_LINKS = [[15,12,9,6,3,0], [9,13,16,18,20], [9,14,17,19,21], [0,1,4,7,10], [0,2,5,8,11]];
const HAND = [
  [22,58,124,"index",1], [23,49,86,"index",2], [24,42,58,"index",3],
  [25,80,118,"middle",1], [26,79,77,"middle",2], [27,78,42,"middle",3],
  [28,130,140,"pinky",1], [29,142,111,"pinky",2], [30,152,87,"pinky",3],
  [31,105,122,"ring",1], [32,111,83,"ring",2], [33,115,52,"ring",3],
  [34,55,188,"thumb",1], [35,32,159,"thumb",2], [36,12,133,"thumb",3],
];
const HAND_LINKS = [[22,23,24],[25,26,27],[28,29,30],[31,32,33],[34,35,36],[34,22,25,31,28]];
const byId = new Map([...BODY, ...HAND].map((node) => [node[0], node]));
const SVG = "http://www.w3.org/2000/svg";

export function jointLabel(id) {
  if (id >= 37) id -= 15;
  const [, , , part, detail] = byId.get(id);
  const joint = m(`pose.${part}`);
  if (typeof detail === "number") return m("pose.digit_joint", { joint, index: detail });
  if (detail) return m("pose.side_joint", { joint, side: m(`pose.${detail}`) });
  return joint;
}

export function drawRetargetSource(diagram, tab, mapped, selected, pick, required, rest, reference) {
  const isHand = tab !== "body", shift = tab === "right" ? 15 : 0;
  const wrist = tab === "right" ? 21 : 20;
  const nodes = isHand ? [...HAND, [wrist, 83, 236]] : restBody(rest,reference);
  const xs=nodes.map(([,x])=>x),ys=nodes.map(([, ,y])=>y);
  const bounds = isHand ? [-18,0,216,268] : [
    Math.min(...xs)-31, Math.min(...ys)-22,
    Math.max(...xs)-Math.min(...xs)+62, Math.max(...ys)-Math.min(...ys)+34,
  ];
  const layout = new Map(nodes.map((node) => [node[0], node]));
  const [minX,minY,width,height]=bounds;
  const layer=el("div","retarget-source-fit");
  diagram.style.setProperty("--source-fit-aspect",String(width/height));
  const svg = document.createElementNS(SVG, "svg");
  svg.setAttribute("viewBox", bounds.join(" "));
  svg.setAttribute("aria-hidden", "true");
  if (isHand) drawHand(svg, Boolean(shift));
  else drawFigure(svg, layout);
  for (const link of isHand ? HAND_LINKS : BODY_LINKS) {
    const line = document.createElementNS(SVG, "polyline");
    line.setAttribute("class", "pose-links");
    line.setAttribute("points", link.map((id) => layout.get(id).slice(1, 3).join(",")).join(" "));
    if (shift) line.setAttribute("transform", "translate(180 0) scale(-1 1)");
    svg.append(line);
  }
  if (isHand) {
    const palmLine = document.createElementNS(SVG, "polyline");
    palmLine.setAttribute("class", "pose-links");
    palmLine.setAttribute("points", "80,118 83,236");
    if (shift) palmLine.setAttribute("transform", "translate(180 0) scale(-1 1)");
    svg.append(palmLine);
  }
  layer.append(svg);
  for (const [original, x, y] of nodes) {
    const id = isHand && original >= 22 ? original + shift : original;
    const btn = el("button", "pose-node");
    btn.type = "button";
    btn.dataset.sourceBone = id;
    btn.style.left = `${100*((shift ? 180-x : x)-minX)/width}%`;
    btn.style.top = `${100*(y-minY)/height}%`;
    // Leave the centre of every neighbouring joint clickable when the view shrinks.
    const nearest=Math.min(...nodes.filter(([other])=>other!==original).map(([,u,v])=>Math.hypot(x-u,y-v)));
    if (nearest>0) btn.style.setProperty("--node-max-hit",`${130*nearest/width}cqw`);
    btn.classList.toggle("mapped", mapped(id) >= 0);
    btn.classList.toggle("required", required.includes(id));
    btn.setAttribute("aria-pressed", String(selected === id));
    const label=id==="root" ? m("retarget.motion_root") : jointLabel(id);
    setAttr(btn, "aria-label", label);
    setAttr(btn, "title", label);
    btn.onclick = () => pick(id);
    layer.append(btn);
  }
  diagram.replaceChildren(layer);
}

function restBody(rest, reference) {
  const points = sourceBodyReference(rest,reference);
  if (!points) {
    // A missing/invalid rest stream should never break mapping navigation.
    return BODY.map(([id,x,y,...label]) => {
      if(id>=18) {
        const side=id%2, angle=(reference.type==="a" ? reference.drops[side] : 0)*Math.PI/180;
        const [,shoulder,level]=byId.get(16+side), length=Math.abs(x-shoulder);
        return [id,shoulder-90+(side?-1:1)*length*Math.cos(angle),level+length*Math.sin(angle),...label];
      }
      return [id,x-90,y,...label];
    });
  }
  // Separate neighbouring spine buttons at small panel sizes without
  // changing the actual reference pose or the target skeleton.
  points[15][1] -= 6;
  const separation = Math.max(0, 15 - (points[6][1] - points[9][1]));
  points[9][1] -= separation * .6;
  points[6][1] += separation * .4;
  const bottom=Math.max(points[10][1],points[11][1]);
  return BODY.map(([id, , ,...label]) => id==="root" ?
    [id,0,bottom+23,...label] : [id,...points[id],...label]);
}
