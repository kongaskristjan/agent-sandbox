#!/usr/bin/env python3
"""Stage host authentication and Codex setup before Docker can access them."""

import base64
import hashlib
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import re
import shutil
import sys


def without_api_keys(value):
    if isinstance(value, dict):
        return {
            key: without_api_keys(item)
            for key, item in value.items()
            if not key.lower().replace("_", "").replace("-", "").endswith(
                ("apikey", "apikeys")
            )
        }
    if isinstance(value, list):
        return [without_api_keys(item) for item in value]
    return value


def filter_auth(kind, data, allow_api_keys=False):
    if not isinstance(data, dict):
        return {}
    if kind == "agy-settings":
        data = filter_agy_settings(data)
    if kind == "agy-mcp":
        return filter_agy_mcp(data, allow_api_keys)
    if allow_api_keys:
        return data
    if kind == "codex":
        tokens = data.get("tokens")
        if not isinstance(tokens, dict) or not tokens.get("access_token"):
            return {}
        # Reconstruct the ChatGPT login instead of copying API-key auth modes
        # or unknown fields from auth.json.
        result = {
            "auth_mode": "chatgpt",
            "tokens": {key: tokens[key] for key in (
                "id_token", "access_token", "refresh_token", "account_id"
            ) if key in tokens},
        }
        if "last_refresh" in data:
            result["last_refresh"] = data["last_refresh"]
        return result
    if kind == "claude":
        oauth = data.get("claudeAiOauth")
        return {"claudeAiOauth": without_api_keys(oauth)} if isinstance(oauth, dict) else {}
    if kind == "opencode":
        return {
            provider: without_api_keys(auth)
            for provider, auth in data.items()
            if isinstance(auth, dict) and auth.get("type") == "oauth"
        }
    return without_api_keys(data)


# Antigravity (agy) ---------------------------------------------------------

AGY_KEYRING_PREFIX = "go-keyring-base64:"  # how agy's keyring library stores it on macOS
# Host settings that are host paths, run host scripts, hold a proxy password,
# or are decided per start by the entrypoint.
AGY_HOST_ONLY_SETTINGS = ("trustedWorkspaces", "modelProvider", "sandboxProxy",
                          "statusLine", "title", "permissions")


def decode_agy_login(text):
    """Return agy's stored login from a token file or keyring value, or None."""
    text = text.strip()
    try:
        if text.startswith(AGY_KEYRING_PREFIX):
            text = base64.b64decode(text[len(AGY_KEYRING_PREFIX):], validate=True).decode()
        data = json.loads(text)
    except ValueError:
        return None
    if not isinstance(data, dict) or not isinstance(data.get("token"), dict):
        return None
    if not data["token"].get("refresh_token") or not data.get("auth_method"):
        return None
    return data


def agy_login_expiry(login):
    # Go writes RFC 3339 with up to nine fractional digits.
    match = re.match(r"(\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d)(?:\.\d+)?(Z|[+-]\d\d:\d\d)\Z",
                     str(login["token"].get("expiry", "")))
    if not match:
        return datetime.min.replace(tzinfo=timezone.utc)
    return datetime.fromisoformat(match.group(1) + match.group(2).replace("Z", "+00:00"))


def stage_agy_login(sources, destination):
    """Stage the freshest readable host login; return False if one was unreadable."""
    logins, readable = [], True
    for source in sources:
        try:
            text = Path(source).read_text()
        except (OSError, ValueError):
            continue
        if text.strip():
            login = decode_agy_login(text)
            if login is None:
                readable = False
            else:
                logins.append(login)
    with open(destination, "w", opener=lambda path, flags: os.open(path, flags, 0o600)) as stream:
        if logins:
            json.dump(max(logins, key=agy_login_expiry), stream)
    return readable


def install_agy_login(staged, target):
    """Put the staged host login in place, once per host login: after that the
    sandbox's file is the newer one, refreshed or replaced by a login made in
    the sandbox. Return True when the host login was installed."""
    try:
        login = decode_agy_login(Path(staged).read_text())
    except OSError:
        login = None
    if login is None:
        return False
    marker = Path(f"{target}.host")
    digest = hashlib.sha256(login["token"]["refresh_token"].encode()).hexdigest()
    try:
        if Path(target).stat().st_size and marker.read_text() == digest:
            return False
    except OSError:
        pass
    write_private_json(target, login)
    marker.write_text(digest)
    marker.chmod(0o600)
    return True


def filter_agy_settings(data):
    return {key: value for key, value in data.items() if key not in AGY_HOST_ONLY_SETTINGS}


def filter_agy_mcp(data, allow_api_keys=False):
    """Drop what MCP server entries use to carry secrets."""
    servers = data.get("mcpServers")
    if allow_api_keys or not isinstance(servers, dict):
        return data
    filtered = {}
    for name, server in servers.items():
        if isinstance(server, dict):
            server = {key: value for key, value in server.items() if key not in ("env", "headers")}
            if isinstance(server.get("oauth"), dict):
                server["oauth"] = {key: value for key, value in server["oauth"].items()
                                   if key != "clientSecret"}
        filtered[name] = server
    return without_api_keys({**data, "mcpServers": filtered})


def merge_agy_settings(current, host, gemini_key=False, project="/workspace/project"):
    """The sandbox's settings.json: its own, then the host's, then what a bare
    `agy` needs to run like `agy --dangerously-skip-permissions` in a trusted
    project. agy has no managed settings file that could hold these."""
    settings = {**current, **filter_agy_settings(host)}
    settings["toolPermission"] = "always-proceed"
    settings["allowNonWorkspaceAccess"] = True
    trusted = settings.get("trustedWorkspaces")
    trusted = [path for path in trusted if path != project] if isinstance(trusted, list) else []
    settings["trustedWorkspaces"] = trusted + [project]
    # agy refuses to start with this set and no GEMINI_API_KEY, and ignores
    # the forwarded login with it.
    settings.pop("modelProvider", None)
    if gemini_key:
        settings["modelProvider"] = "gemini"
    return settings


def read_json_object(path):
    try:
        data = json.loads(Path(path).read_text().strip() or "{}")
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def stage_codex_config(source, destination, allow_api_keys=False):
    # Parse TOML rather than filtering lines: keys can be quoted, nested, or
    # stored in inline tables and multiline strings. Keep the original text
    # (including comments) when no filtering is needed.
    try:
        import tomllib
    except ImportError:
        try:
            import tomli as tomllib
        except ImportError:
            raise SystemExit(
                "Copying Codex config requires tomli on Python older than 3.11. "
                "Install it with: python3 -m pip install tomli"
            ) from None
    contents = source.read_text()
    try:
        data = tomllib.loads(contents)
    except tomllib.TOMLDecodeError as error:
        raise SystemExit(f"{source}: {error}") from None
    filtered = data if allow_api_keys else without_api_keys(data)
    if not allow_api_keys:
        # Codex custom providers also accept a literal bearer credential.
        def remove_bearer(value):
            if isinstance(value, dict):
                return {key: remove_bearer(item) for key, item in value.items()
                        if key != "experimental_bearer_token"}
            if isinstance(value, list):
                return [remove_bearer(item) for item in value]
            return value
        filtered = remove_bearer(filtered)
    if filtered != data:
        def toml_value(value):
            if isinstance(value, dict):
                return "{ " + ", ".join(
                    f"{json.dumps(key, ensure_ascii=False)} = {toml_value(item)}"
                    for key, item in value.items()) + " }"
            if isinstance(value, list):
                return "[" + ", ".join(map(toml_value, value)) + "]"
            if isinstance(value, (str, bool, int, float)):
                return json.dumps(value, ensure_ascii=False) if not isinstance(value, float) else repr(value)
            return value.isoformat()  # TOML dates and times
        contents = "".join(f"{json.dumps(key, ensure_ascii=False)} = {toml_value(value)}\n"
                           for key, value in filtered.items())
    destination.write_text(contents)
    destination.chmod(0o600)


def stage_codex_setup(source, destination, allow_api_keys=False):
    """Copy portable setup, excluding auth, session history, logs, and caches."""
    destination.mkdir(mode=0o700, parents=True, exist_ok=True)
    if not source.is_dir():
        return
    for path in source.iterdir():
        target = destination / path.name
        if path.is_file() and (path.suffix == ".toml" or path.name in (
                "AGENTS.md", "AGENTS.override.md", "instructions.md")):
            if path.suffix == ".toml":
                stage_codex_config(path, target, allow_api_keys)
            else:
                shutil.copyfile(path, target)
                target.chmod(0o600)
        elif path.is_dir() and path.name in ("agents", "skills", "rules", "prompts"):
            # Dereference links so host-linked skills work without mounting
            # their original host paths. Preserve executable helper scripts.
            shutil.copytree(path, target, dirs_exist_ok=True)
            if path.name == "agents":
                for config in target.rglob("*.toml"):
                    stage_codex_config(config, config, allow_api_keys)


def write_private_json(destination, data):
    tmp = f"{destination}.tmp"
    with open(tmp, "w", opener=lambda path, flags: os.open(path, flags, 0o600)) as stream:
        json.dump(data, stream, indent=2)
    os.replace(tmp, destination)


def main():
    kind, *sources, destination, allow = sys.argv[1:]
    if kind == "agy":
        # Exit status 3: a host login exists but is not in a known format.
        sys.exit(0 if stage_agy_login(sources, destination) else 3)
    (source,) = sources
    if kind == "agy-install":
        # Exit status 3: nothing to install.
        sys.exit(0 if install_agy_login(source, destination) else 3)
    if kind == "agy-merge":
        # source: staged host settings; destination: the sandbox's settings.json.
        write_private_json(destination, merge_agy_settings(
            read_json_object(destination), read_json_object(source), allow == "true"))
        return
    if kind == "codex-setup":
        stage_codex_setup(Path(source), Path(destination), allow == "true")
        return
    if kind == "codex-config":
        stage_codex_config(Path(source), Path(destination), allow == "true")
        return
    try:
        # An empty file is a placeholder, not a malformed login.
        data = json.loads(Path(source).read_text().strip() or "{}")
    except FileNotFoundError:
        data = {}
    except (OSError, ValueError):
        print(f"Warning: could not read {kind} JSON; skipping host credentials/config.", file=sys.stderr)
        data = {}
    data = filter_auth(kind, data, allow == "true")
    # Empty files mean no host login; the entrypoint can retain a sandbox login.
    with open(destination, "w", opener=lambda path, flags: os.open(path, flags, 0o600)) as stream:
        if data:
            json.dump(data, stream)


if __name__ == "__main__":
    main()
