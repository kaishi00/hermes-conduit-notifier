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
