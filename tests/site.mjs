import worker from "../site/worker/index.js";
import { DatabaseSync } from "node:sqlite";
import { readFileSync } from "node:fs";
import { createHash, createHmac, randomBytes } from "node:crypto";
import assert from "node:assert/strict";
const db = new DatabaseSync(":memory:");
db.exec(readFileSync("site/drizzle/0000_probe.sql", "utf8"));
db.exec(readFileSync("site/drizzle/0001_event_checks.sql", "utf8"));
db.exec(readFileSync("site/drizzle/0002_window.sql", "utf8"));
db.exec(readFileSync("site/drizzle/0003_owner.sql", "utf8"));
const env = {
  DB: {
    prepare(sql) {
      return {
        bind(...a) {
          const s = db.prepare(sql);
          return {
            first: () => s.get(...a),
            run: () => ({ meta: s.run(...a) }),
          };
        },
      };
    },
  },
};
const tasks = [];
async function call(method, params = {}, user = "test") {
  const r = await worker.fetch(
    new Request("https://fixture.invalid/mcp", {
      method: "POST",
      headers: { "oai-authenticated-user-id": user },
      body: JSON.stringify({ id: 1, method, params }),
    }),
    env,
    { waitUntil: (p) => tasks.push(p) },
  );
  return r.json();
}
const raw = randomBytes(32);
const p = {
  name: "bridge.test.ready",
  arguments: {},
  delivery: {
    mode: "webhook",
    url: "https://events.chatgpt.com/fixture",
    secret: "whsec_" + raw.toString("base64"),
  },
};
const phase = async (u) =>
  JSON.parse(
    (await call("tools/call", { name: "event_status", arguments: {} }, u))
      .result.content[0].text,
  ).phase;
let count = 0;
global.fetch = async (url, { headers: h, body }) => {
  assert.equal(url, p.delivery.url);
  assert.equal(
    h["webhook-signature"],
    "v1," +
      createHmac("sha256", raw)
        .update(h["webhook-id"] + "." + h["webhook-timestamp"] + "." + body)
        .digest("base64"),
  );
  const msg = JSON.parse(body);
  if (msg.challenge) return Response.json({ challenge: msg.challenge });
  assert.deepEqual(Object.keys(msg.data), ["ref"]);
  count++;
  return new Response(null, { status: 204 });
};
assert.ok((await call("server/discover")).result.capabilities.events);
assert.equal((await call("events/list")).result.events[0].name, p.name);
assert.equal(
  (
    await call("events/subscribe", {
      ...p,
      delivery: { ...p.delivery, url: "https://example.org/c" },
    })
  ).error.code,
  -32015,
);
assert.equal(await phase(), "destination_unconfirmed");
for (const url of [
  "https://badchatgpt.com/x",
  "https://chatgpt.com.example.org/x",
  "http://events.chatgpt.com/x",
  "https://x.openai.com:8443/x",
  "https://a@events.chatgpt.com/x",
  "https://127.0.0.1/x",
]) {
  assert.equal(
    (await call("events/subscribe", { ...p, delivery: { ...p.delivery, url } }))
      .error.code,
    -32015,
  );
  assert.equal(await phase(), "destination_unconfirmed");
}
const id = (await call("events/subscribe", p)).result.id;
assert.equal((await call("events/subscribe", p)).result.id, id);
assert.equal(await phase("another"), "no_subscription");
await Promise.all(tasks);
assert.equal(count, 1);
assert.equal(await phase(), "received");
await call("events/unsubscribe", p);
await call("events/subscribe", p);
await call("events/unsubscribe", p);
await Promise.all(tasks);
assert.equal(count, 1);
assert.equal(await phase(), "cancelled");
await call("events/unsubscribe", p);
assert.equal(
  JSON.parse(
    (await call("tools/call", { name: "event_status", arguments: {} })).result
      .content[0].text,
  ).beforeCancel,
  "queued",
);
await call("events/subscribe", {
  ...p,
  delivery: { ...p.delivery, url: "https://example.org/c" },
});
await call("events/unsubscribe", {
  ...p,
  delivery: { ...p.delivery, url: "https://example.org/c" },
});
assert.equal(
  JSON.parse(
    (await call("tools/call", { name: "event_status", arguments: {} })).result
      .content[0].text,
  ).beforeCancel,
  "destination_unconfirmed",
);
console.log("cloud event fixture PASS");
const hash = (s) => createHash("sha256").update(s).digest("hex");
Object.assign(env, {
  WINDOW_WRAP: randomBytes(32).toString("base64"),
  WINDOW_HASH: hash("local"),
});
const win = { ...p, name: "bridge.window.ready" };
const fire = (key = "local", body = "") =>
  worker.fetch(
    new Request("https://fixture.invalid/window", {
      method: "POST",
      headers: { "x-window-key": key },
      body,
    }),
    env,
  );
const row = () => db.prepare("select * from window_checks").get();
assert.equal((await call("events/list")).result.events[1].name, win.name);
assert.equal((await (await fire()).json()).phase, "not_armed");
assert.ok((await call("events/subscribe", win)).result);
assert.equal(row().phase, "armed");
assert.ok((await call("events/subscribe", win, "other")).error);
assert.ok(!JSON.stringify(row()).includes(p.delivery.secret));
assert.equal((await fire("wrong")).status, 403);
assert.equal((await fire("local", "x")).status, 400);
const result = await Promise.all(
  [fire(), fire()].map(async (x) => (await x).json()),
);
assert.deepEqual(result.map((x) => x.phase).sort(), ["not_armed", "received"]);
assert.equal(result.find((r) => r.ref).ref, row().ref);
assert.equal(row().sealed, null);
assert.equal(count, 2);
await call("events/unsubscribe", win);
assert.equal(row().phase, "cancelled|received");
await call("events/subscribe", win);
await call("events/unsubscribe", win);
assert.equal((await (await fire()).json()).phase, "not_armed");
await call("events/subscribe", win);
db.exec("update window_checks set until_ms=1");
assert.equal((await (await fire()).json()).phase, "expired");
await call("events/subscribe", win);
global.fetch = async () => {
  throw Error();
};
assert.equal((await (await fire()).json()).phase, "unknown");
assert.equal((await (await fire()).json()).phase, "not_armed");
console.log("Windows signal fixture PASS");

db.exec(readFileSync("site/drizzle/0004_channels.sql", "utf8"));
const sub = (l) => ({
  ...p,
  name: "bridge.chat." + l.toLowerCase(),
  delivery: { ...p.delivery, url: p.delivery.url + l },
});
let notices = [];
global.fetch = async (url, { body }) => {
  const m = JSON.parse(body);
  if (m.challenge) return Response.json({ challenge: m.challenge });
  assert.deepEqual(Object.keys(m.data), ["ref"]);
  notices.push(m.data.ref);
  return new Response(null, { status: 202 });
};
async function pc(lane, op = "status", extra = {}) {
  const r = await worker.fetch(
    new Request("https://fixture.invalid/channels", {
      method: "POST",
      headers: { "x-window-key": "local" },
      body: JSON.stringify({ lane, op, ...extra }),
    }),
    env,
  );
  assert.equal(r.status, 200);
  return r.json();
}
const tool = async (session, ref, reply, user = "test") =>
  (
    await call(
      "tools/call",
      {
        name: reply === undefined ? "bridge_take" : "bridge_reply",
        arguments: { ref, ...(reply === undefined ? {} : { reply }) },
        _meta: { "openai/session": session },
      },
      user,
    )
  ).result;
const data = (r) => JSON.parse(r.content[0].text);
const route = async (lane, op, text) =>
  pc(lane, op, {
    mid: crypto.randomUUID(),
    generation: (await pc(lane)).generation,
    text,
  });
for (const l of ["A", "B"])
  assert.ok((await call("events/subscribe", sub(l))).result);
assert.equal((await route("A", "send", "early")).error, "not_verified");
for (const l of ["A", "B", "A", "B"]) {
  const sent = await route(l, "test");
  assert.equal(sent.stage, "received");
  const ref = notices.at(-1);
  assert.equal((await route(l, "test")).error, "busy");
  assert.ok((await tool(l, ref, undefined, "other")).isError);
  if (l === "B") assert.ok((await tool("A", ref)).isError);
  const msg = data(await tool(l, ref));
  assert.equal(msg.lane, l);
  assert.ok((await tool("other", ref)).isError);
  assert.ok((await tool(l, ref, "wrong")).isError);
  assert.ok(data(await tool(l, ref, msg.text)).stored);
  assert.ok(data(await tool(l, ref, msg.text)).stored);
  const s = await pc(l);
  assert.equal(s.answer, msg.text);
  await pc(l, "ack", s);
}
assert.ok((await call("events/subscribe", sub("A"))).result);
assert.equal((await pc("A")).renewed, 1);
const attachment = "/9j/" + "A".repeat(239996);
for (const lane of ["A", "B"]) {
  const state = await pc(lane);
  assert.equal(state.imageVersion, 1);
  const msg = {
    generation: state.generation,
    mid: crypto.randomUUID(),
    text: "fixture",
  };
  for (const images of [
    ["invalid"],
    [attachment.repeat(2)],
    Array(4).fill(attachment),
  ])
    assert.equal(
      (await pc(lane, "send", { ...msg, images })).error,
      "invalid_images",
    );
  const images = Array(3).fill(attachment);
  assert.equal((await pc(lane, "send", { ...msg, images })).stage, "received");
  const result = await tool(lane, notices.at(-1));
  assert.equal(data(result).text, "fixture");
  assert.equal(data(result).imageCount, 3);
  assert.deepEqual(
    result.content.slice(1),
    images.map((data) => ({ type: "image", mimeType: "image/jpeg", data })),
  );
  assert.ok(data(await tool(lane, notices.at(-1), "ok")).stored);
  await pc(lane, "ack", msg);
}
console.log("encrypted image transport PASS");
const sample = "  合成 🐈\r\n末尾  ";
assert.equal((await route("A", "send", sample)).stage, "received");
const ref = notices.at(-1);
assert.ok((await tool(undefined, ref)).isError);
assert.ok((await tool("B", ref)).isError);
assert.equal(data(await tool("A", ref)).text, sample);
assert.ok((await tool("B", ref, "bad")).isError);
assert.ok(data(await tool("A", ref, sample)).stored);
assert.equal((await pc("A")).answer, sample);
assert.ok(
  !JSON.stringify(db.prepare("SELECT * FROM channels").all()).includes("合成"),
);
await call("events/unsubscribe", sub("A"));
assert.equal((await pc("A")).stage, "unbound");
assert.ok((await tool("A", ref)).isError);
console.log("channels PASS");
await call("events/subscribe", sub("A"));
await route("A", "test");
const cancelled = notices.at(-1);
const before = await pc("A");
assert.equal(
  (
    await pc("A", "reset_test", {
      generation: before.generation,
      mid: before.mid,
    })
  ).stage,
  "idle",
);
assert.ok((await tool("A", cancelled)).isError);
assert.equal((await route("A", "send", "text")).error, "not_verified");
await route("A", "test");
assert.ok((await tool("B", notices.at(-1))).isError);
assert.equal((await pc("A")).stage, "conversation_reused");
console.log("revocation and collision PASS");
const checkB = async (session) =>
  (
    await call("tools/call", {
      name: "bridge_check_b",
      arguments: {},
      _meta: { "openai/session": session },
    })
  ).result;
await tool("A", notices.at(-1));
await call("events/unsubscribe", sub("B"));
await call("events/subscribe", sub("B"));
await route("B", "test");
const oldRef = notices.at(-1);
assert.ok((await checkB("A")).isError);
const pickup = data(await checkB("B"));
assert.equal(pickup.lane, "B");
assert.ok((await tool("B", oldRef)).isError);
assert.ok((await tool("A", pickup.ref, pickup.text)).isError);
assert.ok(data(await tool("B", pickup.ref, pickup.text)).stored);
assert.equal(data(await checkB("B")).stage, "answered");
console.log("independent B pickup PASS");
const bState = await pc("B");
const refresh = (
  await call("events/subscribe", { ...sub("B"), ttlMs: 7200000 })
).result;
assert.ok(refresh.refreshBefore);
assert.equal((await pc("B")).generation, bState.generation);
assert.equal((await pc("B")).passes, bState.passes);
assert.equal((await pc("B")).renewed, bState.renewed + 1);
await pc("B", "ack", { generation: bState.generation, mid: bState.mid });
const calls = [];
global.fetch = async (url, { body }) => {
  const m = JSON.parse(body);
  if (m.challenge) return Response.json({ challenge: m.challenge });
  calls.push(m);
  return new Response(null, { status: calls.length === 1 ? 503 : 202 });
};
assert.equal((await route("B", "test")).stage, "received");
assert.equal(calls.length, 2);
assert.deepEqual(calls[0], calls[1]);
db.exec("UPDATE channels SET expires=1 WHERE lane='B'");
assert.ok((await checkB("B")).isError);
assert.ok((await tool("B", calls[0].data.ref)).isError);
assert.equal((await route("B", "test")).error, "expired");
console.log("renewal, transient retry and expiry PASS");
