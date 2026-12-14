// The silhouette and the clickable joints share the same SVG coordinates.
// The outline follows each arm as the reference switches between T and A.
const SVG = "http://www.w3.org/2000/svg";

function silhouette(svg, d, transform) {
  const path = document.createElementNS(SVG, "path");
  path.setAttribute("class", "retarget-silhouette");
  path.setAttribute("d", d);
  if (transform) path.setAttribute("transform", transform);
  svg.append(path);
}

// Interpolate along a bone, then move outwards along its normal. The
// first coordinate always increases towards the outside of the body.
function shaft(a, b) {
  const dx = b[0] - a[0], dy = b[1] - a[1];
  const length = Math.hypot(dx, dy) || 1;
  return (t, width) => [a[0] + dx*t + dy/length*width, a[1] + dy*t - dx/length*width];
}

function outline(layout, side) {
  const sign = side ? -1 : 1;
  const at = id => [sign * layout.get(id)[1], layout.get(id)[2]];
  const point = ([x,y], dx = 0, dy = 0) => (sign * (x + dx)) + " " + (y + dy);
  const neck = at(12), chest = at(9), waist = at(3), pelvis = at(0);
  const shoulder = at(16 + side), elbow = at(18 + side), wrist = at(20 + side);
  const hip = at(1 + side), knee = at(4 + side), ankle = at(7 + side), toe = at(10 + side);
  const upper = shaft(shoulder, elbow), lower = shaft(elbow, wrist);
  const thigh = shaft(hip, knee), calf = shaft(knee, ankle);
  const a = (t,w) => point(upper(t,w)), b = (t,w) => point(lower(t,w));
  const c = (t,w) => point(thigh(t,w)), d = (t,w) => point(calf(t,w));
  const forearm = Math.hypot(wrist[0]-elbow[0], wrist[1]-elbow[1]) || 1;
  const p = (x,y) => b(1 + x/forearm, y);
  return `M ${point(neck,-1,-9)} L ${point(neck,6.3,-9)}
    C ${point(neck,6.1,-4)} ${point(neck,6.6,-3)} ${point(neck,10,-2)}
    C ${point(neck,15,0)} ${point(shoulder,-9,-9)} ${point(shoulder,-3,-9)}
    C ${point(shoulder,3,-9)} ${a(.13,8.5)} ${a(.28,7.3)}
    C ${a(.49,7.6)} ${a(.76,5.7)} ${a(.94,5.2)}
    C ${b(.12,5.3)} ${b(.16,6.6)} ${b(.31,6.2)}
    C ${b(.59,5.6)} ${b(.78,3.7)} ${b(.97,3.6)}
    Q ${p(1,3.5)} ${p(3,4.8)}
    L ${p(8,7.8)} Q ${p(11,8.8)} ${p(10.2,6.9)}
    L ${p(7.9,4.4)} Q ${p(7,3.4)} ${p(9,3.8)}
    L ${p(18,4.6)} Q ${p(21,4.4)} ${p(19,2.8)}
    L ${p(11,1.6)} ${p(22,1.8)} Q ${p(24,1)} ${p(22,.1)}
    L ${p(12,-.6)} ${p(20,-1.2)} Q ${p(22,-2.2)} ${p(19.7,-3)}
    L ${p(10.8,-2.9)} ${p(16,-4.1)} Q ${p(17.8,-5.3)} ${p(15,-5.6)}
    L ${p(7,-5.2)} C ${p(4,-5)} ${p(2,-3.2)} ${p(-1,-3.3)}
    C ${b(.75,-3.9)} ${b(.46,-7)} ${b(.22,-6.6)}
    Q ${b(.12,-6.4)} ${a(1,-5.1)}
    C ${a(.85,-4.8)} ${a(.58,-8.9)} ${a(.25,-7.9)}
    C ${a(.12,-7.3)} ${point(chest,25,-9)} ${point(chest,24,-3)}
    C ${point(chest,23,8)} ${point(waist,17.3,-7)} ${point(waist,18.4,1)}
    C ${point(waist,19,10)} ${point(hip,12,-12)} ${c(.05,12)}
    C ${c(.28,14.6)} ${c(.55,10.5)} ${c(.82,7.6)}
    C ${c(.95,7.2)} ${d(.01,7.5)} ${d(.1,6.9)}
    C ${d(.23,7.5)} ${d(.27,8.5)} ${d(.46,7.1)}
    C ${d(.64,5.6)} ${d(.83,4.1)} ${d(.95,4.3)}
    Q ${point(ankle,4.7,3)} ${point(toe,1,-4)}
    Q ${point(toe,9,0)} ${point(toe,4.5,4)}
    Q ${point(toe,0,5)} ${point(ankle,-1,16)}
    Q ${point(ankle,-5,16)} ${point(ankle,-4.6,10)}
    L ${point(ankle,-4.2,1)}
    C ${d(.77,-3.9)} ${d(.7,-6.1)} ${d(.46,-8)}
    C ${d(.22,-9.6)} ${d(.24,-6.5)} ${d(.07,-6.7)}
    C ${c(.85,-6.8)} ${c(.9,-8)} ${c(.76,-8.5)}
    C ${c(.6,-9.7)} ${c(.44,-12.2)} ${c(.21,-11.1)}
    Q ${c(.21,-11.8)} ${point(pelvis,-.4,25.5)} Z`;
}

export function drawFigure(svg, layout) {
  for (const side of [0,1]) silhouette(svg, outline(layout, side));
  const [,x,y] = layout.get(15);
  silhouette(svg, `M0 -16 C8 -16 11 -11 10.6 -4 Q10.5 -2 10 -1
    Q13 -2 11.3 2.4 Q10.5 5 9.1 5 Q8.3 8 5 11 Q0 15 -5 11
    Q-8.3 8 -9.1 5 Q-10.5 5 -11.3 2.4 Q-13 -2 -10 -1
    Q-10.5 -2 -10.6 -4 C-11 -11 -8 -16 0 -16Z`, `translate(${x} ${y})`);
}

export function drawHand(svg, mirror) {
  silhouette(svg, `M56 254 C57 242 57 228 53 220
    C47 207 36 196 29 181 Q24 168 14 151 L0 132
    Q-8 123 -4 118 C0 113 8 117 14 124 L24 136
    C28 141 33 147 40 150 Q47 152 46 140
    L40 109 Q37 99 36 88 L30 56
    C28 44 30 38 36 37 C43 35 47 41 49 50
    L56 83 Q59 92 60 102 L65 116 Q69 122 69 111
    L68 83 Q67 77 68 72 L67 37
    C67 23 69 14 77 14 C85 14 87 24 87 34
    L89 69 Q90 76 89 82 L91 110 Q93 119 96 109
    L100 81 Q100 76 102 71 L106 43
    C108 32 111 26 117 27 C124 28 126 35 124 46
    L121 76 Q121 84 119 89 L116 119 Q117 130 122 122
    L133 98 L144 77 C148 70 154 67 159 70
    C164 74 162 81 160 86 L151 109 Q148 118 144 125
    Q139 139 138 151 C137 181 129 205 119 219
    Q113 227 114 254 Q85 257 56 254 Z`, mirror ? "translate(180 0) scale(-1 1)" : null);
}
