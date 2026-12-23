// cards/runtime.js, the card runtime the iPhone app and Conduit for desktop
// run in a Web Worker per card. Run by tests/test_card_runtime.py with
// `node --test`, so the plugin suite covers it wherever Node is installed.
import { test } from "node:test";
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import vm from "node:vm";

const source = readFileSync(new URL("../../cards/runtime.js", import.meta.url), "utf8");

function runtime() {
  const sandbox = {};
  vm.createContext(sandbox);
  vm.runInContext(source, sandbox);
  // Answers cross from the runtime's context as plain JSON, as they cross
  // from the worker to the host.
  const plain = (value) => JSON.parse(JSON.stringify(value));
  return {
    createCard(card, saved) {
      const made = sandbox.ConduitCardRuntime.createCard(plain(card), saved && plain(saved));
      return { render: () => plain(made.render()), dispatch: (event) => plain(made.dispatch(plain(event))) };
    },
  };
}

const bagels = {
  type: "composed",
  title: "Bagels",
  state: [{ name: "servings", number: 4 }, { name: "metric", on: true }],
  code: `
function derive(s) {
  const flour = 125 * s.servings;
  return { flour: s.metric ? flour + " g" : Math.round(flour / 28.35) + " oz", big: s.servings > 8 };
}
function reset(s) { return { servings: 4 }; }
function double(s, value) { return { servings: s.servings * 2 }; }
`,
  sections: [
    {
      items: [
        { kind: "field", id: "servings", input: "slider", value: "4", min: 1, max: 24,
          bind: [{ to: "value", expr: "servings" }, { to: "label", expr: "`Servings: ${servings}`" }] },
        { kind: "metric", label: "Flour", value: "500 g", bind: [{ to: "value", expr: "flour" }, { to: "tone", expr: "big ? 'warning' : 'neutral'" }] },
        { kind: "progress", progress: 0.2, bind: [{ to: "progress", expr: "servings / 24" }] },
        { kind: "button", label: "Reset", action: "run", on: "reset" },
      ],
    },
  ],
  actions: [{ label: "Send", action: "send", target: "Scale to 4", bind: [{ to: "target", expr: "`Scale to ${servings}`" }] }],
};

test("renders the binds at the starting state and keeps the rest as it came", () => {
  const card = runtime().createCard(bagels);
  const out = card.render();
  const items = out.card.sections[0].items;
  assert.equal(items[0].value, "4");
  assert.equal(items[0].label, "Servings: 4");
  assert.equal(items[1].value, "500 g");
  assert.equal(items[1].tone, "neutral");
  assert.equal(items[2].progress, 4 / 24);
  assert.equal(out.card.actions[0].target, "Scale to 4");
  // Code, state, binds and ons stay, so the host's check keeps the run
  // button and every path names the same element.
  assert.equal(out.card.code, bagels.code);
  assert.deepEqual(out.card.state, bagels.state);
  assert.equal(items[3].on, "reset");
  assert.equal(items.length, 4);
  assert.deepEqual(out.state, { servings: 4, metric: true });
  assert.deepEqual(out.errors, []);
});

test("a field writes its state value and the card follows", () => {
  const card = runtime().createCard(bagels);
  const out = card.dispatch({ path: "sections.0.items.0", value: "10" });
  assert.equal(out.state.servings, 10);
  assert.equal(out.card.sections[0].items[1].value, "1250 g");
  assert.equal(out.card.sections[0].items[1].tone, "warning");
  assert.equal(out.card.actions[0].target, "Scale to 10");
});

test("a run button calls its function", () => {
  const card = runtime().createCard(bagels, { servings: 12 });
  assert.equal(card.render().state.servings, 12);
  const out = card.dispatch({ path: "sections.0.items.3" });
  assert.equal(out.state.servings, 4);
});

test("saved state of the wrong type or an unknown name is ignored", () => {
  const card = runtime().createCard(bagels, { servings: "lots", metric: false, other: 3 });
  assert.deepEqual(card.render().state, { servings: 4, metric: false });
});

test("a handler can only set the card's own state, each of its type", () => {
  const card = runtime().createCard({
    ...bagels,
    code: "function bad(s) { return { servings: 'x', ghost: 1 }; }",
    sections: [{ items: [{ kind: "button", label: "Bad", action: "run", on: "bad" }] }],
    actions: undefined,
  });
  const out = card.dispatch({ path: "sections.0.items.0" });
  assert.equal(out.state.servings, 4);
  assert.equal(out.errors.length, 2);
});

test("a bind that throws keeps its starting value and says why", () => {
  const card = runtime().createCard({
    type: "composed",
    state: [{ name: "n", number: 1 }],
    sections: [{ items: [{ kind: "text", text: "start", bind: [{ to: "text", expr: "missing.thing" }] }] }],
  });
  const out = card.render();
  assert.equal(out.card.sections[0].items[0].text, "start");
  assert.equal(out.errors.length, 1);
  assert.match(out.errors[0], /sections\.0\.items\.0\.bind\.0/);
});

test("code that doesn't compile leaves the card at its starting values", () => {
  const card = runtime().createCard({ ...bagels, code: "function derive( {" });
  const out = card.render();
  assert.equal(out.card.sections[0].items[1].value, "500 g");
  assert.ok(out.errors.some((error) => error.startsWith("code:")));
});

test("values are cut to their limits and tones and progress checked", () => {
  const card = runtime().createCard({
    type: "composed",
    state: [{ name: "n", number: 5 }],
    sections: [{ items: [
      { kind: "text", text: "a", bind: [{ to: "text", expr: "'x'.repeat(900)" }, { to: "tone", expr: "'red'" }] },
      { kind: "progress", progress: 0.5, bind: [{ to: "progress", expr: "n" }] },
    ] }],
  });
  const out = card.render();
  assert.equal(out.card.sections[0].items[0].text.length, 500);
  assert.equal(out.card.sections[0].items[0].tone, undefined);
  assert.equal(out.card.sections[0].items[1].progress, 1);
});

test("handlers get a copy of the state, so mutating it changes nothing", () => {
  const card = runtime().createCard({
    type: "composed",
    state: [{ name: "list", numbers: [1, 2] }],
    code: "function push(s) { s.list.push(3); return {}; }",
    sections: [{ items: [{ kind: "button", label: "Push", action: "run", on: "push" }] }],
  });
  assert.deepEqual(card.dispatch({ path: "sections.0.items.0" }).state.list, [1, 2]);
});

test("derived names never shadow state", () => {
  const card = runtime().createCard({
    type: "composed",
    state: [{ name: "n", number: 2 }],
    code: "function derive(s) { return { n: 99, twice: s.n * 2 }; }",
    sections: [{ items: [{ kind: "text", text: "-", bind: [{ to: "text", expr: "`${n} ${twice}`" }] }] }],
  });
  assert.equal(card.render().card.sections[0].items[0].text, "2 4");
});

test("a field no state value holds keeps what the user put in", () => {
  const card = runtime().createCard({
    type: "composed",
    state: [{ name: "last", text: "" }],
    code: "function typed(s, value) { return { last: value }; }",
    sections: [{ items: [
      { kind: "field", id: "note", value: "start", on: "typed" },
      { kind: "text", text: "-", bind: [{ to: "text", expr: "last" }] },
    ] }],
  });
  const out = card.dispatch({ path: "sections.0.items.0", value: "milk" });
  assert.equal(out.card.sections[0].items[0].value, "milk");
  assert.equal(out.card.sections[0].items[1].text, "milk");
  assert.equal(card.render().card.sections[0].items[0].value, "milk");
});

test("a derived name JavaScript reserves is left out, and the other binds still work", () => {
  const card = runtime().createCard({
    type: "composed",
    state: [{ name: "n", number: 3 }],
    code: "function derive(s) { return { default: 1, twice: s.n * 2 }; }",
    sections: [{ items: [{ kind: "text", text: "-", bind: [{ to: "text", expr: "`${n} ${twice}`" }] }] }],
  });
  const out = card.render();
  assert.equal(out.card.sections[0].items[0].text, "3 6");
  assert.deepEqual(out.errors, []);
});

test("a state value named __proto__ is ignored and can't be set", () => {
  const card = runtime().createCard({
    type: "composed",
    state: [{ name: "__proto__", number: 1 }, { name: "n", number: 2 }],
    code: "function go(s) { return JSON.parse('{\"__proto__\": {\"polluted\": 1}, \"n\": 5}'); }",
    sections: [{ items: [{ kind: "button", label: "Go", action: "run", on: "go" }] }],
  });
  const out = card.dispatch({ path: "sections.0.items.0" });
  assert.deepEqual(out.state, { n: 5 });
  assert.equal(({}).polluted, undefined);
});

test("a send button's bound message that isn't plain keeps its starting value", () => {
  const card = runtime().createCard({
    type: "composed",
    state: [{ name: "who", text: "@mom hi" }],
    sections: [{ items: [{ kind: "text", text: "x" }] }],
    actions: [
      { label: "Send", action: "send", target: "Say hi", bind: [{ to: "target", expr: "who" }] },
      { label: "Copy", action: "copy", target: "start", bind: [{ to: "target", expr: "who" }] },
    ],
  });
  const out = card.render();
  assert.equal(out.card.actions[0].target, "Say hi");
  assert.equal(out.card.actions[1].target, "@mom hi", "a copy isn't a message");
  assert.equal(out.errors.length, 1);
});

test("code that returns before its functions are read runs nothing and the card still draws", () => {
  const card = runtime().createCard({ ...bagels, code: "return 1;" });
  const out = card.dispatch({ path: "sections.0.items.3" });
  assert.equal(out.card.sections[0].items[1].value, "500 g");
  assert.ok(out.errors.some((error) => error.startsWith("code:")));
});

test("a bound message is checked as the host reads it, trimmed and never empty", () => {
  const card = runtime().createCard({
    type: "composed",
    state: [{ name: "a", text: " /new" }, { name: "b", text: "   " }],
    sections: [{ items: [{ kind: "text", text: "x" }] }],
    actions: [
      { label: "One", action: "send", target: "Hi", bind: [{ to: "target", expr: "a" }] },
      { label: "Two", action: "send", target: "Hey", bind: [{ to: "target", expr: "b" }] },
    ],
  });
  const out = card.render();
  assert.deepEqual(out.card.actions.map((action) => action.target), ["Hi", "Hey"]);
  assert.equal(out.errors.length, 2);
});

test("a bound value is cleaned as the host cleans it, and an empty one keeps its start", () => {
  const card = runtime().createCard({
    type: "composed",
    state: [{ name: "a", text: "\u200b/new" }, { name: "b", text: "" }, { name: "c", text: "two\nlines" }],
    sections: [{ items: [{ kind: "text", text: "start", bind: [{ to: "text", expr: "c" }] }] }],
    actions: [
      { label: "One", action: "send", target: "Hi", bind: [{ to: "target", expr: "a" }] },
      { label: "Copy", action: "copy", target: "Kept", bind: [{ to: "target", expr: "b" }] },
    ],
  });
  const out = card.render();
  assert.equal(out.card.sections[0].items[0].text, "two lines");
  assert.deepEqual(out.card.actions.map((action) => action.target), ["Hi", "Kept"]);
  assert.equal(out.errors.length, 2);
});

test("a text field keeps the spaces and line breaks its user types", () => {
  const field = (id, more) => ({ kind: "field", id, input: "text", label: id, ...more });
  const card = runtime().createCard({
    type: "composed",
    state: [{ name: "note", text: "" }],
    code: "",
    sections: [{ items: [field("bound", { bind: [{ to: "value", expr: "note" }] }), field("own"),
      { kind: "text", text: "x", bind: [{ to: "text", expr: "note" }] }] }],
  });
  const typed = "Buy milk \r\n\u200b and ";
  card.dispatch({ path: "sections.0.items.1", value: "Two " });
  const out = card.dispatch({ path: "sections.0.items.0", value: typed });
  const [bound, own, words] = out.card.sections[0].items;
  assert.equal(bound.value, "Buy milk \n and ");
  assert.equal(own.value, "Two ");
  // Everything else stays one trimmed line, as the host reads it.
  assert.equal(words.text, "Buy milk    and");
  assert.equal(card.dispatch({ path: "sections.0.items.0", value: "  " }).card.sections[0].items[0].value, "  ");
});

test("a text field its user clears draws empty, not back at its start", () => {
  const card = runtime().createCard({
    type: "composed",
    state: [{ name: "name", text: "Ada" }],
    sections: [{ items: [{ kind: "field", id: "f", input: "text", label: "Name", value: "Ada", bind: [{ to: "value", expr: "name" }] }] }],
  });
  assert.equal(card.render().card.sections[0].items[0].value, "Ada");
  const out = card.dispatch({ path: "sections.0.items.0", value: "" });
  assert.equal(out.state.name, "");
  assert.equal(out.card.sections[0].items[0].value, "");
  assert.deepEqual(out.errors, []);

  // One whose state starts empty draws empty from the first answer.
  const empty = runtime().createCard({
    type: "composed",
    state: [{ name: "name", text: "" }],
    sections: [{ items: [{ kind: "field", id: "f", input: "text", label: "Name", value: "Ada", bind: [{ to: "value", expr: "name" }] }] }],
  }).render();
  assert.equal(empty.card.sections[0].items[0].value, "");
  assert.deepEqual(empty.errors, []);
});

test("a tap's bound label is a message too, so one that isn't plain keeps its start", () => {
  const card = runtime().createCard({
    type: "composed",
    state: [{ name: "a", text: "/new" }],
    sections: [{ items: [{ kind: "button", label: "Book it", action: "tap", id: "book", bind: [{ to: "label", expr: "a" }] }] }],
  });
  const out = card.render();
  assert.equal(out.card.sections[0].items[0].label, "Book it");
  assert.equal(out.errors.length, 1);

  const plain = runtime().createCard({
    type: "composed",
    state: [{ name: "a", text: "Book 2 seats" }],
    sections: [{ items: [{ kind: "button", label: "Book it", action: "tap", id: "book", bind: [{ to: "label", expr: "a" }] }] }],
  }).render();
  assert.equal(plain.card.sections[0].items[0].label, "Book 2 seats");
  assert.deepEqual(plain.errors, []);
});

test("a card's own error is cut before it leaves the worker, however it was thrown", () => {
  const throwing = (code) => runtime().createCard({
    type: "composed",
    state: [{ name: "n", number: 1 }],
    code,
    sections: [{ items: [{ kind: "button", label: "Go", action: "run", on: "go" }, { kind: "text", text: "Kept" }] }],
  }).dispatch({ path: "sections.0.items.0" });
  for (const thrown of ["new Error('x'.repeat(3e6))", "'x'.repeat(3e6)", "{ message: ['x'.repeat(3e6)] }"]) {
    const out = throwing(`function go() { throw ${thrown}; }`);
    assert.equal(out.errors.length, 1);
    assert.equal(out.errors[0].length, 500);
    assert.ok(out.errors[0].startsWith("sections.0.items.0: x") && out.errors[0].endsWith("\u2026"));
    assert.equal(out.card.sections[0].items[1].text, "Kept");
  }
  // One that can't be read as text is said, not thrown again.
  const unreadable = throwing("function go() { throw { toString() { throw 1; } }; }");
  assert.deepEqual(unreadable.errors, ["sections.0.items.0: an error that can't be read"]);
  // The name a handler gives is the card's own text too.
  const named = throwing("function go() { return { ['y'.repeat(3e6)]: 1 }; }");
  assert.equal(named.errors[0].length, 500);
});

test("a worker's answer stays small when a card's errors are huge, on load too", () => {
  const posted = [];
  class WorkerGlobalScope {}
  const scope = Object.assign(new WorkerGlobalScope(), { WorkerGlobalScope, postMessage: (answer) => posted.push(answer) });
  new Function("globalThis", source)(scope);
  const huge = "x".repeat(1e6);
  const items = Array.from({ length: 30 }, () => ({ kind: "text", text: "Kept", bind: [{ to: "text", expr: "bad()" }] }));
  scope.onmessage({ data: { op: "load", id: 1, card: {
    type: "composed", state: [], code: `function derive() { return { bad() { throw new Error("${huge}"); } }; }`,
    sections: [{ items }],
  } } });
  // A failure outside the card's own parts takes the other way out.
  const broken = {};
  Object.defineProperty(broken, "state", { get() { throw new Error(huge); } });
  scope.onmessage({ data: { op: "load", id: 2, card: broken } });
  assert.deepEqual(posted.map((answer) => answer.id), [1, 2]);
  assert.equal(posted[0].errors.length, 20);
  assert.equal(posted[1].errors[0].length, 500);
  assert.ok(JSON.stringify(posted[0].errors).length < 20 * 510);
});
