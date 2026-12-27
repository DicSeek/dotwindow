// Real Node OpenAI SDK; numeric loopback, ephemeral port, no env proxy or keys.
"use strict";
const fs = require("node:fs");
const path = require("node:path");
const assert = require("node:assert/strict");
async function run() {
  const pkg = path.join(process.argv[2], "openai");
  const version = JSON.parse(fs.readFileSync(path.join(pkg, "package.json"), "utf8")).version;
  assert.equal(version, "7.80.0", "unexpected Node SDK version");
  const OpenAI = require(pkg).default;
  const { url, token, model, answer, prompt } = JSON.parse(fs.readFileSync(0, "utf8"));
  const parsed = new URL(url);
  assert.ok(parsed.protocol === "http:" && parsed.hostname === "127.0.0.1" && parsed.port
            && parsed.pathname === "/v1" && !parsed.username && !parsed.password && !parsed.search);
  const client = new OpenAI({ apiKey: token, baseURL: url, maxRetries: 0, timeout: 12000 });
  assert.ok((await client.models.list()).data.some(m => m.id === model));
  assert.equal((await client.models.retrieve(model)).id, model);
  const r = { model, input: prompt, store: false }, c = { model, messages: [{ role: "user", content: prompt }] };
  assert.equal((await client.responses.create(r)).output_text, answer);
  const stream = client.responses.stream(r);
  let text = "", done = 0;
  for await (const e of stream) {
    if (e.type === "response.output_text.delta") text += e.delta;
    if (e.type === "response.completed") done++;
  }
  assert.equal(text, answer); assert.equal(done, 1); assert.equal((await stream.finalResponse()).output_text, answer);
  assert.equal((await client.chat.completions.create(c)).choices[0].message.content, answer);
  let chunks = "", end = [];
  for await (const f of await client.chat.completions.create({ ...c, stream: true })) {
    chunks += f.choices[0].delta.content ?? "";
    if (f.choices[0].finish_reason != null) end.push(f.choices[0].finish_reason);
  }
  assert.equal(chunks, answer); assert.deepEqual(end, ["stop"]);
  process.stdout.write(JSON.stringify({SDK:version,cases:6}));
}
run().catch(e => { console.error(e.name, e.status ?? "", e.code ?? "", e.message?.slice(0, 250)); process.exitCode = 1; });
