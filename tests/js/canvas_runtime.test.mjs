import test from "node:test";
import assert from "node:assert/strict";
import { createRequire } from "node:module";

const require = createRequire(import.meta.url);
const runtime = require("../../canvas/runtime.js");

const SAMPLE_DOC = {
  id: "farm-net",
  rev: 4,
  layout: "LR",
  theme: "technical",
  groups: [
    { id: "r720", label: "Proxmox R720 Cluster", tone: "accent" }
  ],
  nodes: [
    { id: "zumab0", label: "zumab0", shape: "diamond", tone: "amber" },
    {
      id: "hermes-edge",
      label: "hermes-edge",
      group: "r720",
      shape: "card",
      tone: "purple",
      info: {
        badges: [{ text: "PQ-mTLS", tone: "purple" }],
        kv: [{ k: "LB", v: "10.15.0.46:8443", tone: "good" }]
      }
    },
    { id: "aibeast", label: "lab-aibeast", shape: "card", tone: "emerald", pin: { x: 740, y: 120 } }
  ],
  edges: [
    { id: "e1", from: "zumab0", to: "hermes-edge", label: "BGP :8443", edgeStyle: "animated", tone: "purple" },
    { id: "e2", from: "hermes-edge", to: "aibeast", label: "farm-primary" }
  ],
  recent_actors: { "hermes-edge": "hermes", "zumab0": "live" }
};

test("toElkGraph produces valid compound ELK structure", () => {
  const elk = runtime.toElkGraph(SAMPLE_DOC);
  assert.equal(elk.id, "farm-net");
  assert.equal(elk.layoutOptions["elk.algorithm"], "layered");
  assert.equal(elk.layoutOptions["elk.direction"], "RIGHT");
  const grp = elk.children.find((c) => c.id === "r720");
  assert.ok(grp);
  assert.equal(grp.children.length, 1);
  assert.equal(grp.children[0].id, "hermes-edge");
  assert.equal(elk.edges.length, 2);
});

test("computeLayout respects pinned coordinates and computes group bounds", () => {
  const laid = runtime.computeLayout(SAMPLE_DOC);
  assert.equal(laid.nodes["aibeast"].x, 740);
  assert.equal(laid.nodes["aibeast"].y, 120);
  assert.ok(laid.nodes["hermes-edge"].x > laid.nodes["zumab0"].x);
  const gb = laid.groups["r720"];
  assert.ok(gb.x < laid.nodes["hermes-edge"].x);
  assert.ok(gb.w > laid.nodes["hermes-edge"].w);
});

test("renderSvg emits crisp vector SVG with info rows, animated edge, and actor halos", () => {
  const svg = runtime.renderSvg(SAMPLE_DOC);
  assert.ok(svg.startsWith("<svg "));
  assert.ok(svg.includes("10.15.0.46:8443"));
  assert.ok(svg.includes("PQ-mTLS"));
  assert.ok(svg.includes("cc-anim"));
  assert.ok(svg.includes("#06B6D4")); // live cyan halo
  assert.ok(svg.includes("#F59E0B")); // hermes gold halo
  assert.ok(svg.endsWith("</svg>"));
});

test("radial mindmap layout positions nodes cleanly without NaN", () => {
  const laid = runtime.computeLayout({ ...SAMPLE_DOC, layout: "MINDMAP" });
  for (const box of Object.values(laid.nodes)) {
    assert.ok(Number.isFinite(box.x) && Number.isFinite(box.y));
  }
});

test("protocol labels fit between nodes in both horizontal directions", () => {
  for (const layout of ["LR", "RL"]) {
    const doc = {
      layout,
      nodes: [{ id: "api", label: "API" }, { id: "db", label: "Database" }],
      edges: [{ from: "api", to: "db", label: "MySQL wire protocol · TCP 3306" }]
    };
    const boxes = Object.values(runtime.computeLayout(doc).nodes).sort((a,b) => a.x - b.x);
    const svg = runtime.renderSvg(doc);
    const caption = svg.match(/class="cc-edge"[^]*?<rect x="([^"]+)" y="[^"]+" width="([^"]+)"/);
    assert.ok(caption);
    assert.ok(Number(caption[1]) > boxes[0].x + boxes[0].w);
    assert.ok(Number(caption[1]) + Number(caption[2]) < boxes[1].x);
    assert.ok(svg.includes("MySQL wire protocol") && svg.includes("TCP 3306"));
  }
});

test("native icon leads the request path; assets and primitives render without external URLs", () => {
  const schema = require("../../canvas/canvas-schema.json");
  const doc = {
    layout: "LR", nodes: [
      {id: "web", label: "Browser"}, {id: "actor", shape: "icon", icon: "user", label: "User"},
      {id: "pic", shape: "image", image_id: "pic"}, {id: "ring", shape: "circle", width: 92},
      {id: "label", shape: "text", label: "A < B"}, {id: "line", shape: "line", points: [[0,0],[8,8]]},
      {id: "tag", shape: "annotation", label: "Look"}, {id: "poly", shape: "polygon", points: [[0,0],[0,20],[5,8]]}
    ], edges: [{from: "actor", to: "web"}], _assets: {pic:"data:image/png;base64,AAAA"}
  };
  const layout = runtime.computeLayout(doc);
  assert.ok(layout.nodes.actor.x + layout.nodes.actor.w < layout.nodes.web.x);
  assert.equal(layout.nodes.ring.h, 92);
  const svg = runtime.renderSvg(doc);
  for (const part of ["<circle ", "<image href=", "A &lt; B", "<polyline ", "<polygon ", "Look", schema.iconPaths.user]) {
    assert.ok(svg.includes(part), part);
  }
  for (const [icon, path] of Object.entries(schema.iconPaths)) {
    assert.ok(runtime.renderSvg({nodes: [{id: "n", shape: "icon", icon}]}).includes(path));
  }
  doc._assets.pic = "https://example.org";
  assert.ok(!runtime.renderSvg(doc).includes("example.org"));
});

test("pinned ink and replacements leave automatic layout in place", () => {
  for (const layout of ["LR","TB","FREE","RADIAL"]) {
    const doc = {layout, nodes: [{id:"a"}, {id:"b"}], edges:[{from:"a",to:"b"}]};
    const before = runtime.computeLayout(doc);
    doc.nodes.push({id:"ink", shape:"path", pin:{x:-63, y:-100}, points:[[0,0],[104,32]]});
    const after = runtime.computeLayout(doc);
    assert.deepEqual(after.nodes.a, before.nodes.a);
    assert.deepEqual(after.nodes.b, before.nodes.b);
    assert.equal(after.nodes.ink.x, -63);
  }
});

test("custom fill keeps labels legible and paints an explicit border", () => {
  const node = { id:"n", label:"Read me", style: { fill:"#f8fafc", stroke:"#225599" } };
  const svg = runtime.renderSvg({ nodes:[node] });
  assert.match(svg, /fill="#f8fafc"/);
  assert.match(svg, /stroke="#225599"/);
  assert.notEqual(runtime.nodeColors(node).text, runtime.nodeColors({ style:{fill:"#101012"} }).text);
});

test("new actors follow authored order instead of random generated IDs", () => {
  const nodes = ["user", "shape-z", "shape-a", "web"].map(id => ({ id, label:id }));
  const edges = nodes.slice(0, 3).map(n => ({ from:n.id, to:"web" }));
  const boxes = runtime.computeLayout({ nodes, edges, layout:"LR" }).nodes;
  assert.ok(boxes.user.y < boxes["shape-z"].y && boxes["shape-z"].y < boxes["shape-a"].y);
});

test("an enriched API note wraps inside the node and leaves the connector free", () => {
  const note = "Node.js backend API: accepts HTTPS (TLS) on TCP 443 from Browser (Chrome) and queries MySQL (Database) over TCP 3306.";
  const n = { id:"api", label:"API", shape:"rect", info:{ note } };
  const svg = runtime.renderSvg({ nodes:[n] });
  const lines = Array.from(svg.matchAll(/font-size="10.5">([^<]+)</g), match => match[1]);
  assert.ok(lines.length > 1);
  assert.equal(lines.join(" "), note);
  assert.ok(runtime.measureNode(n).h >= 40 + lines.length * 15);
});

test("an enriched compact box can grow without overwriting stored dimensions", () => {
  const note = "Redis cache reached from API (Node.js) over the Redis protocol on TCP 6379.";
  const node = { id: "redis", shape: "rect", label: "Redis Cache", width: 120, height: 60 };
  assert.equal(runtime.measureNode(node).w, 120);
  node.info = { note };
  const svg = runtime.renderSvg({ nodes: [node] });
  assert.equal(Array.from(svg.matchAll(/font-size="10.5">([^<]+)</g), m => m[1]).join(" "), note);
  assert.ok(runtime.measureNode(node).h > 60);
  assert.equal(node.width, 120);
  assert.equal(node.height, 60);
});

test("family portraits, dates and role badges coexist, with parents grouped by child", () => {
  const ids = ["p-a","p-b","p-c","p-d","p-e","p-f"];
  const doc = {layout:"TB",nodes:ids.map(id => ({id,label:id,shape:"card"})),
    edges:[["p-a","p-b","co-parent"],["p-c","p-a"],["p-d","p-a"],["p-e","p-b"],["p-f","p-b"]]
      .map(([from,to,label="parent"]) => ({from,to,label}))};
  Object.assign(doc.nodes[0], {shape:"image",image_id:"pic",info:{badges:[{text:"Mayor"}],note:"12 Jan 1942"}});
  doc._assets = {pic:"data:image/png;base64,AAAA"};
  const layout = runtime.computeLayout(doc);
  assert.ok(layout.family);
  assert.ok(layout.nodes["p-f"].x < layout.nodes["p-c"].x);
  const svg = runtime.renderSvg(doc);
  for (const word of ["clip-path","Mayor","12 Jan 1942","data:image/png;base64,AAAA"]) assert.ok(svg.includes(word));
  doc._assets.pic = "https://example.org";
  assert.ok(!runtime.renderSvg(doc).includes("example.org"));
});

test("translucent fills use contrast against the active background", () => {
  for (const fill of ["#fff1", "#ffffff22", "rgba(255,255,255,.15)"]) {
    assert.equal(runtime.nodeColors({style:{fill}}, false).text, "#FFFFFF");
  }
  for (const fill of ["#0001", "#00000022", "rgba(0,0,0,0.15)"]) {
    assert.equal(runtime.nodeColors({style:{fill}}, true).text, "#000000");
  }
});

test("pinning portraits preserves the full family row dimensions", () => {
  for (const single of [true, false]) {
    const person = {id:"p-a", shape:"image", label:"A"};
    const doc = {layout:"TB", nodes:[person], edges:[]};
    if (!single) {
      doc.nodes.push({id:"p-b", shape:"card", label:"B", info:{note:"A longer date and role note that wraps."}});
      doc.edges.push({from:"p-a", to:"p-b", label:"partner"});
    }
    const before = runtime.computeLayout(doc).nodes[person.id];
    person.pin = {x:67, y:-125};
    assert.deepEqual(runtime.computeLayout(doc).nodes[person.id], {...before, ...person.pin});
  }
});

test("icon and circle widths are finite numbers within the editor range", () => {
  for (const shape of ["icon", "circle"]) {
    for (const [strokeWidth, expected] of [[NaN,1.7], [Infinity,1.7], ["wide",1.7], [99,8], [-1,0.5]]) {
      const svg = runtime.renderSvg({nodes:[{id:"n", shape, icon:"user", style:{strokeWidth}}]});
      assert.ok(svg.includes('stroke-width="' + expected + '"'));
    }
  }
});

test("keyboard nudges use the current revision and respect the active gesture and tool", (t) => {
  // Exercise the mounted handlers without a browser or an SVG parser.
  const node = { getAttribute: () => "zumab0", setAttribute() {}, querySelector() {}, appendChild() {} };
  const element = () => Object.assign(new EventTarget(), {
    style: {}, firstChild: { style: {} }, clientWidth: 800, clientHeight: 500,
    hasAttribute: () => false, setAttribute() {}, focus() {}, appendChild() {}, remove() {},
    closest: selector => selector === ".cc-node" ? node : null,
    querySelectorAll: selector => selector === ".cc-node" ? [node] : []
  });
  globalThis.document = { createElement: element, createElementNS: element };
  globalThis.window = new EventTarget();
  let controller;
  t.after(() => {
    controller?.destroy();
    delete globalThis.window;
    delete globalThis.document;
  });
  const host = element();
  const pins = [], targets = [], selections = [];
  controller = runtime.mount(host, {
    onPin: (...args) => pins.push(args), onLaser: target => targets.push(target),
    onSelect: id => selections.push(id)
  });
  const key = (key, extra = {}) => host.dispatchEvent(Object.assign(new Event("keydown"), { key, ...extra }));
  const nudge = (repeat = false) => key("ArrowRight", { shiftKey: true, repeat });
  const down = pointerId => host.dispatchEvent(Object.assign(new Event("pointerdown"),
    { button: 0, pointerId, clientX: pointerId * 20, clientY: 10 }));
  const up = pointerId => window.dispatchEvent(Object.assign(new Event("pointerup"), { pointerId }));

  controller.update(SAMPLE_DOC);
  key("]");
  controller.update({ ...SAMPLE_DOC, rev: 5 });
  nudge();
  nudge(true);
  const box = runtime.computeLayout(SAMPLE_DOC).nodes.zumab0;
  assert.deepEqual(pins, [["zumab0", Math.round(box.x + 10), Math.round(box.y), 5]]);
  down(1);
  nudge(); // drag
  down(2);
  nudge(); // pinch
  up(1);
  up(2);
  controller.setMultiple(true);
  host.closest = () => ({ getAttribute: () => "hermes-edge" });
  down(3);
  up(3);
  assert.equal(selections.at(-1), "hermes-edge");
  nudge(); // multiple nodes
  controller.clearTarget();
  key("[");
  assert.equal(selections.at(-1), "e2");
  nudge(); // edge
  controller.setTool("laser");
  key("]");
  key("[");
  nudge();
  assert.deepEqual(targets, [{ kind: "node", id: "zumab0" }, { kind: "edge", id: "e2" }]);
  assert.equal(selections.at(-1), null);
  assert.equal(pins.length, 1);
});
