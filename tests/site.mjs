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
const listedTools = (await call("tools/list")).result.tools.map((t) => t.name);
assert.equal(new Set(listedTools).size, listedTools.length, "tools/list must not contain duplicates");
assert.equal(listedTools.filter((n) => n === "bridge_reply_part").length, 1);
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
const capabilitiesRequest = (key) => new Request("https://fixture.invalid/channels", {
  method: "POST",
  headers: { "x-window-key": key },
  body: JSON.stringify({lane: "A", op: "capabilities"}),
});
const noDatabase = {WINDOW_HASH: env.WINDOW_HASH};
assert.equal((await worker.fetch(capabilitiesRequest("other"), noDatabase)).status, 403);
const capabilities = await worker.fetch(capabilitiesRequest("local"), noDatabase);
assert.equal(capabilities.status, 200);
assert.equal(capabilities.headers.get("cache-control"), "no-store");
assert.deepEqual(await capabilities.json(), {
  workerVersion: JSON.parse(readFileSync("site/package.json", "utf8")).version,
  apiTextVersion: 1, replyPartsVersion: 1, replyBatchVersion: 1,
  maxBatchParts: 8, maxBatchBytes: 32768, cancelVersion: 1,
});
console.log("Authenticated Worker capabilities without reading channel state PASS");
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
const prior = await pc("A");
db.exec(readFileSync("site/drizzle/0005_pool.sql", "utf8"));
assert.deepEqual(await pc("A"), prior);
assert.equal((await pc("AA")).error, "invalid_lane");
assert.equal((await pc("a")).error, "invalid_lane");
const day = 86400000;
const started = Date.now();
const defaultSub = (await call("events/subscribe", sub("Z"))).result;
assert.ok(Date.parse(defaultSub.refreshBefore) >= started + day);
assert.ok(Date.parse(defaultSub.refreshBefore) <= Date.now() + day);
assert.equal((await pc("Z")).nonExpiring, false);
const daily = (await call("events/subscribe", { ...sub("Z"), ttlMs: day })).result;
assert.equal(daily.id, defaultSub.id);
assert.ok(Date.parse(daily.refreshBefore) >= started + day);
assert.ok(Date.parse(daily.refreshBefore) <= Date.now() + day);
const unlimited = (
  await call("events/subscribe", { ...sub("Z"), ttlMs: null })
).result;
assert.equal(unlimited.refreshBefore, null);
assert.equal(unlimited.id, defaultSub.id);
assert.equal((await pc("Z")).nonExpiring, true);
assert.equal((await route("Z","send","early")).error, "not_verified");
for (let i = 0; i < 2; ++i) {
  assert.equal((await route("Z", "test")).stage, "received");
  const ref = notices.at(-1);
  const msg = data(await tool("Z", ref));
  assert.equal(msg.lane, "Z");
  assert.ok(data(await tool("Z", ref, msg.text)).stored);
  await pc("Z", "ack", await pc("Z"));
}
db.exec("SAVEPOINT solo; DELETE FROM channels WHERE lane <> 'Z'");
assert.equal((await route("Z","send","solo")).stage,"received");
const solo = notices.at(-1);
assert.equal(data(await tool("Z",solo)).text,"solo");
assert.ok(data(await tool("Z",solo,"done")).stored);
assert.equal((await pc("Z")).answer,"done");
db.exec("ROLLBACK TO solo; RELEASE solo");
const verifiedZ = await pc("Z");
const week = (
  await call("events/subscribe", { ...sub("Z"), ttlMs: 7 * day })
).result;
assert.ok(Date.parse(week.refreshBefore) >= started + 7 * day);
assert.ok(Date.parse(week.refreshBefore) <= Date.now() + 7 * day);
assert.equal((await pc("Z")).nonExpiring, false);
assert.equal((await pc("Z")).generation, verifiedZ.generation);
assert.equal((await pc("Z")).passes, verifiedZ.passes);
const realNow = Date.now;
let currentZ = await pc("Z");
try {
  for (let i = 0; i < 3; i++) {
    const renewalTime = currentZ.expires - 3600000;
    Date.now = () => renewalTime;
    const renewal = (await call("events/subscribe", sub("Z"))).result;
    assert.equal(renewal.id, week.id);
    assert.equal(Date.parse(renewal.refreshBefore), renewalTime + day);
    const nextZ = await pc("Z");
    assert.equal(nextZ.expires, renewalTime + day);
    assert.equal(nextZ.renewed, currentZ.renewed + 1);
    assert.equal(nextZ.generation, verifiedZ.generation);
    assert.equal(nextZ.passes, verifiedZ.passes);
    currentZ = nextZ;
  }
} finally {
  Date.now = realNow;
}
console.log("three consecutive 24-hour renewals PASS");
await call("events/subscribe", { ...sub("Z"), ttlMs: null });
await call("events/unsubscribe", sub("Z"));
assert.equal((await pc("Z")).stage, "unbound");
console.log("pool migration and single lane Z PASS");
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

let holdWebhook;
const resolveFirst = Promise.withResolvers();
const firstDispatched = Promise.withResolvers();
let rejectNext = false;
global.fetch = async (url, { body }) => {
  const msg = JSON.parse(body);
  if (msg.challenge) return Response.json({ challenge: msg.challenge });
  notices.push(msg.data.ref);
  if (holdWebhook) {
    holdWebhook = false;
    firstDispatched.resolve(msg.data.ref);
    await resolveFirst.promise;
  }
  if (rejectNext) {
    rejectNext = false;
    return new Response(null, { status: 400 });
  }
  return new Response(null, { status: 202 });
};
for (const lane of ["X", "Y"]) {
  assert.ok((await call("events/subscribe", sub(lane))).result);
  for (let n = 0; n < 2; n++) {
    await route(lane, "test");
    const ref = notices.at(-1);
    const msg = data(await tool(lane, ref));
    assert.ok(data(await tool(lane, ref, msg.text)).stored);
    await pc(lane, "ack", await pc(lane));
  }
}
const turnFor = async (lane, text) => ({
  generation: (await pc(lane)).generation,
  mid: crypto.randomUUID(),
  text,
});
assert.equal((await pc("X")).cancelVersion, 1);
const alpha = await turnFor("X", "conversation one");
const beta = await turnFor("X", "conversation two");
const independent = await turnFor("Y", "different channel");
holdWebhook = true;
const pending = pc("X", "send", alpha);
const firstRef = await firstDispatched.promise;
const extras = { generation: alpha.generation, mid: alpha.mid };
assert.equal((await pc("X", "send", beta)).error, "busy");
assert.equal((await pc("X", "cancel", beta)).error, "not_pending");
assert.equal((await pc("X", "cancel", {
  ...extras, generation: crypto.randomUUID(),
})).error, "binding_changed");
assert.equal((await pc("Y", "send", independent)).stage, "received");
const independentRef = notices.at(-1);
assert.equal(data(await tool("Y", independentRef)).text, independent.text);
assert.equal(data(await tool("X", firstRef)).text, alpha.text);
assert.ok((await tool("X", firstRef)).isError);
assert.deepEqual(await pc("X", "cancel", extras), {
  mid: alpha.mid, stage: "cancelled", ok: true,
});
assert.deepEqual(await pc("X", "cancel", extras), {
  mid: alpha.mid, stage: "cancelled", ok: true,
});
const afterRestart = await pc("X");
assert.equal(afterRestart.mid, alpha.mid);
assert.equal(afterRestart.stage, "cancelled");
assert.equal(afterRestart.generation, extras.generation);
assert.equal(afterRestart.passes, 2);
assert.equal(afterRestart.sessionBound, true);
assert.ok(data(await tool("Y", independentRef, "unaffected")).stored);
assert.equal((await pc("Y")).answer, "unaffected");

assert.equal((await pc("X", "send", beta)).stage, "received");
const secondRef = notices.at(-1);
resolveFirst.resolve();
assert.equal((await pending).mid, alpha.mid);
assert.equal((await pc("X", "cancel", extras)).error, "not_pending");
assert.ok((await tool("X", firstRef)).isError);
assert.ok((await tool("X", firstRef, "late old reply")).isError);
assert.equal(data(await tool("X", secondRef)).text, beta.text);
assert.ok(data(await tool("X", secondRef, "remaining answer")).stored);
assert.equal((await pc("X", "cancel", beta)).error, "not_pending");
assert.equal((await pc("X", "send", await turnFor("X", "next"))).error, "busy");
assert.equal((await pc("X")).answer, "remaining answer");
await pc("X", "ack", beta);
console.log("same-channel contention, isolated cancellation and late callback PASS");

for (const stage of ["sending", "received", "unknown", "taken"]) {
  const t = await turnFor("X", stage);
  assert.equal((await pc("X", "send", t)).stage, "received");
  const ref = notices.at(-1);
  if (stage === "taken") assert.equal(data(await tool("X", ref)).text, stage);
  db.prepare("UPDATE channels SET stage=?,updated=? WHERE lane='X'").run(
    stage, Date.now() - (stage === "taken" ? 61 : 16) * 60 * 1000,
  );
  // Enforce the lease even when the remote callback arrives before a desktop poll.
  assert.ok((await tool("X", ref, stage === "taken" ? "late" : undefined)).isError);
  const expired = await pc("X");
  assert.equal(expired.mid, t.mid);
  assert.equal(expired.stage, "timed_out");
  assert.equal(expired.generation, t.generation);
  assert.equal(expired.passes, 2);
  const core = db.prepare("SELECT ticket,payload,answer FROM channels WHERE lane='X'").get();
  assert.deepEqual({ ...core }, { ticket: null, payload: null, answer: null });
}
const staleBeforeSend = await turnFor("X", "stale without polling");
assert.equal((await pc("X", "send", staleBeforeSend)).stage, "received");
const newAfterStale = await turnFor("X", "new after stale");
db.prepare("UPDATE channels SET updated=? WHERE lane='X'").run(Date.now() - 16 * 60 * 1000);
rejectNext = true;
assert.equal((await pc("X", "send", newAfterStale)).stage, "rejected");
const rejectedRef = notices.at(-1);
assert.equal((await pc("X")).stage, "rejected");
assert.ok((await tool("X", rejectedRef)).isError);
assert.equal((await pc("X", "send", await turnFor("X", "after rejection"))).stage, "received");
console.log("stale-turn leases, restart status and rejected delivery recovery PASS");

// Exercise the real in-memory Worker route, DB, callback, take/reply and ack.
const apiLane = "Y";
await pc(apiLane, "ack", await pc(apiLane));
const apiCap = await pc(apiLane);
assert.equal(apiCap.apiTextVersion, 1);
assert.equal(apiCap.apiTextMaxBytes, 720000);
assert.equal(apiCap.apiEnvelopeMaxBytes, 732032);
const apiSend = async (text, extra = {}) => pc(apiLane, "send", {
  ...await turnFor(apiLane, text), apiTextVersion: 1, ...extra,
});
const passText = async (str, kind = 1) => {
  const args = await turnFor(apiLane, str);
  if (kind) args.apiTextVersion = kind;
  assert.equal((await pc(apiLane, "send", args)).stage, "received");
  const ref = notices.at(-1);
  assert.equal(data(await tool(apiLane, ref)).text, str);
  assert.ok(data(await tool(apiLane, ref, "ok")).stored);
  await pc(apiLane, "ack", args);
};
await passText("a".repeat(12000), 0);
assert.ok((await pc(apiLane, "send", await turnFor(apiLane, "a".repeat(12001)))).error);
assert.ok((await apiSend("a", {apiTextVersion: 2})).error);
await passText("a".repeat(720000));
await passText("\u4e2d".repeat(240000));
const beforeOversize = notices.length;
assert.ok((await apiSend("a".repeat(720001))).error);
assert.ok((await apiSend("\u4e2d".repeat(240000)+"x")).error);
// UTF-8 text fits; JSON escaping or images push the combined envelope over.
assert.equal((await apiSend("a"+"\u0000".repeat(123000))).error, "api_envelope_too_large");
const image = "/9j/" + "A".repeat(359996);
assert.equal((await apiSend("x".repeat(15000), {images: [image, image]})).error,
  "api_envelope_too_large");
assert.equal(notices.length, beforeOversize);
assert.equal((await pc(apiLane)).stage, "answered");
const imagePair = [image, image];
const emptyBytes = Buffer.byteLength(JSON.stringify({text:"", images:imagePair}));
const fitsCombined = "t".repeat(apiCap.apiEnvelopeMaxBytes - emptyBytes);
assert.ok(fitsCombined.length > 0 && fitsCombined.length < 12000 + 64);
const oversizeCombined = await apiSend(fitsCombined+"x", {images:imagePair});
assert.equal(oversizeCombined.error, "api_envelope_too_large");
assert.equal(oversizeCombined.maxBytes, 732032);
assert.equal(notices.length, beforeOversize);
assert.equal((await apiSend(fitsCombined, {images:imagePair})).stage, "received");
const bigRef = notices.at(-1);
const takenBig = await tool(apiLane, bigRef);
assert.equal(data(takenBig).text, fitsCombined);
assert.equal(data(takenBig).imageCount, 2);
assert.deepEqual(takenBig.content.slice(1).map(x=>x.data), imagePair);
assert.ok((await tool(apiLane, bigRef, "o".repeat(12001))).isError);
assert.ok(data(await tool(apiLane, bigRef, "ok")).stored);
await pc(apiLane, "ack", await pc(apiLane));
console.log("advanced UTF-8 text: 720000 accepted, 720001 refused; combined payload bound; legacy 12000 unchanged PASS");

// C's no-ref pilot is prebound to the owner and exact trusted conversation.
const challenge=crypto.randomUUID();
const cCall = async (name, session, user = "test", args = {}) => (
  await call("tools/call", {
    name, arguments: args, ...(session === undefined ? {} : {_meta: {"openai/session": session}}),
  }, user)
).result;
const cPair = (session, user) => cCall("bridge_pair_c_identity", session, user, {challenge});
const cCheck = (session, user) => cCall("bridge_check_c", session, user);
const cs = "testing-C-dedicated";
const otherC = "testing-C-foreign";
const abBefore = await Promise.all([pc("A"), pc("B")]);
assert.ok((await call("events/subscribe", sub("C"))).result);
assert.ok((await cPair(undefined)).isError);
assert.ok((await cPair(cs, "other-account")).isError);
assert.ok((await cPair("A")).isError);
assert.ok((await cCheck(cs)).isError);
const pair = data(await cPair(cs));
const wrongPair = data(await cPair(otherC));
assert.equal(pair.lane, "C");
assert.equal(typeof pair.proof, "string");
assert.ok(pair.proof.length > 32);
assert.ok(!("fingerprint" in pair));
assert.notEqual(pair.proof, wrongPair.proof);
const cp = {generation: pair.generation, challenge, proof: pair.proof};
assert.notEqual((await pc("C", "pair_c", {...cp, generation: crypto.randomUUID()})).ok, true);
assert.notEqual((await pc("C", "pair_c", {...cp, challenge: crypto.randomUUID()})).ok, true);
assert.notEqual((await pc("C", "pair_c", {...cp, proof: cp.proof.slice(0,-8)})).ok, true);
assert.notEqual((await pc("C", "pair_c", {generation:pair.generation, fingerprint:"1".repeat(64)})).ok, true);
const utcNow = Date.now;
try {
  const proofClock = utcNow();
  Date.now = () => proofClock + 5 * 60 * 1000 + 3000;
  assert.equal((await pc("C", "pair_c", cp)).error, "pair_c_proof_expired");
} finally {
  Date.now = utcNow;
}
const pendingC = await route("C", "test");
assert.equal(pendingC.stage, "received");
assert.notEqual((await pc("C", "pair_c", cp)).ok, true);
db.prepare("UPDATE channels SET updated=? WHERE lane='C'").run(Date.now() - 16 * 60 * 1000);
assert.equal((await pc("C")).stage, "timed_out");
const pinned = await pc("C", "pair_c", cp);
assert.equal(pinned.ok, true);
assert.equal(pinned.sessionBound, true);
assert.equal((await pc("C", "pair_c", cp)).ok, true);
assert.equal((await pc("C", "pair_c", {...cp, proof:wrongPair.proof})).error,
  "conversation_mismatch");
assert.equal(data(await cCheck(cs)).stage, "timed_out");
assert.equal((await pc("C")).mid, pendingC.mid);
assert.ok((await cCheck(otherC)).isError);

assert.equal((await pc("C")).passes, 0);
assert.equal((await pc("C")).pairCVersion, 1);
for (let n = 0; n < 2; n++) {
  const requested = await route("C", "test");
  assert.equal(requested.stage, "received");
  const before = await pc("C");
  assert.ok((await tool(otherC, notices.at(-1))).isError);
  assert.equal(before.mid, requested.mid);
  assert.ok((await cCheck(otherC)).isError);
  assert.ok((await cCheck(cs, "other-account")).isError);
  assert.equal((await pc("C")).stage, "received", "foreign requests must not consume the fixture");
  const claims = (await Promise.all([cCheck(cs), cCheck(cs)])).filter(r => !r.isError).map(data);
  assert.equal(claims.filter(r => r.kind === "test").length, 1, "exactly one claim");
  const claimed = claims.find(r => r.kind === "test");
  assert.equal(claimed.lane, "C");
  assert.equal(claimed.kind, "test");
  assert.equal(claimed.sessionBound, true);
  assert.equal(typeof claimed.text, "string");
  assert.equal(data(await cCheck(cs)).stage, "taken");
  assert.ok((await tool(otherC, claimed.ref, claimed.text)).isError);
  assert.ok(data(await tool(cs, claimed.ref, claimed.text)).stored);
  assert.ok(data(await tool(cs, claimed.ref, claimed.text)).stored);
  assert.ok((await tool(cs, claimed.ref, "different replay")).isError);
  const answered = await pc("C");
  assert.equal(answered.stage, "answered");
  assert.equal(answered.mid, requested.mid);
  assert.equal(answered.passes, n + 1);
  await pc("C", "ack", answered);
}
const ordinary = await route("C", "send", "paired C send via bridge_check_c");
assert.equal(ordinary.stage, "received");
const ordinaryOriginalRef = notices.at(-1);
assert.ok((await tool(otherC, ordinaryOriginalRef)).isError);
assert.ok((await cCheck(otherC)).isError);
assert.ok((await cCheck("A")).isError);
assert.ok((await cCheck(cs, "other-account")).isError);
assert.equal((await pc("C")).stage, "received", "foreign callers must not claim C send");
const sendClaims = (await Promise.all([cCheck(cs), cCheck(cs)])).filter(r => !r.isError).map(data);
assert.equal(sendClaims.filter(r => r.kind === "send").length, 1, "exactly one C send claim");
const claimedSend = sendClaims.find(r => r.kind === "send");
assert.equal(claimedSend.lane, "C");
assert.equal(claimedSend.kind, "send");
assert.equal(claimedSend.text, "paired C send via bridge_check_c");
assert.equal(claimedSend.sessionBound, true);
assert.ok((await tool(cs, ordinaryOriginalRef)).isError, "old webhook ref invalidated after check");
assert.ok((await tool(otherC, claimedSend.ref, "spoof")).isError);
assert.ok(data(await tool(cs, claimedSend.ref, "reply-from-c")).stored);
const answeredSend = await pc("C");
assert.equal(answeredSend.stage, "answered");
assert.equal(answeredSend.answer, "reply-from-c");
await pc("C", "ack", answeredSend);
// Opt-in replyPartsVersion: 1 + image on C check unwraps text cleanly like bridge_take.
const cGen = (await pc("C")).generation;
const cPartsTurn = await pc("C", "send", {
  generation: cGen,
  mid: crypto.randomUUID(),
  text: "c fragmented payload",
  images: ["/9j/AAAA"],
  apiTextVersion: 1,
  replyPartsVersion: 1,
});
assert.equal(cPartsTurn.stage, "received");
const cPartsRaw = await cCheck(cs);
assert.equal(cPartsRaw.isError, false);
assert.equal(cPartsRaw.content.length, 2);
assert.equal(cPartsRaw.content[1].type, "image");
const cPartsMsg = data(cPartsRaw);
assert.equal(cPartsMsg.kind, "send");
assert.equal(cPartsMsg.text, "c fragmented payload");
assert.equal(cPartsMsg.imageCount, 1);
assert.equal(cPartsMsg.replyPartsVersion, 1);
assert.equal(cPartsMsg.maxPartBytes, 16384);
assert.equal(cPartsMsg.maxReplyBytes, 262144);
assert.ok(data(await cCall("bridge_reply_part", cs, "test", {
  ref: cPartsMsg.ref, index: 0, text: "c-part-0", final: true,
})).stored);
const cPartsDone = await pc("C");
assert.equal(cPartsDone.stage, "answered");
assert.equal(cPartsDone.replyPartCount, 1);
assert.equal((await pc("C", "reply_part", {...cPartsDone, index: 0})).text, "c-part-0");
await pc("C", "ack", cPartsDone);
const staleC = await route("C", "test");
assert.equal(staleC.stage, "received");
db.prepare("UPDATE channels SET updated=? WHERE lane='C'").run(Date.now() - 16 * 60 * 1000);
assert.ok((await cCheck(otherC)).isError);
assert.equal(db.prepare("SELECT stage FROM channels WHERE lane='C'").get().stage, "received");
assert.equal(data(await cCheck(cs)).stage, "received");
assert.equal((await pc("C")).stage, "timed_out");
const expiredC = await route("C", "test");
assert.equal(expiredC.stage, "received");
db.exec("UPDATE channels SET expires=1 WHERE lane='C'");
assert.ok((await cCheck(cs)).isError);
assert.deepEqual(await Promise.all([pc("A"), pc("B")]), abBefore);
console.log("C paired owner/session, single claim, two Windows verifications, verified send/parts pickup, expiry and A/B preserved PASS");








const partCall = (session, ref, index, text, final, owner = "test") => cCall(
  "bridge_reply_part", session, owner, {ref, index, text, final},
);
const oldTurn = await turnFor(apiLane, "legacy has no fragmentation option");
assert.equal((await pc(apiLane, "send", oldTurn)).stage, "received");
const oldReply = notices.at(-1);
assert.equal(data(await tool(apiLane, oldReply)).replyPartsVersion, undefined);
assert.equal(data(await partCall(apiLane, oldReply, 0, "no", true)).error, "unsupported_reply_parts");
assert.ok(data(await tool(apiLane, oldReply, "legacy-ok")).stored);
await pc(apiLane, "ack", oldTurn);

const partsTurn = await apiSend("synthetic long reply", {replyPartsVersion: 1});
assert.equal(partsTurn.stage, "received");
assert.equal((await pc(apiLane)).replyPartsVersion, 1);
const partsRef = notices.at(-1);
const partsTake = data(await tool(apiLane, partsRef));
assert.equal(partsTake.text, "synthetic long reply");
assert.equal(partsTake.replyPartsVersion, 1);
const fragment = "\u4e2d".repeat(5000) + "🙂" + "end";
assert.ok((await partCall("wrong-origin", partsRef, 0, fragment, false)).isError);
assert.ok((await partCall(apiLane, partsRef, 0, fragment, false, "other")).isError);
assert.equal(data(await partCall(apiLane, partsRef, 1, "last", true)).error, "reply_part_out_of_order");
assert.ok(data(await partCall(apiLane, partsRef, 0, fragment, false)).stored);
assert.ok(data(await partCall(apiLane, partsRef, 0, fragment, false)).stored);
assert.equal(data(await partCall(apiLane, partsRef, 0, fragment + "x", false)).error, "reply_part_conflict");
assert.ok((await tool(apiLane, partsRef, "cannot overwrite staged parts")).isError);
assert.equal((await pc(apiLane)).answer, undefined);
assert.equal((await pc(apiLane, "reply_part", {...await pc(apiLane), index:0})).error, "reply_part_unavailable");
assert.ok(data(await partCall(apiLane, partsRef, 1, "\r\n finished", true)).stored);
assert.ok(data(await partCall(apiLane, partsRef, 1, "\r\n finished", true)).stored);
const manifest = await pc(apiLane);
assert.equal(manifest.replyPartCount, 2);
assert.equal(manifest.replyTotalBytes, Buffer.byteLength(fragment + "\r\n finished"));
assert.equal(manifest.answer, undefined);
assert.equal((await pc(apiLane, "reply_part", {...manifest, generation: crypto.randomUUID(), index:0})).error,
  "binding_changed");
assert.equal((await pc(apiLane, "reply_part", {...manifest, mid: crypto.randomUUID(), index:0})).error,
  "reply_part_unavailable");
const fetched = await Promise.all([0, 1].map(index=>pc(apiLane,"reply_part",{...manifest,index})));
assert.equal(fetched.map(p=>p.text).join(""), fragment + "\r\n finished");
assert.deepEqual(fetched.map(p=>p.final), [false, true]);
await pc(apiLane, "ack", manifest);
assert.equal((await pc(apiLane, "reply_part", {...manifest, index:0})).error, "reply_part_unavailable");
assert.ok((await partCall(apiLane, partsRef, 1, "\r\n finished", true)).isError);

const cancelledParts = await apiSend("cancel fragment", {replyPartsVersion: 1});
const cancelledRef = notices.at(-1);
assert.equal(data(await tool(apiLane, cancelledRef)).replyPartsVersion, 1);
assert.ok((await partCall(apiLane, cancelledRef,0,"x".repeat(16385),false)).isError);
assert.ok(data(await partCall(apiLane,cancelledRef,0,"will be discarded",false)).stored);
assert.equal((await pc(apiLane,"cancel",await pc(apiLane))).stage,"cancelled");
assert.ok((await partCall(apiLane,cancelledRef,1,"too late",true)).isError);
assert.equal((await pc(apiLane)).answer,undefined);
console.log("opt-in reply fragments: exact identity, ordered and bounded replay, cancellation, ACK and legacy fallback PASS");

const maxTurn = await apiSend("aggregate limit", {replyPartsVersion: 1});
assert.equal(maxTurn.stage,"received");
const maxRef = notices.at(-1);
assert.equal(data(await tool(apiLane,maxRef)).replyPartsVersion,1);
const maxPart = "x".repeat(16384);
for (let j=0; j<15; ++j) {
  assert.ok(data(await partCall(apiLane,maxRef,j,maxPart,false)).stored);
}
assert.equal(data(await partCall(apiLane,maxRef,15,maxPart,false)).error,"reply_part_limit");
assert.ok(data(await partCall(apiLane,maxRef,15,maxPart,true)).stored);
const largeAnswer = await pc(apiLane);
assert.equal(largeAnswer.replyTotalBytes,262144);
assert.equal(largeAnswer.replyPartCount,16);
const maxBatch = {generation: largeAnswer.generation, mid: largeAnswer.mid, batchVersion: 1};
const firstLarge = (await pc(apiLane, "status", maxBatch)).replyBatch;
assert.deepEqual(firstLarge.map(row => row.index), [0, 1]);
assert.equal(Buffer.byteLength(firstLarge.map(row => row.text).join("")), 32768);
const lastLarge = (await pc(apiLane, "reply_part", {...maxBatch, index: 14})).replyBatch;
assert.deepEqual(lastLarge.map(row => [row.index, row.final]), [[14, false], [15, true]]);
await pc(apiLane,"ack",largeAnswer);
console.log("fragmented reply aggregate limit: exact 256 KiB accepted, cannot extend it PASS");

assert.equal((await apiSend("batch count", {replyPartsVersion: 1})).stage, "received");
const batchRef = notices.at(-1);
assert.equal(data(await tool(apiLane, batchRef)).replyPartsVersion, 1);
for (let i = 0; i < 10; i++) {
  assert.ok(data(await partCall(apiLane, batchRef, i, "part-" + i, i === 9)).stored);
}
const batchManifest = await pc(apiLane);
const batchKey = {generation: batchManifest.generation, mid: batchManifest.mid, batchVersion: 1};
const firstEight = (await pc(apiLane, "status", batchKey)).replyBatch;
assert.deepEqual(firstEight.map(row => row.index), [0, 1, 2, 3, 4, 5, 6, 7]);
assert.ok(firstEight.every(row => !row.final));
const lastTwo = (await pc(apiLane, "reply_part", {...batchKey, index: 8})).replyBatch;
assert.deepEqual(lastTwo.map(row => [row.text, row.final]), [["part-8", false], ["part-9", true]]);
await pc(apiLane, "ack", batchManifest);
assert.equal((await pc(apiLane, "status", batchKey)).replyBatch, undefined);
console.log("reply batch limits: 8 fragments or 32 KiB, exact continuation and ACK PASS");

// Independently paired lanes may recover tests and verified sends after misdelivery.
for (const lane of "DEF") {
  const id = lane.toLowerCase(), session = "dedicated-" + lane;
  const issue = who => cCall(`bridge_pair_${id}_identity`, who, "test", {challenge});
  const check = who => cCall(`bridge_check_${id}`, who);
  assert.ok((await call("events/subscribe", sub(lane))).result);
  const {generation, pairVersion} = await pc(lane);
  assert.equal(pairVersion, 1);
  assert.ok((await issue("A")).isError);
  assert.ok((await check(session)).isError);
  const {proof} = data(await issue(session));
  const pairOp = "pair_" + id;
  assert.ok((await pc(lane,pairOp,{generation,challenge,proof:pair.proof})).error);
  assert.ok((await pc(lane,pairOp,{generation,challenge,proof})).ok);
  for (let n=1; n<=2; n++) {
    assert.equal((await route(lane,"test")).stage,"received");
    const original = notices.at(-1);
    assert.ok((await tool("A",original)).isError);
    assert.ok((await check("A")).isError);
    const claimed = data(await check(session));
    assert.equal(claimed.lane,lane);
    assert.equal(claimed.kind,"test");
    assert.ok((await tool(session,original)).isError);
    assert.equal(data(await check(session)).stage,"taken");
    assert.ok(data(await tool(session,claimed.ref,claimed.text)).stored);
    const state = await pc(lane);
    assert.equal(state.passes,n);
    await pc(lane,"ack",state);
  }
  const sendTurn = await pc(lane, "send", {
    generation,
    mid: crypto.randomUUID(),
    text: `paired ${lane} send`,
    apiTextVersion: 1,
    replyPartsVersion: 1,
  });
  assert.equal(sendTurn.stage, "received");
  assert.ok((await check("A")).isError);
  const claimedSend = data(await check(session));
  assert.equal(claimedSend.lane, lane);
  assert.equal(claimedSend.kind, "send");
  assert.equal(claimedSend.text, `paired ${lane} send`);
  assert.equal(claimedSend.replyPartsVersion, 1);
  assert.ok(data(await tool(session, claimedSend.ref, `ok-${lane}`)).stored);
  const doneSend = await pc(lane);
  assert.equal(doneSend.stage, "answered");
  assert.equal(doneSend.answer, `ok-${lane}`);
  await pc(lane, "ack", doneSend);
}
console.log("D/E/F isolated pairing, misdelivery, two tests and verified send pickup PASS");

// Progressive reply-parts: opt-in taken-stage reads, strict bounds/identity/expiry, and final completion.
const progTurn = await apiSend("progressive stream fixture", {replyPartsVersion: 1});
assert.equal(progTurn.stage, "received");
const progRef = notices.at(-1);
assert.equal(data(await tool(apiLane, progRef)).replyPartsVersion, 1);
const takenEmpty = await pc(apiLane);
assert.equal(takenEmpty.stage, "taken");
assert.equal(takenEmpty.replyPartial, undefined);
assert.equal(takenEmpty.replyPartCount, undefined);
assert.equal(takenEmpty.replyPartialBytes, undefined);
assert.equal(takenEmpty.answer, undefined);
assert.equal((await pc(apiLane, "reply_part", {generation: takenEmpty.generation, mid: takenEmpty.mid, index: 0, partial: true})).error, "reply_part_unavailable");

const p0 = "第一段：progressive chunk zero\n";
const p1 = "第二段：chunk one 🚀\n";
const p2 = "第三段：final chunk.";
assert.ok(data(await partCall(apiLane, progRef, 0, p0, false)).stored);
const partial1 = await pc(apiLane);
assert.equal(partial1.stage, "taken");
assert.equal(partial1.replyPartial, true);
assert.equal(partial1.replyPartCount, 1);
assert.equal(partial1.replyPartialBytes, Buffer.byteLength(p0));
assert.equal(partial1.replyTotalBytes, undefined);
assert.equal(partial1.answer, undefined);
assert.ok(db.prepare("SELECT payload FROM channels WHERE lane=?").get(apiLane).payload, "payload must stay intact while taken");

// Without partial:true, taken-stage reply_part remains unavailable (strict backward compatibility).
assert.equal((await pc(apiLane, "reply_part", {generation: partial1.generation, mid: partial1.mid, index: 0})).error, "reply_part_unavailable");
assert.equal((await pc(apiLane, "reply_part", {generation: partial1.generation, mid: partial1.mid, index: 0, partial: "yes"})).error, "reply_part_unavailable");
// With partial:true, committed part 0 is readable with exact identity and final:false.
const read0 = await pc(apiLane, "reply_part", {generation: partial1.generation, mid: partial1.mid, index: 0, partial: true});
assert.deepEqual(read0, {lane: apiLane, generation: partial1.generation, mid: partial1.mid, index: 0, text: p0, final: false});
// Out-of-range, negative, float, string, generation mismatch, mid mismatch, and bad auth fail closed.
for (const badIndex of [1, -1, 1.5, 32, "0"]) {
  assert.equal((await pc(apiLane, "reply_part", {generation: partial1.generation, mid: partial1.mid, index: badIndex, partial: true})).error, "reply_part_unavailable");
}
assert.equal((await pc(apiLane, "reply_part", {generation: crypto.randomUUID(), mid: partial1.mid, index: 0, partial: true})).error, "binding_changed");
assert.equal((await pc(apiLane, "reply_part", {generation: partial1.generation, mid: crypto.randomUUID(), index: 0, partial: true})).error, "reply_part_unavailable");
const badKeyRes = await worker.fetch(
  new Request("https://fixture.invalid/channels", {
    method: "POST",
    headers: {"x-window-key": "wrong"},
    body: JSON.stringify({lane: apiLane, op: "reply_part", generation: partial1.generation, mid: partial1.mid, index: 0, partial: true}),
  }),
  env,
);
assert.equal(badKeyRes.status, 403);

// Second committed chunk advances count and partial bytes monotonically.
assert.ok(data(await partCall(apiLane, progRef, 1, p1, false)).stored);
const partial2 = await pc(apiLane);
assert.equal(partial2.stage, "taken");
assert.equal(partial2.replyPartial, true);
assert.equal(partial2.replyPartCount, 2);
assert.equal(partial2.replyPartialBytes, Buffer.byteLength(p0 + p1));
const exactBatch = {batchVersion: 1, generation: partial2.generation, mid: partial2.mid};
assert.equal(partial2.replyBatch, undefined);
assert.equal((await pc(apiLane, "status", exactBatch)).replyBatch, undefined);
assert.equal((await pc(apiLane, "status", {...exactBatch, partialFrom: 0, mid: crypto.randomUUID()})).replyBatch, undefined);
assert.deepEqual((await pc(apiLane, "status", {...exactBatch, partialFrom: 1})).replyBatch.map(x=>x.text), [p1]);
assert.deepEqual((await pc(apiLane, "reply_part", {...exactBatch, index: 0, partial:true})).replyBatch.map(x=>x.text), [p0, p1]);
assert.equal(partial2.answer, undefined);
const read1 = await pc(apiLane, "reply_part", {generation: partial2.generation, mid: partial2.mid, index: 1, partial: true});
assert.deepEqual(read1, {lane: apiLane, generation: partial2.generation, mid: partial2.mid, index: 1, text: p1, final: false});
assert.equal((await pc(apiLane, "reply_part", {generation: partial2.generation, mid: partial2.mid, index: 2, partial: true})).error, "reply_part_unavailable");

// Expiry during taken stage rejects partial read and clears partial state.
db.exec("SAVEPOINT prog_expiry");
db.prepare("UPDATE channels SET expires=1 WHERE lane=?").run(apiLane);
assert.equal((await pc(apiLane, "reply_part", {generation: partial2.generation, mid: partial2.mid, index: 0, partial: true})).error, "reply_part_unavailable");
assert.equal((await pc(apiLane)).stage, "timed_out");
db.exec("ROLLBACK TO prog_expiry; RELEASE prog_expiry");

// Final chunk transitions cleanly to answered with exact backward-compatible manifest shape.
assert.ok(data(await partCall(apiLane, progRef, 2, p2, true)).stored);
const progDone = await pc(apiLane);
assert.equal(progDone.stage, "answered");
assert.equal(progDone.replyPartial, undefined);
assert.equal(progDone.replyPartialBytes, undefined);
assert.equal(progDone.replyPartCount, 3);
assert.equal(progDone.replyTotalBytes, Buffer.byteLength(p0 + p1 + p2));
assert.equal(progDone.answer, undefined);
assert.equal(db.prepare("SELECT payload FROM channels WHERE lane=?").get(apiLane).payload, null);
const finalParts = await Promise.all([0, 1, 2].map((index) => pc(apiLane, "reply_part", {generation: progDone.generation, mid: progDone.mid, index})));
assert.deepEqual((await pc(apiLane, "status", {...exactBatch, partialFrom: 2})).replyBatch, finalParts);
assert.deepEqual((await pc(apiLane, "reply_part", {...exactBatch, index: 1})).replyBatch, finalParts.slice(1));
assert.equal(finalParts.map((x) => x.text).join(""), p0 + p1 + p2);
assert.deepEqual(finalParts.map((x) => x.final), [false, false, true]);
// A late in-flight partial:true read for an earlier index after transition to answered still sees final:false cleanly.
assert.deepEqual(await pc(apiLane, "reply_part", {generation: progDone.generation, mid: progDone.mid, index: 1, partial: true}),
  {lane: apiLane, generation: progDone.generation, mid: progDone.mid, index: 1, text: p1, final: false});
await pc(apiLane, "ack", progDone);
assert.equal((await pc(apiLane, "reply_part", {generation: progDone.generation, mid: progDone.mid, index: 0, partial: true})).error, "reply_part_unavailable");
console.log("progressive taken-stage reply fragments: opt-in partial reads, bounds/identity/expiry and final transition PASS");

// bridge_check_b must also unwrap opt-in replyPartsVersion: 1 payloads cleanly (text-only and with images).
await call("events/unsubscribe", sub("B"));
assert.ok((await call("events/subscribe", sub("B"))).result);
for (let n = 0; n < 2; n++) {
  assert.equal((await route("B", "test")).stage, "received");
  const pickup = data(await checkB("B"));
  assert.equal(pickup.kind, "test");
  assert.ok(data(await tool("B", pickup.ref, pickup.text)).stored);
  await pc("B", "ack", await pc("B"));
}
const bGen = (await pc("B")).generation;
const bPartsSend = await pc("B", "send", {
  generation: bGen,
  mid: crypto.randomUUID(),
  text: "b fragmented send text",
  apiTextVersion: 1,
  replyPartsVersion: 1,
});
assert.equal(bPartsSend.stage, "received");
const bClaimed = data(await checkB("B"));
assert.equal(bClaimed.lane, "B");
assert.equal(bClaimed.kind, "send");
assert.equal(bClaimed.text, "b fragmented send text");
assert.equal(bClaimed.replyPartsVersion, 1);
assert.equal(bClaimed.maxPartBytes, 16384);
assert.equal(bClaimed.maxReplyBytes, 262144);
assert.ok(data(await partCall("B", bClaimed.ref, 0, "b-part-reply", true)).stored);
const bDone = await pc("B");
assert.equal(bDone.stage, "answered");
assert.equal((await pc("B", "reply_part", {...bDone, index: 0})).text, "b-part-reply");
const bAck = await pc("B", "ack", bDone);
assert.equal(bAck.ok, true);
assert.equal(bAck.lane, "B");
assert.equal(bAck.stage, "answered");
assert.equal(bAck.seen, true);
assert.equal(bAck.mid, bDone.mid);
assert.equal(bAck.generation, bDone.generation);
assert.equal(bAck.answer, undefined);
// Non-matching mid ack never claims authoritative seen=true state.
const staleAck = await pc("B", "ack", { generation: bDone.generation, mid: crypto.randomUUID() });
assert.deepEqual(staleAck, { ok: true });
console.log("bridge_check_b replyPartsVersion unwrap, fragmented reply, and authoritative ack PASS");
