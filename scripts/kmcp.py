#!/usr/bin/env python3
"""kmcp: one browser sign-in per MCP server, shared by every coding agent on this Mac.

Every agent runs the same pinned `mcp-remote` against one shared token
directory, so each OAuth MCP server needs a single sign-in for all harnesses
and accounts. A server may set auth.config_dir to keep its own token directory,
which two servers on the same URL (two projects of one vendor) need, because
mcp-remote names token files by URL only. Companion to `ksecret`, which holds
the static API keys.

`km` is a symlink to this script; bare `km` (or `kmcp`) runs `status`, and
`km <name> ...` runs `status <name> ...`.

Commands:
  login <name> | login <url> <callback_port>
      Interactive browser sign-in for a human at a terminal. Exits by itself
      once connected and records the sign-in time. New sessions pick it up
      with no sync, because oauth servers stay in every harness config.
  status [name ...]
      One space-aligned row per configured MCP server: auth mode, state, when
      it was signed in, when its access token next renews, and the command that
      fixes it when not ready (`?` until the next `kmcp login` records the
      time). Never prints token or key values. The access
      token renews by itself; a new sign-in is needed only when the vendor
      revokes the refresh token, whose lifetime no local file records.
  sync [args ...]
      Runs `sync-mcp-config --apply`; with args, passes them through instead
      (`kmcp sync --check`, `kmcp sync --dry-run`).
  serve <url> <callback_port> --name NAME [--config-dir DIR] [--mcp-remote BIN] [--node NODE]
      stdio MCP entry for coding agents. Never opens a browser:
        1. Before start: refuses to launch unless the shared directory already
           holds usable tokens for <url>, and prints `kmcp login <name>`.
        2. At runtime: preloads a Node hook that replaces mcp-remote's browser
           opener, and shadows `open` on PATH, so a dead refresh token makes the
           process print the login command and exit rather than open a page.
        3. Refuses any mcp-remote release other than the pinned one.
      Also preloads refresh.mjs, which routes every refresh_token grant through
      `kmcp _exchange`: one redemption at a time per server, host-wide, always
      of the newest refresh token on disk. See exchange().
  log [name ...]
      Tail of ~/.cache/kmcp/events.log: sign-ins, refreshes, refusals, and the
      SDK's own "discarding tokens" warnings. Never holds token values.
"""

from __future__ import annotations

import argparse
import contextlib
import fcntl
import importlib.util
import json
import os
import shutil
import subprocess
import sys
import time
from collections.abc import Callable, Iterator
from datetime import datetime
from pathlib import Path
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.parse import parse_qsl, urlencode, urlsplit
from urllib.request import Request, urlopen

SCRIPT_DIR = Path(__file__).resolve().parent
HELPER_PATH = SCRIPT_DIR / "mcp-headers-helper.py"
SYNC_PATH = SCRIPT_DIR / "sync-mcp-config.py"
GUARD_DIR = SCRIPT_DIR / "kmcp.d"
NOOPEN_HOOK = GUARD_DIR / "noopen.mjs"
REFRESH_HOOK = GUARD_DIR / "refresh.mjs"
NO_BROWSER_BIN = GUARD_DIR / "bin"
DEFAULT_MCP_REMOTE = "~/.local/share/mcp-remote/node_modules/.bin/mcp-remote"
# The hash rule and the browser guard were verified against this release.
VALIDATED_MCP_REMOTE_VERSION = "0.18.0"
EXIT_NOT_READY = 1
EXIT_SETUP_ERROR = 2
EXIT_NOT_SIGNED_IN = 3
KEYCHAIN_AUTH_TYPES = ("keychain_headers", "bearer", "basic")
EXIT_BROKER_FAILED = 4
# kmcp's own files live in <config_dir>/kmcp/, beside (not inside) mcp-remote's
# store: sign-in times by server URL, and one lock file per server.
STATE_SUBDIR = "kmcp"
LOGINS_FILE = "logins.json"
DEFAULT_EVENT_LOG = "~/.cache/kmcp/events.log"
# The log is append-only; past this size it is cut back to its newest lines.
EVENT_LOG_MAX_BYTES = 1_000_000
EVENT_LOG_KEEP_LINES = 3000
# Event log entries that end a refresh attempt, and how `status` labels them.
REFRESH_OUTCOMES = {
    "refreshed": "ok",
    "refresh-shared": "ok",
    "refresh-refused": "refused",
    "refresh-failed": "failed",
    "refresh-skipped": "failed",
}
# How long a refresh waits for the one in flight. Covers a slow token endpoint,
# not a sleeping Mac: a kernel lock stays held across sleep and dies with its owner.
REFRESH_LOCK_WAIT_S = 90
TOKEN_ENDPOINT_TIMEOUT_S = 30
# Same margin mcp-remote uses before it treats an access token as expired.
ACCESS_EXPIRY_MARGIN_S = 60
# Request headers the broker forwards to the token endpoint; transport-level
# ones (length, encoding, connection) are urllib's to set.
FORWARDED_HEADERS = ("accept", "authorization", "content-type", "dpop", "user-agent")
# Some token endpoints sit behind WAFs that turn away urllib's default agent.
BROKER_USER_AGENT = "kmcp-refresh-broker (mcp-remote 0.18.0)"

USAGE = """\
kmcp - one sign-in per MCP server, shared by every coding agent on this Mac
(`km` is the same command; bare `km` runs `km status`, `km linear` = `km status linear`)

Usage:
  kmcp login <name>
      Sign in once in a browser, e.g. `kmcp login linear`. Exits by itself.
  kmcp login <url> <callback_port>
      Same, for a server that is not in the private MCP config.

  kmcp status [name ...]
      One row per server: state, when it was signed in, when its access token
      renews, and the fix for each one that is not ready. Access tokens renew by
      themselves; a new sign-in is needed only when the vendor revokes the
      refresh token, which no local file can predict. Never prints secrets.

  kmcp sync [args ...]
      Push the config to every agent (runs `sync-mcp-config --apply`).
      With args they pass straight through: `kmcp sync --check`, `kmcp sync --dry-run`.

  kmcp log [name ...] [-n 30]
      Recent sign-in and token refresh events from every agent on this Mac.

  kmcp serve <url> <callback_port> --name <name> [...]
      stdio MCP entry that agents launch. Never opens a browser, and hands every
      token refresh to one host-wide broker so agents never race each other.

Typical flow: km login linear, then `km` to check
"""


def _load_module(path: Path, module_name: str) -> Any:
    spec = importlib.util.spec_from_file_location(module_name, path)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"Unable to load module: {path}")
    mod = importlib.util.module_from_spec(spec)
    sys.modules[module_name] = mod  # dataclasses resolve their module through sys.modules
    spec.loader.exec_module(mod)
    return mod


def _load_helper_module() -> Any:
    return _load_module(HELPER_PATH, "mcp_headers_helper")


def _err(msg: str) -> None:
    sys.stderr.write(f"kmcp: {msg}\n")
    sys.stderr.flush()


def login_hint(name: str | None, url: str, port: int, *, prog: str = "kmcp") -> str:
    if name:
        return f"{prog} login {name}"
    return f"{prog} login {url} {port}"


# ---------------------------------------------------------------- serve


def resolve_node(explicit: str | None) -> str | None:
    """Configured node if it still exists (e.g. after a version upgrade), else PATH lookup."""
    for candidate in (explicit, os.environ.get("KMCP_NODE")):
        if candidate:
            path = os.path.expanduser(candidate)
            if os.access(path, os.X_OK):
                return path
    return shutil.which("node")


def resolve_entry(bin_path: str, *, client: bool = False) -> Path | None:
    """Return the JS entry behind the pinned mcp-remote bin (proxy or sibling client)."""
    raw = Path(os.path.expanduser(bin_path))
    if client:
        raw = raw.with_name("mcp-remote-client")
    try:
        entry = raw.resolve(strict=True)
    except OSError:
        return None
    return entry if entry.is_file() else None


def installed_version(entry: Path) -> str | None:
    """Version of the mcp-remote package that owns <entry> (dist/<file>.js)."""
    try:
        data = json.loads((entry.parent.parent / "package.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    version = data.get("version") if isinstance(data, dict) else None
    return version if isinstance(version, str) else None


def build_serve_command(
    *,
    node: str,
    entry: Path,
    url: str,
    port: int,
) -> list[str]:
    # Only <url> and <port> are passed: any --header/--resource style flag would
    # change mcp-remote's server hash and orphan the shared tokens.
    return [node, "--import", NOOPEN_HOOK.as_uri(), "--import", REFRESH_HOOK.as_uri(), str(entry), url, str(port)]


def broker_command(*, url: str, config_dir: str, name: str) -> list[str]:
    """argv refresh.mjs runs for every refresh_token grant: this script's `_exchange`."""
    script = str(Path(__file__).resolve())
    return [sys.executable, script, "_exchange", "--url", url, "--config-dir", config_dir, "--name", name]


def build_serve_env(
    base: dict[str, str], *, config_dir: str, hint: str, url: str = "", name: str = ""
) -> dict[str, str]:
    env = dict(base)
    env["MCP_REMOTE_CONFIG_DIR"] = config_dir
    env["KMCP_LOGIN_HINT"] = hint
    env["KMCP_SERVER_NAME"] = name or url
    env["KMCP_EVENT_LOG"] = str(event_log_path())
    env["KMCP_BROKER_CMD"] = json.dumps(broker_command(url=url, config_dir=config_dir, name=name or url))
    env["PATH"] = os.pathsep.join([str(NO_BROWSER_BIN), env.get("PATH", "")])
    env.pop("BROWSER", None)
    return env


def cmd_serve(args: argparse.Namespace) -> int:
    helper = _load_helper_module()
    url: str = args.url
    port: int = args.callback_port
    hint = login_hint(args.name, url, port)
    config_dir = os.path.expanduser(
        args.config_dir or os.environ.get("MCP_REMOTE_CONFIG_DIR") or helper.DEFAULT_OAUTH_BRIDGE_DIR
    )

    # Guard 1: never start mcp-remote without usable tokens.
    usable, reason = helper.oauth_tokens_status(helper.oauth_tokens_path(url, config_dir))
    if not usable:
        label = args.name or url
        _err(
            f"{label} is not signed in ({reason}). Not starting, and never opening a browser "
            f"from a background session.\nSign in once in a terminal: {hint}"
        )
        return EXIT_NOT_SIGNED_IN

    if not all(p.is_file() for p in (NOOPEN_HOOK, REFRESH_HOOK, NO_BROWSER_BIN / "open")):
        _err(f"browser guard or refresh hook files missing under {GUARD_DIR}; refusing to start.")
        return EXIT_SETUP_ERROR
    entry = resolve_entry(args.mcp_remote or os.environ.get("MCP_REMOTE_BIN") or DEFAULT_MCP_REMOTE)
    if entry is None:
        _err("pinned mcp-remote install not found; reinstall it or pass --mcp-remote.")
        return EXIT_SETUP_ERROR
    expected = args.expect_version or VALIDATED_MCP_REMOTE_VERSION
    found = installed_version(entry)
    if found != expected:
        _err(
            f"mcp-remote {found or 'unknown'} is installed but {expected} is pinned; the token hash rule and "
            "browser guard are only verified for the pinned release. Reinstall the pinned version."
        )
        return EXIT_SETUP_ERROR
    node = resolve_node(args.node)
    if node is None:
        _err("node executable not found; set oauth_bridge.node in the private config or KMCP_NODE.")
        return EXIT_SETUP_ERROR

    # Guard 2 lives in the preloaded hooks and the PATH shim; exec hands stdio straight to node.
    argv = build_serve_command(node=node, entry=entry, url=url, port=port)
    env = build_serve_env(dict(os.environ), config_dir=config_dir, hint=hint, url=url, name=args.name or "")
    os.execve(node, argv, env)
    return EXIT_SETUP_ERROR  # unreachable


# ---------------------------------------------------------------- refresh broker


class BrokerError(RuntimeError):
    """The broker could not answer; the caller sees a network-style failure, never a refusal."""


def event_log_path() -> Path:
    return Path(os.path.expanduser(os.environ.get("KMCP_EVENT_LOG") or DEFAULT_EVENT_LOG))


def log_event(server: str, event: str, **fields: Any) -> None:
    """Append one line to the event log. Callers pass codes and counts only, never token values."""
    extra = "".join(f" {k}={v}" for k, v in fields.items() if v is not None)
    stamp = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    path = event_log_path()
    try:
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        with path.open("a", encoding="utf-8") as fh:
            fh.write(f"{stamp} {server} pid={os.getppid()} {event}{extra}\n")
        if path.stat().st_size > EVENT_LOG_MAX_BYTES:
            keep = path.read_text(encoding="utf-8").splitlines(keepends=True)[-EVENT_LOG_KEEP_LINES:]
            tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
            tmp.write_text("".join(keep), encoding="utf-8")
            os.replace(tmp, path)
    except OSError:
        pass


def last_refresh_outcomes(path: Path | None = None) -> dict[str, tuple[str, float]]:
    """Newest refresh outcome per server from the event log: {name: (label, epoch seconds)}."""
    try:
        lines = (path or event_log_path()).read_text(encoding="utf-8").splitlines()
    except OSError:
        return {}
    out: dict[str, tuple[str, float]] = {}
    for line in lines:
        parts = line.split()
        if len(parts) < 4 or parts[3] not in REFRESH_OUTCOMES:
            continue
        try:
            when = datetime.fromisoformat(parts[0].replace("Z", "+00:00")).timestamp()
        except ValueError:
            continue
        out[parts[1]] = (REFRESH_OUTCOMES[parts[3]], when)
    return out


def state_dir(config_dir: str | Path) -> Path:
    return Path(os.path.expanduser(str(config_dir))) / STATE_SUBDIR


@contextlib.contextmanager
def refresh_lock(config_dir: str | Path, url: str, *, wait_s: float = REFRESH_LOCK_WAIT_S) -> Iterator[None]:
    """Host-wide lock for one server's tokens: flock, so it is released when its holder dies."""
    helper = _load_helper_module()
    directory = state_dir(config_dir)
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    fd = os.open(directory / f"{helper.mcp_remote_server_hash(url)}.lock", os.O_RDWR | os.O_CREAT, 0o600)
    try:
        deadline = time.monotonic() + wait_s
        while True:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.monotonic() >= deadline:
                    raise BrokerError("timed out waiting for the refresh in flight") from None
                time.sleep(0.1)
        yield
    finally:
        os.close(fd)


def read_token_file(path: Path) -> dict[str, Any] | None:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def write_token_file(path: Path, data: dict[str, Any]) -> None:
    """Atomic replace, 0600, the same way mcp-remote writes it."""
    tmp = path.with_name(f".{path.name}.kmcp-{os.getpid()}.tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        json.dump(data, fh, indent=2)
    os.replace(tmp, path)


def _access_live(stored: dict[str, Any], now: float) -> bool:
    expires_at = stored.get("expires_at")
    if not isinstance(expires_at, int | float) or isinstance(expires_at, bool):
        return False
    return now < expires_at / 1000 - ACCESS_EXPIRY_MARGIN_S


def stored_answer(stored: dict[str, Any], now: float) -> dict[str, Any]:
    """A token endpoint response carrying the token already on disk."""
    body = {k: stored[k] for k in ("access_token", "token_type", "refresh_token", "scope", "id_token") if k in stored}
    body["expires_in"] = max(1, int(stored["expires_at"] / 1000 - now))
    return {"status": 200, "headers": {"content-type": "application/json"}, "body": json.dumps(body)}


def send_token_request(url: str, headers: dict[str, str], body: str) -> tuple[int, str, str]:
    """POST to the token endpoint. Returns (status, content type, body); raises BrokerError on transport failure."""
    req = Request(url, data=body.encode("utf-8"), headers=headers, method="POST")
    try:
        with urlopen(req, timeout=TOKEN_ENDPOINT_TIMEOUT_S) as resp:  # noqa: S310 - URL comes from mcp-remote
            return resp.status, resp.headers.get("content-type", ""), resp.read().decode("utf-8", "replace")
    except HTTPError as exc:
        return exc.code, exc.headers.get("content-type", ""), exc.read().decode("utf-8", "replace")
    except (URLError, OSError) as exc:
        raise BrokerError(f"token endpoint unreachable ({type(exc).__name__})") from exc


def exchange(
    request: dict[str, Any],
    *,
    url: str,
    config_dir: str,
    name: str,
    send: Callable[[str, dict[str, str], str], tuple[int, str, str]] = send_token_request,
    clock: Callable[[], float] = time.time,
) -> dict[str, Any]:
    """Answer one refresh_token grant for <url>, holding the host-wide lock throughout.

    Under the lock the tokens file is read again. If a sibling has already
    replaced the refresh token this caller holds, its still-live token is the
    answer and nothing is sent. Otherwise the request goes out redeeming the
    newest refresh token on disk, never the caller's copy (replaying an old one
    can make the vendor revoke the whole grant), and a successful result is saved
    before the lock is released.
    """
    helper = _load_helper_module()
    tokens_path = helper.oauth_tokens_path(url, config_dir)
    params = parse_qsl(str(request.get("body") or ""), keep_blank_values=True)
    form = dict(params)
    if form.get("grant_type") != "refresh_token" or not form.get("refresh_token"):
        raise BrokerError("not a refresh_token grant")
    requested = form["refresh_token"]
    endpoint = request.get("url")
    if not isinstance(endpoint, str) or not endpoint.startswith(("https://", "http://127.0.0.1", "http://localhost")):
        raise BrokerError("refresh request without a usable token endpoint")
    with refresh_lock(config_dir, url):
        stored = read_token_file(tokens_path)
        newest = (stored or {}).get("refresh_token")
        if not isinstance(newest, str) or not newest:
            log_event(name, "refresh-skipped", reason="no-refresh-token-on-disk")
            raise BrokerError("no refresh token on disk; sign in again")
        now = clock()
        if newest != requested and _access_live(stored, now):
            log_event(name, "refresh-shared", detail="sibling-already-refreshed")
            return stored_answer(stored, now)
        sent = [(k, newest if k == "refresh_token" else v) for k, v in params]
        headers = {k: v for k, v in (request.get("headers") or {}).items() if k.lower() in FORWARDED_HEADERS}
        if not any(k.lower() == "content-type" for k in headers):
            headers["Content-Type"] = "application/x-www-form-urlencoded"
        if not any(k.lower() == "user-agent" for k in headers):
            headers["User-Agent"] = BROKER_USER_AGENT
        status, ctype, text = send(endpoint, headers, urlencode(sent))
        where = urlsplit(endpoint)
        endpoint_label = f"{where.netloc}{where.path}"
        try:
            issued = json.loads(text)
        except ValueError:
            issued = None
        if 200 <= status < 300 and isinstance(issued, dict) and isinstance(issued.get("access_token"), str):
            saved = dict(issued)
            saved["refresh_token"] = issued.get("refresh_token") or newest
            expires_in = issued.get("expires_in")
            if isinstance(expires_in, int | float) and not isinstance(expires_in, bool):
                saved["expires_at"] = int((clock() + expires_in) * 1000)
            for key in ("requested_scope", "issuer"):
                if key in stored and key not in saved:
                    saved[key] = stored[key]
            write_token_file(tokens_path, saved)
            log_event(
                name,
                "refreshed",
                expires_in=expires_in,
                rotated="yes" if saved["refresh_token"] != newest else "no",
                caller_stale="yes" if requested != newest else None,
                endpoint=endpoint_label,
            )
        else:
            code = issued.get("error") if isinstance(issued, dict) else None
            error = code if isinstance(code, str) else None
            log_event(name, "refresh-refused", status=status, error=error, endpoint=endpoint_label)
        return {"status": status, "headers": {"content-type": ctype or "application/json"}, "body": text}


def cmd_exchange(args: argparse.Namespace) -> int:
    """Internal: refresh.mjs pipes one token request in on stdin and reads the response JSON from stdout."""
    try:
        request = json.loads(sys.stdin.read() or "{}")
        if not isinstance(request, dict):
            raise BrokerError("malformed request")
        answer = exchange(request, url=args.url, config_dir=os.path.expanduser(args.config_dir), name=args.name)
    except (BrokerError, ValueError, OSError) as exc:
        log_event(args.name, "refresh-failed", reason=type(exc).__name__)
        _err(f"{args.name}: refresh broker: {exc}")
        return EXIT_BROKER_FAILED
    sys.stdout.write(json.dumps(answer))
    sys.stdout.flush()
    return 0


def cmd_log(args: argparse.Namespace) -> int:
    path = event_log_path()
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except OSError:
        print(f"No events yet ({path}).")
        return 0
    if args.names:
        lines = [ln for ln in lines if len(ln.split()) > 1 and ln.split()[1] in args.names]
    for line in lines[-args.lines :]:
        print(line)
    return 0


# ---------------------------------------------------------------- login


def _oauth_server_names(config: dict[str, Any]) -> list[str]:
    servers = config.get("servers") or {}
    return sorted(n for n, s in servers.items() if (s.get("auth") or {}).get("type") == "oauth_bridge")


def _login_target(args: argparse.Namespace, helper: Any, config: dict[str, Any]) -> tuple[str | None, str, int]:
    if len(args.target) == 1:
        name = args.target[0]
        srv = (config.get("servers") or {}).get(name)
        auth_type = ((srv or {}).get("auth") or {}).get("type")
        if srv is not None and auth_type in KEYCHAIN_AUTH_TYPES:
            keys = ", ".join(helper.required_keys_for_server(srv))
            raise helper.HelperError(
                f"{name} uses static Keychain keys, not OAuth. Store them with `ksecret set <KEY>` ({keys}), "
                "then run `kmcp sync`."
            )
        url, port = helper.oauth_bridge_server(name, config)
        return name, url, port
    if len(args.target) == 2:
        url, raw_port = args.target
        try:
            port = int(raw_port)
        except ValueError as exc:
            raise helper.HelperError(f"callback port must be a number, got {raw_port!r}") from exc
        return None, url, port
    raise helper.HelperError("usage: kmcp login <name> | kmcp login <url> <callback_port>")


def cmd_login(args: argparse.Namespace) -> int:
    helper = _load_helper_module()
    try:
        config = helper.load_private_config(args.config)
        if not args.target:
            names = _oauth_server_names(config)
            _err(f"which server? OAuth servers in the config: {', '.join(names) or '(none)'}")
            _err("usage: kmcp login <name> | kmcp login <url> <callback_port>")
            return EXIT_SETUP_ERROR
        name, url, port = _login_target(args, helper, config)
        settings = helper.oauth_bridge_settings(config)
    except helper.HelperError as exc:
        _err(str(exc))
        return EXIT_SETUP_ERROR

    bin_path = settings.get("command") or DEFAULT_MCP_REMOTE
    entry = resolve_entry(bin_path, client=True)
    node = resolve_node(settings.get("node"))
    if entry is None or node is None:
        _err("pinned mcp-remote install or node not found; see oauth_bridge in the private config.")
        return EXIT_SETUP_ERROR

    try:
        config_dir = helper.oauth_bridge_config_dir(name, config) if name else settings["config_dir"]
    except helper.HelperError as exc:
        _err(str(exc))
        return EXIT_SETUP_ERROR
    Path(config_dir).mkdir(mode=0o700, parents=True, exist_ok=True)
    label = name or url
    print(f"Signing in to {label} ({url}).")
    note = ((config.get("servers") or {}).get(name) or {}).get("login_note") if name else None
    if isinstance(note, str) and note.strip():
        print(f"Note: {note.strip()}")
    print("A browser tab opens for the OAuth consent. Approve it; this command exits by itself once connected.")
    print("Press Ctrl-C to cancel.\n", flush=True)
    env = dict(os.environ)
    env["MCP_REMOTE_CONFIG_DIR"] = config_dir
    try:
        rc = subprocess.run([node, str(entry), url, str(port)], env=env, check=False).returncode
    except KeyboardInterrupt:
        rc = 130

    usable, reason = helper.oauth_tokens_status(helper.oauth_tokens_path(url, config_dir))
    if usable:
        record_login(config_dir, url)
        log_event(name or url, "signed-in")
        print(f"\n{label}: signed in. Shared tokens are in {config_dir}.")
        print("New agent sessions pick it up; already running ones reconnect on their next start.")
        print("Only if you just added this server to the config: run `km sync`.")
        return 0
    _err(f"{label}: sign-in did not finish ({reason}); mcp-remote exited with {rc}.")
    return rc or 1


# ---------------------------------------------------------------- status


def record_login(config_dir: str, url: str, *, now: float | None = None) -> None:
    """Note when <url> was signed in, for `status`. Best effort: a failure only loses the display."""
    path = state_dir(config_dir) / LOGINS_FILE
    try:
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        data = json.loads(path.read_text(encoding="utf-8")) if path.is_file() else {}
        if not isinstance(data, dict):
            data = {}
        data[url] = int(time.time() if now is None else now)
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps(data, indent=2, sort_keys=True) + "\n", encoding="utf-8")
        os.chmod(tmp, 0o600)
        tmp.replace(path)
    except (OSError, ValueError) as exc:
        _err(f"could not record the sign-in time ({type(exc).__name__}); status will estimate it.")


def signed_in_at(config_dir: str, url: str) -> float | None:
    """Epoch seconds of the last `kmcp login` to <url>, or None when none was recorded.

    No mcp-remote file can stand in: the tokens file changes on every refresh,
    and the client registration file survives later sign-ins.
    """
    try:
        recorded = json.loads((state_dir(config_dir) / LOGINS_FILE).read_text(encoding="utf-8")).get(url)
    except (OSError, ValueError, AttributeError):
        return None
    if isinstance(recorded, int | float) and not isinstance(recorded, bool):
        return float(recorded)
    return None


def access_expires_at(tokens_path: Path) -> tuple[float | None, bool]:
    """(epoch seconds the access token expires, has refresh_token). Reads no token values out."""
    try:
        data = json.loads(tokens_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None, False
    if not isinstance(data, dict):
        return None, False
    refresh = data.get("refresh_token")
    has_refresh = isinstance(refresh, str) and bool(refresh.strip())
    expires_at = data.get("expires_at")
    if isinstance(expires_at, int | float) and not isinstance(expires_at, bool):
        return expires_at / 1000, has_refresh
    return None, has_refresh


def human_span(seconds: float) -> str:
    """Compact duration: 45s -> 1m, 5400 -> 1h, 3 days -> 3d."""
    seconds = max(0, int(seconds))
    if seconds < 3600:
        return f"{max(1, seconds // 60)}m"
    if seconds < 2 * 86400:
        return f"{seconds // 3600}h"
    return f"{seconds // 86400}d"


def server_status(
    name: str,
    config: dict[str, Any],
    helper: Any,
    *,
    has_fn: Any = None,
    now: float | None = None,
    refreshes: dict[str, tuple[str, float]] | None = None,
) -> dict[str, Any]:
    """One status row. Holds key names and timestamps only, never values."""
    now = time.time() if now is None else now
    srv = (config.get("servers") or {})[name]
    auth_cfg = srv.get("auth") or {}
    auth_type = auth_cfg.get("type", "none")
    profile = srv.get("profile", "always")
    notes = [] if profile == "always" else [profile]
    row: dict[str, Any] = {"name": name, "signed_in": "-", "access": "-", "last_refresh": "-", "fix": None}

    if auth_type == "oauth_bridge":
        url, port = helper.oauth_bridge_server(name, config)
        config_dir = helper.oauth_bridge_config_dir(name, config)
        tokens_path = helper.oauth_tokens_path(url, config_dir)
        usable, reason = helper.oauth_tokens_status(tokens_path)
        row.update(auth="oauth", ready=usable, state="ready" if usable else "needs login")
        when = signed_in_at(config_dir, url)
        if refreshes and name in refreshes:
            label, at = refreshes[name]
            row["last_refresh"] = f"{label} {human_span(now - at)} ago"
        if usable:
            row["signed_in"] = "?" if when is None else f"{human_span(now - when)} ago"
        if usable:
            expires, has_refresh = access_expires_at(tokens_path)
            if expires is None:
                row["access"] = "no expiry"
            elif expires > now:
                row["access"] = f"renews in {human_span(expires - now)}"
            else:
                row["access"] = "renews on next use" if has_refresh else "expired"
        else:
            row["fix"] = login_hint(name, url, port, prog="km")
            notes.insert(0, reason)
        if auth_cfg.get("config_dir"):
            notes.append("own token dir")
    elif auth_type in KEYCHAIN_AUTH_TYPES:
        ready, missing = helper.check_server_ready(name, config, has_fn=has_fn)
        keys = helper.required_keys_for_server(srv)
        row.update(auth="key", ready=ready, state="ready" if ready else "missing key")
        if ready:
            row["access"] = "static key" if len(keys) == 1 else f"{len(keys)} static keys"
        else:
            row["fix"] = " && ".join(f"ksecret set {k}" for k in missing)
    else:
        transport = srv.get("transport", "http")
        row.update(auth="none", ready=True, state="ready")
        notes.insert(0, transport)
    if row["fix"]:
        notes.insert(0, row["fix"])
    row["note"] = ", ".join(notes)
    return row


def sync_drift(config: dict[str, Any], *, has_fn: Any = None) -> tuple[int, int]:
    """(drifted, total) harness targets, computed read-only from the sync plan."""
    sync = _load_module(SYNC_PATH, "sync_mcp_config")
    plan = sync.build_sync_plan(config, has_secret_fn=has_fn)
    dirty = sum(1 for c in plan.changes if c.changed)
    return dirty, len(plan.changes)


STATUS_COLUMNS = (
    ("SERVER", "name"),
    ("AUTH", "auth"),
    ("STATE", "state"),
    ("SIGNED IN", "signed_in"),
    ("ACCESS TOKEN", "access"),
    ("LAST REFRESH", "last_refresh"),
    ("NOTE", "note"),
)


def format_table(headers: list[str], rows: list[list[str]], *, gap: int = 2) -> list[str]:
    """Space-aligned table, the same shape as tabulate's "plain" format, without the dependency.

    kmcp is also the stdio entry every agent spawns under whatever python3 is
    first on PATH, so it imports nothing outside the standard library.
    """
    widths = [max(len(str(cell)) for cell in col) for col in zip(headers, *rows, strict=True)]
    sep = " " * gap
    return [sep.join(str(c).ljust(w) for c, w in zip(line, widths, strict=True)).rstrip() for line in [headers, *rows]]


def format_status(rows: list[dict[str, Any]]) -> list[str]:
    headers = [h for h, _ in STATUS_COLUMNS]
    return format_table(headers, [[r[k] for _, k in STATUS_COLUMNS] for r in rows])


def cmd_status(args: argparse.Namespace) -> int:
    helper = _load_helper_module()
    try:
        config = helper.load_private_config(args.config)
        servers = config.get("servers") or {}
        unknown = [n for n in args.names if n not in servers]
        if unknown:
            raise helper.HelperError(f"unknown server(s): {', '.join(unknown)}; known: {', '.join(sorted(servers))}")
        names = args.names or sorted(servers)
        refreshes = last_refresh_outcomes()
        rows = [server_status(n, config, helper, refreshes=refreshes) for n in names]
    except helper.HelperError as exc:
        _err(str(exc))
        return EXIT_SETUP_ERROR

    for line in format_status(rows):
        print(line)

    drifted = None
    if not args.no_sync_check:
        try:
            drifted, total = sync_drift(config)
        except Exception as exc:  # status must still render when a target file is unreadable
            print(f"\nAgent configs: could not check ({type(exc).__name__}).")
        else:
            state = "in sync" if drifted == 0 else f"{drifted} drifted"
            print(f"\nAgent configs: {total} targets, {state}.")

    fixes = [r["fix"] for r in rows if r["fix"]]
    # A sign-in needs no sync (oauth entries are always rendered); a new Keychain key does.
    if drifted or any(r["auth"] == "key" for r in rows if r["fix"]):
        fixes.append("km sync")
    if fixes:
        print("Next: " + " && ".join(fixes))
    return 0 if not fixes and not drifted else EXIT_NOT_READY


# ---------------------------------------------------------------- sync


def build_sync_argv(extra: list[str]) -> list[str]:
    """`kmcp sync` means apply; any args pass through to sync-mcp-config unchanged."""
    return [sys.executable, str(SYNC_PATH), *(extra or ["--apply"])]


def cmd_sync(extra: list[str]) -> int:
    argv = build_sync_argv(extra)
    os.execv(argv[0], argv)
    return EXIT_SETUP_ERROR  # unreachable


# ---------------------------------------------------------------- CLI


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="kmcp",
        description="One sign-in per MCP server, shared by every coding agent on this Mac.",
        usage="kmcp {login,status,sync,log,serve} ...",
    )
    sub = parser.add_subparsers(dest="mode", required=True, prog="kmcp")

    login = sub.add_parser("login", help="Sign in once in a browser; exits by itself.")
    login.add_argument("target", nargs="*", help="<name> or <url> <callback_port>")
    login.add_argument("--config", type=Path, default=None, help="Private MCP config JSON.")
    login.set_defaults(func=cmd_login)

    status = sub.add_parser(
        "status", help="One row per server: state, sign-in, renewal, last refresh. Never prints secrets."
    )
    status.add_argument("names", nargs="*")
    status.add_argument("--config", type=Path, default=None, help="Private MCP config JSON.")
    status.add_argument("--no-sync-check", action="store_true", help="Skip the read-only agent config drift check.")
    status.set_defaults(func=cmd_status)

    # Dispatched before argparse in main() so flags like --check reach sync-mcp-config untouched.
    sub.add_parser("sync", help="sync-mcp-config --apply; with args, passes them through.", add_help=False)

    serve = sub.add_parser("serve", help="stdio MCP entry for agents; never opens a browser.")
    serve.add_argument("url")
    serve.add_argument("callback_port", type=int)
    serve.add_argument("--name", help="Server name, used in the login hint.")
    serve.add_argument("--config-dir", help="Shared token directory (MCP_REMOTE_CONFIG_DIR).")
    serve.add_argument("--mcp-remote", help="Pinned mcp-remote bin path.")
    serve.add_argument("--node", help="node executable (default: PATH lookup).")
    serve.add_argument(
        "--expect-version", help=f"Required mcp-remote version (default {VALIDATED_MCP_REMOTE_VERSION})."
    )
    serve.set_defaults(func=cmd_serve)

    log = sub.add_parser("log", help="Recent sign-in and token refresh events (no secrets).")
    log.add_argument("names", nargs="*", help="Only these servers.")
    log.add_argument("-n", "--lines", type=int, default=30)
    log.set_defaults(func=cmd_log)

    # Internal, run by refresh.mjs; hidden from the command list.
    exchange_cmd = sub.add_parser("_exchange")
    exchange_cmd.add_argument("--url", required=True)
    exchange_cmd.add_argument("--config-dir", required=True)
    exchange_cmd.add_argument("--name", required=True)
    exchange_cmd.set_defaults(func=cmd_exchange)
    return parser


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    return build_parser().parse_args(argv)


COMMANDS = ("login", "status", "sync", "log", "serve", "_exchange")


def main(argv: list[str] | None = None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    if argv and argv[0] in ("-h", "--help", "help"):
        sys.stdout.write(USAGE)
        return 0
    if not argv or argv[0] not in COMMANDS:
        argv = ["status", *argv]  # `km`, `km linear`, `km --no-sync-check` all mean status
    if argv[0] == "sync":
        return cmd_sync(argv[1:])
    args = parse_args(argv)
    return int(args.func(args))


if __name__ == "__main__":
    raise SystemExit(main())
