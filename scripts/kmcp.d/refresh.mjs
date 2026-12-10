// Preloaded with `node --import` by `kmcp serve`, next to noopen.mjs.
//
// Makes `kmcp _exchange` the only thing on this Mac that redeems a refresh
// token. Dozens of mcp-remote processes (every session of every harness) share
// one tokens.json per server; vendors that rotate refresh tokens accept each one
// once, so two processes redeeming together cost the sign-in. mcp-remote's own
// lease is a file with a wall-clock age, which a lid-closed Mac outlives.
//
// mcp-remote sends refreshes through two fetches: the global one (proactive
// refresh) and the one it imports from undici (the SDK's refresh after a 401).
// Both are wrapped here. A refresh_token grant is handed to `kmcp _exchange`
// over stdin; it takes a kernel lock, re-reads tokens.json, and either answers
// with the token a sibling already saved or redeems the newest refresh token on
// disk and saves the result before letting go. Every other request passes
// through untouched. If the broker cannot answer, the request fails like a
// network error, which mcp-remote never treats as a refused token.
import { spawn } from "node:child_process";
import { appendFileSync } from "node:fs";
import * as nodeModule from "node:module";

const BROKER = (() => {
  try {
    const cmd = JSON.parse(process.env.KMCP_BROKER_CMD || "null");
    return Array.isArray(cmd) && cmd.length > 0 ? cmd : null;
  } catch {
    return null;
  }
})();
const BROKER_TIMEOUT_MS = 120_000;

// Same test as mcp-remote's tokenRequestParams(): a form-encoded POST. A JSON
// MCP call that merely mentions grant_type=refresh_token never matches.
function refreshBody(init) {
  if (!init || String(init.method || "GET").toUpperCase() !== "POST") return undefined;
  let params;
  if (init.body instanceof URLSearchParams) params = init.body;
  else if (
    typeof init.body === "string" &&
    new Headers(init.headers).get("Content-Type")?.startsWith("application/x-www-form-urlencoded")
  )
    params = new URLSearchParams(init.body);
  else return undefined;
  return params.get("grant_type") === "refresh_token" && params.get("refresh_token") ? params.toString() : undefined;
}

function requestUrl(input) {
  if (typeof input === "string") return input;
  if (input instanceof URL) return input.href;
  return input?.url;
}

function runBroker(request) {
  return new Promise((resolve, reject) => {
    const child = spawn(BROKER[0], BROKER.slice(1), { stdio: ["pipe", "pipe", "inherit"] });
    const chunks = [];
    const timer = setTimeout(() => child.kill("SIGKILL"), BROKER_TIMEOUT_MS);
    child.stdout.on("data", (c) => chunks.push(c));
    child.on("error", (err) => {
      clearTimeout(timer);
      reject(new TypeError(`fetch failed: kmcp refresh broker did not start (${err.code || err.message})`));
    });
    child.on("close", (code) => {
      clearTimeout(timer);
      if (code !== 0) {
        reject(new TypeError(`fetch failed: kmcp refresh broker exited with ${code}`));
        return;
      }
      try {
        resolve(JSON.parse(Buffer.concat(chunks).toString("utf8")));
      } catch {
        reject(new TypeError("fetch failed: kmcp refresh broker returned no answer"));
      }
    });
    child.stdin.on("error", () => {});
    child.stdin.end(JSON.stringify(request));
  });
}

export function wrapFetch(realFetch) {
  if (typeof realFetch !== "function" || realFetch.__kmcpWrapped) return realFetch;
  const wrapped = async function kmcpFetch(input, init) {
    const body = BROKER ? refreshBody(init) : undefined;
    if (body === undefined) return realFetch(input, init);
    const headers = {};
    new Headers(init.headers).forEach((value, key) => {
      headers[key] = value;
    });
    const answer = await runBroker({ url: requestUrl(input), headers, body });
    return new Response(answer.body, { status: answer.status, headers: answer.headers });
  };
  wrapped.__kmcpWrapped = true;
  return wrapped;
}

globalThis.fetch = wrapFetch(globalThis.fetch);

// The SDK announces every token or client it discards, and every refresh it
// gives up on, with an "[mcp-sdk] ..." warning on stderr, which only the harness sees. Copy those lines to the kmcp
// event log so a lost sign-in leaves a trace; they carry error codes and
// descriptions, never token values.
const EVENT_LOG = process.env.KMCP_EVENT_LOG;
const SDK_CREDENTIAL_LOSS = /^\[mcp-sdk\] (OAuth .*invalidating|Could not refresh)/;
if (EVENT_LOG) {
  const warn = console.warn.bind(console);
  console.warn = (...args) => {
    if (typeof args[0] === "string" && SDK_CREDENTIAL_LOSS.test(args[0])) {
      const line = args[0].replace(/\s+/g, " ").slice(0, 400);
      try {
        appendFileSync(
          EVENT_LOG,
          `${new Date().toISOString()} ${process.env.KMCP_SERVER_NAME || "?"} pid=${process.pid} sdk ${line}\n`,
        );
      } catch {}
    }
    warn(...args);
  };
}

const SELF_URL = import.meta.url;

function undiciShim(realUrl) {
  const real = JSON.stringify(realUrl);
  const self = JSON.stringify(SELF_URL);
  const source =
    `import * as real from ${real};\n` +
    `import { wrapFetch } from ${self};\n` +
    `export * from ${real};\n` +
    `export const fetch = wrapFetch(real.fetch);\n` +
    `export default real.default;\n`;
  return "data:text/javascript," + encodeURIComponent(source);
}

function resolve(specifier, context, nextResolve) {
  if (specifier === "undici" && BROKER) {
    const real = nextResolve(specifier, context);
    return { url: undiciShim(real.url), format: "module", shortCircuit: true };
  }
  return nextResolve(specifier, context);
}

if (typeof nodeModule.registerHooks === "function") {
  nodeModule.registerHooks({ resolve });
} else {
  process.stderr.write("kmcp: this Node.js has no module.registerHooks (needs Node >= 22.15); refusing to start.\n");
  process.exit(3);
}
