// Run inside the owner's private Site checkout. No deployment or cloud access.
import { copyFile, mkdir, readFile } from "node:fs/promises";

const root = new URL("../", import.meta.url);
const manifest = new URL(".openai/hosting.json", root);
const config = JSON.parse(await readFile(manifest, "utf8"));
if (
  !config.project_id ||
  config.project_id === "REPLACE_WITH_YOUR_SITE_ID" ||
  config.d1 !== "DB" ||
  !config.capabilities?.includes("mcp") ||
  config.static
) {
  throw new Error("Configure the private Site first. See docs/SETUP.md.");
}
const worker = new URL("worker/index.js", root);
if (typeof (await import(worker)).default?.fetch !== "function") {
  throw new TypeError("Worker must export default.fetch");
}
await mkdir(new URL("dist/server/", root), { recursive: true });
await mkdir(new URL("dist/.openai/", root), { recursive: true });
await copyFile(worker, new URL("dist/server/index.js", root));
await copyFile(manifest, new URL("dist/.openai/hosting.json", root));
console.log("Private Site worker built. Database migrations live under drizzle/.");
