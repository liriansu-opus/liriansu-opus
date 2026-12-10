// Preloaded with `node --import` by kmcp in background (stdio) mode.
//
// mcp-remote opens the OAuth sign-in page through the `open` package. This hook
// resolves `open` to a stub, so a background MCP session can never launch a
// browser: when a fresh sign-in is needed it prints the login command and exits.
// Interactive `kmcp login` does not load this file.
import * as nodeModule from "node:module";

const STUB_SOURCE = `
import { appendFileSync } from "node:fs";
function blocked() {
  const hint = process.env.KMCP_LOGIN_HINT || "kmcp login <name>";
  if (process.env.KMCP_EVENT_LOG) {
    try {
      appendFileSync(
        process.env.KMCP_EVENT_LOG,
        new Date().toISOString() + " " + (process.env.KMCP_SERVER_NAME || "?") + " pid=" + process.pid +
          " needs-sign-in exiting\\n",
      );
    } catch {}
  }
  process.stderr.write(
    "\\nkmcp: this MCP server needs a fresh OAuth sign-in. " +
      "Background sessions never open a browser, so this server is stopping.\\n" +
      "Sign in once in a terminal: " + hint + "\\n",
  );
  process.exit(3);
}
export default async function open() { blocked(); }
export async function openApp() { blocked(); }
export const apps = {};
`;
const STUB_URL = "data:text/javascript," + encodeURIComponent(STUB_SOURCE);

function resolve(specifier, context, nextResolve) {
  if (specifier === "open") {
    return { url: STUB_URL, format: "module", shortCircuit: true };
  }
  return nextResolve(specifier, context);
}

if (typeof nodeModule.registerHooks === "function") {
  nodeModule.registerHooks({ resolve });
} else {
  // Fail closed: without the hook the bundled opener could reach a browser.
  process.stderr.write(
    "kmcp: this Node.js has no module.registerHooks (needs Node >= 22.15); " +
      "refusing to start mcp-remote without the browser guard.\n",
  );
  process.exit(3);
}
