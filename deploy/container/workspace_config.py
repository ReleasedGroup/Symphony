"""Persist issue-local Codex tool choices and compile only approved client overrides."""
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import tempfile
import tomllib
from urllib.parse import urlsplit

WORKTREES = Path("/var/lib/symphony/workspaces/worktrees")
CATALOG = Path("/config/tool-catalog.json")
CONFIG_ROOT = Path("/home/symphony/.codex/issues")
DEFAULT = 'web_search = "live"\n'
RESERVED = {"symphony_workspace"}


def assigned_key(path):
    path = Path(path)
    if path.parent != WORKTREES or not re.fullmatch(r"[A-Za-z0-9._-]{1,255}", path.name) or path.name in {".", ".."}:
        raise ValueError("An assigned Symphony issue worktree is required.")
    return path.name


def read_catalog(path=CATALOG):
    catalog = json.loads(path.read_text())
    servers = catalog["mcpServers"]
    for name, server in servers.items():
        if not re.fullmatch(r"[a-z][a-z0-9_]{0,47}", name) or name in RESERVED:
            raise ValueError("Invalid or reserved operator MCP name.")
        url = urlsplit(server["url"])
        allowed = server["allowedTools"]
        if (url.scheme != "https" or not url.hostname or url.username is not None or
                url.password is not None or url.port not in {None, 443} or url.query or url.fragment or
                not isinstance(allowed, list) or not allowed or
                not all(isinstance(tool, str) and re.fullmatch(r"[\w.-]{1,128}", tool) for tool in allowed)):
            raise ValueError("Invalid operator MCP endpoint or tool list.")
    if not isinstance(catalog["webHosts"], list) or not all(isinstance(h, str) and
            re.fullmatch(r"[a-z0-9][a-z0-9.-]+", h) for h in catalog["webHosts"]):
        raise ValueError("Invalid approved web host list.")
    return catalog


def overrides(text, catalog):
    if not isinstance(text, str) or len(text.encode()) > 32768:
        raise ValueError("Tool configuration must be TOML up to 32 KiB.")
    config = tomllib.loads(text)
    if set(config) - {"web_search", "mcp_servers"}:
        raise ValueError("Set web_search and approved mcp_servers in the issue config.toml.")
    web = config.get("web_search", "live")
    if web not in ("live", "cached", "disabled"):
        raise ValueError("Unknown Codex web search mode.")
    args = ["-c", "web_search=" + json.dumps(web)]
    selected = config.get("mcp_servers", {})
    if not isinstance(selected, dict):
        raise ValueError("mcp_servers must be a TOML table.")
    for name, options in selected.items():
        approved = catalog["mcpServers"].get(name)
        if not approved or not isinstance(options, dict) or set(options) - {"url", "enabled", "enabled_tools"}:
            raise ValueError("Choose MCP endpoints and tools from the operator catalog.")
        if options.get("url", approved["url"]) != approved["url"] or type(options.get("enabled", True)) is not bool:
            raise ValueError("The MCP URL must match its approved catalog entry.")
        tools = options.get("enabled_tools", approved["allowedTools"])
        if (not isinstance(tools, list) or not tools or not all(isinstance(t, str) for t in tools) or
                not set(tools) <= set(approved["allowedTools"])):
            raise ValueError("Choose enabled_tools from this MCP's approved tool list.")
        if options.get("enabled", True):
            # Use structured CLI arguments. Issue TOML is never shell input or a full Codex config.
            args.extend(["-c", f"mcp_servers.{name}.url=" + json.dumps(approved["url"]),
                         "-c", f"mcp_servers.{name}.enabled_tools=" + json.dumps(tools)])
    return args


def config_doc(text):
    return {"text": text, "revision": hashlib.sha256(text.encode()).hexdigest()}


def tool_config(key, replacement=None, root=CONFIG_ROOT, catalog_path=CATALOG):
    if not re.fullmatch(r"[A-Za-z0-9._-]{1,255}", key) or key in {".", ".."}:
        raise ValueError("Invalid issue configuration key.")
    root.mkdir(exist_ok=True, mode=0o700)
    folder = root / key
    folder.mkdir(exist_ok=True, mode=0o700)
    if root.is_symlink() or folder.is_symlink():
        raise ValueError("Invalid issue tool configuration directory.")
    path = folder / "config.toml"
    with os.fdopen(os.open(folder / ".config.lock", os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600), "r+") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        if path.is_symlink():
            raise ValueError("Invalid issue config.toml.")
        current = config_doc(path.read_text() if path.exists() else DEFAULT)
        if replacement is None and path.exists():
            return current
        if replacement is not None:
            if replacement["expectedRevision"] != current["revision"]:
                raise ValueError("Tool configuration changed. Read it again before saving.")
            text = replacement["text"]
            overrides(text, read_catalog(catalog_path))
        else:
            text = DEFAULT
        with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=folder, delete=False) as temp:
            try:
                temp.write(text)
                temp.flush()
                os.fsync(temp.fileno())
                os.replace(temp.name, path)
            finally:
                Path(temp.name).unlink(missing_ok=True)
        return config_doc(text)


if __name__ == "__main__":
    import sys
    if sys.argv[1:] != ["app-server"]:
        sys.exit(2)
    key = assigned_key(os.getcwd())
    os.environ["SYMPHONY_MARKETPLACE_WORKTREE"] = str(WORKTREES / key)
    for secret in ("GITHUB_TOKEN", "MARKETPLACE_LEASE_KEY", "GIT_ASKPASS"):
        os.environ.pop(secret, None)
    catalog = read_catalog()
    try:
        args = overrides(tool_config(key)["text"], catalog)
    except ValueError:
        # A revoked catalog entry must never start. Keep the editor available to repair the saved TOML.
        print("Issue config.toml needs review. Starting with the installed tool defaults.", file=sys.stderr)
        args = overrides(DEFAULT, catalog)
    os.execvp("codex", ["codex", *args, "app-server"])
