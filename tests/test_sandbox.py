"""Regression checks using synthetic credentials; no Docker daemon or API calls."""

import base64
import importlib.util
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

try:
    import tomllib
except ImportError:
    import tomli as tomllib


ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location("prepare_auth", ROOT / "prepare-auth.py")
auth = importlib.util.module_from_spec(spec)
spec.loader.exec_module(auth)
spec = importlib.util.spec_from_file_location("sandbox_config", ROOT / "sandbox-config.py")
profiles = importlib.util.module_from_spec(spec)
spec.loader.exec_module(profiles)
LOGIN = {
    "auth_mode": "chatgpt",
    "OPENAI_API_KEY": "stored-api-secret",
    "tokens": {
        "access_token": "oauth-access",
        "refresh_token": "oauth-refresh",
        "id_token": "oauth-id",
        "account_id": "account",
    },
    "last_refresh": "2026-09-21T00:00:00Z",
}
AGY_LOGIN = {
    "token": {"access_token": "agy-access", "token_type": "Bearer",
              "refresh_token": "agy-refresh", "expiry": "2026-12-01T10:00:00.123456789+02:00"},
    "auth_method": "consumer",
}
CONFIG = '''# Host preferences
model = "test-model"
profile = "work"
model_reasoning_effort = "high"
[profiles.work]
model = "work-model"
[mcp_servers.example]
command = "example-mcp"
[mcp_servers.example.env]
OPENAI_API_KEY = "config-api-secret"
NORMAL_SETTING = "keep-me"
[model_providers.custom]
base_url = "https://example.invalid/v1"
experimental_bearer_token = "provider-secret"
'''

PROFILES = '''default = "dev"

[profiles.dev]
features = ["python", "rust"]
ports = [3000]

[profiles.gpu]
base = "cuda"
features = ["python"]
agents = ["claude"]
network = "host"

[profiles.oc]
agents = ["claude", "opencode"]
'''


class AuthTests(unittest.TestCase):
    def test_codex_oauth_survives_without_api_key(self):
        result = auth.filter_auth("codex", LOGIN)
        self.assertEqual(result["tokens"], LOGIN["tokens"])
        self.assertEqual(result["last_refresh"], LOGIN["last_refresh"])
        self.assertNotIn("OPENAI_API_KEY", result)

    def test_codex_api_only_and_invalid_data_are_not_forwarded(self):
        for data in ({"OPENAI_API_KEY": "secret"}, [], None, {"tokens": "invalid"}):
            self.assertEqual(auth.filter_auth("codex", data), {})

    def test_explicit_api_key_opt_in(self):
        self.assertEqual(auth.filter_auth("codex", LOGIN, True), LOGIN)

    def test_other_agents_exclude_keys(self):
        self.assertEqual(auth.filter_auth("claude", {
            "claudeAiOauth": {"accessToken": "oauth"}, "primaryApiKey": "secret"
        }), {"claudeAiOauth": {"accessToken": "oauth"}})
        self.assertEqual(auth.filter_auth("opencode", {
            "anthropic": {"type": "oauth", "access": "oauth"},
            "openai": {"type": "api", "key": "secret"},
        }), {"anthropic": {"type": "oauth", "access": "oauth"}})

    def test_config_filters_nested_api_keys(self):
        self.assertEqual(auth.filter_auth("config", {
            "model": "local/model",
            "provider": {"local": {"options": {"apiKey": "secret", "baseURL": "url"}}},
            "mcpServers": {"test": {"env": {"ANTHROPIC_API_KEY": "secret"}}},
        }), {
            "model": "local/model",
            "provider": {"local": {"options": {"baseURL": "url"}}},
            "mcpServers": {"test": {"env": {}}},
        })

    def test_agy_login_formats_and_freshest_source(self):
        keyring = "go-keyring-base64:" + base64.b64encode(json.dumps(AGY_LOGIN).encode()).decode()
        for text in (json.dumps(AGY_LOGIN), keyring + "\n"):
            self.assertEqual(auth.decode_agy_login(text), AGY_LOGIN)
        flat = AGY_LOGIN["token"]
        for text in ("", "go-keyring-base64:%%%", json.dumps(flat), json.dumps({"token": flat}),
                     json.dumps({"token": {"access_token": "a"}, "auth_method": "consumer"})):
            self.assertIsNone(auth.decode_agy_login(text))
        newer = json.loads(json.dumps(AGY_LOGIN))
        newer["token"].update(refresh_token="newer", expiry="2026-12-01T09:00:00Z")
        with tempfile.TemporaryDirectory() as directory:
            base = Path(directory)
            (base / "keyring").write_text(keyring)
            (base / "file").write_text(json.dumps(newer))
            (base / "bad").write_text("not a login")
            staged = base / "staged"
            self.assertTrue(auth.stage_agy_login([base / "keyring", base / "file", base / "none"], staged))
            self.assertEqual(json.loads(staged.read_text()), newer)
            self.assertEqual(staged.stat().st_mode & 0o777, 0o600)
            self.assertFalse(auth.stage_agy_login([base / "bad"], staged))
            self.assertEqual(staged.read_text(), "")

    def test_agy_settings_and_mcp_config(self):
        host = {"colorScheme": "dark", "toolPermission": "strict", "modelProvider": "gemini",
                "trustedWorkspaces": ["/host/project"], "sandboxProxy": {"http": {"password": "secret"}},
                "statusLine": {"command": "~/status.sh"}, "permissions": {"ask": ["command(*)"]}}
        self.assertEqual(auth.filter_auth("agy-settings", host, True),
                         {"colorScheme": "dark", "toolPermission": "strict"})
        current = {"model": "sandbox-model", "colorScheme": "light", "modelProvider": "gemini",
                   "trustedWorkspaces": ["/workspace/project", "/other"]}
        forced = {"toolPermission": "always-proceed", "allowNonWorkspaceAccess": True,
                  "trustedWorkspaces": ["/other", "/workspace/project"]}
        self.assertEqual(auth.merge_agy_settings(current, host),
                         {"model": "sandbox-model", "colorScheme": "dark", **forced})
        self.assertEqual(auth.merge_agy_settings({}, {}, True)["modelProvider"], "gemini")
        mcp = {"mcpServers": {"a": {"command": "a-mcp", "env": {"TOKEN": "secret"}},
                              "b": {"serverUrl": "https://example.invalid", "apiKey": "secret",
                                    "headers": {"Authorization": "Bearer secret"},
                                    "oauth": {"clientId": "id", "clientSecret": "secret"}}}}
        self.assertEqual(auth.filter_auth("agy-mcp", mcp), {"mcpServers": {
            "a": {"command": "a-mcp"},
            "b": {"serverUrl": "https://example.invalid", "oauth": {"clientId": "id"}}}})
        self.assertEqual(auth.filter_auth("agy-mcp", mcp, True), mcp)

    def test_codex_toml_filter_preserves_config_types_and_quoted_keys(self):
        contents = '''
"custom.🚀" = { enabled = true, values = [1, 0.25, "line\\nquote\\\""], api_key = "secret" }
date = 2026-09-22
time = 12:30:00
timestamp = 2026-09-22T12:30:00Z
[[servers]]
name = "one"
[[servers]]
name = "two"
'''
        with tempfile.TemporaryDirectory() as directory:
            source = Path(directory) / "config.toml"
            destination = Path(directory) / "filtered.toml"
            source.write_text(contents)
            auth.stage_codex_config(source, destination)
            expected = tomllib.loads(contents)
            del expected["custom.🚀"]["api_key"]
            self.assertEqual(tomllib.loads(destination.read_text()), expected)
            self.assertEqual(destination.stat().st_mode & 0o777, 0o600)

    def test_codex_config_falls_back_when_tomllib_is_unavailable(self):
        with tempfile.TemporaryDirectory() as directory:
            source = Path(directory) / "config.toml"
            destination = Path(directory) / "filtered.toml"
            source.write_text(CONFIG)
            # Exercise the older-Python import path using the available TOML
            # parser, without requiring an extra dependency on newer Python.
            with patch.dict(sys.modules, {"tomllib": None, "tomli": tomllib}):
                auth.stage_codex_config(source, destination)
            config = tomllib.loads(destination.read_text())
            self.assertEqual(config["profile"], "work")
            self.assertNotIn("secret", destination.read_text())

    def test_codex_config_explains_missing_toml_dependency(self):
        with patch.dict(sys.modules, {"tomllib": None, "tomli": None}):
            with self.assertRaisesRegex(SystemExit, "python3 -m pip install tomli"):
                auth.stage_codex_config(Path("unused"), Path("unused"))


class ProfileTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.base = Path(temp.name)
        self.env = {"HOME": str(self.base), "XDG_CONFIG_HOME": str(self.base / "config"),
                    "XDG_CACHE_HOME": str(self.base / "cache")}
        patcher = patch.dict(os.environ, self.env)
        patcher.start()
        self.addCleanup(patcher.stop)

    def feature(self, name, toml, script="true\n"):
        directory = self.base / "config/agent-sandbox/features" / name
        directory.mkdir(parents=True)
        (directory / "feature.toml").write_text(toml)
        (directory / "install.sh").write_text(script)

    def test_generated_dockerfile_and_compose(self):
        self.feature("zeta", 'apt = ["zlib1g-dev", "python3"]\nrequires = ["alpha"]\n'
                     'volumes = {zcache = "/z"}\ncompose = {cap_add = ["SYS_PTRACE"]}\n')
        self.feature("alpha", 'env = {A = "say \\"hi\\""}\n')
        self.feature("python", 'description = "user python"\n', "echo user\n")
        features = profiles.load_features()
        self.assertEqual(features["python"]["description"], "user python")
        profile = profiles.check_profile("t", {"base": "cuda", "features": ["zeta", "python", "rust"],
                                               "agents": ["codex", "claude"]})
        path = profiles.generate("t", profile, features)
        dockerfile = (path.parent / "Dockerfile").read_text()
        order = [dockerfile.index(f"features/{name}/install.sh") for name in ("alpha", "python", "rust", "zeta")]
        self.assertEqual(order, sorted(order))
        steps = [dockerfile.index(step) for step in (
            "base/node.sh", "features/alpha/", "ARG AGENT_CACHE_BUST=0", "agents/claude.sh", "agents/codex.sh")]
        self.assertEqual(steps, sorted(steps))
        self.assertNotIn("opencode", dockerfile)
        self.assertIn("FROM nvidia/cuda:", dockerfile)
        self.assertIn("RUN bash $SCRIPTS/base/apt.sh libssl-dev pkg-config python3 zlib1g-dev\n", dockerfile)
        self.assertIn('ENV A="say \\"hi\\""\n', dockerfile)
        self.assertIn('ENV SANDBOX_AGENTS="claude codex"\n', dockerfile)
        self.assertIn('CMD ["/usr/local/lib/agent-sandbox/session.sh"]', dockerfile)
        self.assertEqual((path.parent / "features/python/install.sh").read_text(), "echo user\n")
        compose = json.loads(path.read_text().split("\n", 1)[1])
        service = compose["services"]["agent-dev"]
        self.assertEqual(service["image"], "agent-sandbox-t")
        self.assertEqual(service["runtime"], "nvidia")
        self.assertEqual(service["cap_add"], ["SYS_PTRACE"])
        self.assertIn("zcache:/z", service["volumes"])
        self.assertEqual(compose["volumes"]["cargo-target"], {})
        self.assertNotIn("pip-cache", compose["volumes"])
        profile["features"] = ["python"]
        profiles.generate("t", profile, features)
        self.assertFalse((path.parent / "features/zeta").exists())

    def test_legacy_default_agent_is_ignored(self):
        raw = {"agents": ["claude", "codex"]}
        self.assertEqual(profiles.check_profile("p", {**raw, "default_agent": "claude"}),
                         profiles.check_profile("p", raw))

    def test_invalid_profiles_are_rejected(self):
        for raw, message in (({"agents": []}, "non-empty"),
                             ({"gpu": True}, "unknown key"), ({"ports": ["x"]}, "invalid port"),
                             ({"opencode_port": 0}, "port number"),
                             ({"agents": ["claude"], "opencode_port": 8080}, "needs opencode")):
            with self.subTest(raw=raw), self.assertRaisesRegex(profiles.ConfigError, message):
                profiles.check_profile("p", raw)

    def test_ports_bind_to_localhost_unless_ip_given(self):
        for port, spec in ((3000, "127.0.0.1:3000:3000"), ("8080:3000", "127.0.0.1:8080:3000"),
                           ("53/udp", "127.0.0.1:53:53/udp"), ("0.0.0.0:3000:3000", "0.0.0.0:3000:3000")):
            with self.subTest(port=port):
                self.assertEqual(profiles.publish_spec(profiles.check_ports("p", [port])[0]), spec)
        with self.assertRaisesRegex(profiles.ConfigError, "invalid port"):
            profiles.check_ports("p", ["127.0.0.1:3000"])

    def config(self, *args, stdin=""):
        result = subprocess.run([sys.executable, str(ROOT / "sandbox-config.py"), "config", *args],
                                input=stdin, env={**os.environ, **self.env}, capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        return result.stdout

    def test_dialog_creates_and_edits_profile(self):
        self.feature("zz-tools", 'description = "my user tools"\n')
        # name, cuda base, playwright/rust, claude/codex, host, ports
        output = self.config(stdin="dev\n2\n 2 , 4 \n1,3\n2\n3000 5173:5173\n")
        self.assertIn("my user tools", output)
        self.assertIn("Ports let your computer access services running inside the sandbox", output)
        self.assertIn("web app or development server", output)
        self.assertIn("3000       Open localhost:3000 to reach sandbox port 3000.", output)
        self.assertIn("8080:3000  Open localhost:8080 to reach sandbox port 3000.", output)
        self.assertIn("Only this computer can connect by default (localhost).", output)
        self.assertIn("Separate multiple ports with commas or spaces, e.g. 3000, 5173.", output)
        self.assertIn('Ports (Enter for no ports; "none" clears):', output)
        self.assertIn("Saved profile 'dev' (default)", output)
        path = self.base / "config/agent-sandbox/config.toml"
        expected = {"default": "dev", "profiles": {"dev": {
            "base": "cuda", "features": ["playwright", "rust"], "agents": ["claude", "codex"],
            "network": "host", "ports": [3000, "5173:5173"]}}}
        self.assertEqual(tomllib.loads(path.read_text()), expected)
        # Hand-edited settings the dialog does not ask about survive an edit.
        path.write_text(path.read_text().replace('"codex"]', '"opencode"]') + "opencode_port = 8080\n")
        expected["profiles"]["dev"].update(agents=["claude", "opencode"], opencode_port=8080)
        # Menu: edit profile 1, keep every pre-filled answer except clearing the ports.
        output = self.config(stdin="2\n1\n\n\n\n\nnone\n5\n")
        self.assertIn('Ports [3000 5173:5173] (Enter keeps current ports; "none" clears):', output)
        expected["profiles"]["dev"]["ports"] = []
        self.assertEqual(tomllib.loads(path.read_text()), expected)
        self.assertIn("* dev", self.config("--list"))

    def test_selection_keeps_clears_and_replaces_current_items(self):
        items = [("one", "First"), ("two", "Second"), ("three", "Third")]
        for answer, expected in (("", ["one"]), ("none", []),
                                 (" 2 , 3 ", ["two", "three"]),
                                 ("3,2,2", ["two", "three"])):
            with self.subTest(answer=answer), patch("builtins.input", return_value=answer), \
                    patch("builtins.print"):
                self.assertEqual(profiles.select_items("Items", items, ["one"]), expected)

    def test_invalid_selection_does_not_change_current_items(self):
        items = [("one", "First"), ("two", "Second")]
        for answer in ("2,3", "2,0", "2,no", "2,", "1 2", "²"):
            with self.subTest(answer=answer), patch("builtins.input", side_effect=[answer, ""]), \
                    patch("builtins.print") as output:
                self.assertEqual(profiles.select_items("Items", items, ["one"]), ["one"])
                output.assert_any_call("  Enter comma-separated numbers from 1 to 2, or 'none'.")


class SandboxTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.base = Path(self.temp.name)
        self.host = self.base / "host with spaces"
        self.host.mkdir()
        self.bin = self.base / "bin"
        self.bin.mkdir()
        self.env = {
            **os.environ,
            "HOME": str(self.host),
            "CODEX_HOME": str(self.host / "custom codex"),
            "XDG_CACHE_HOME": str(self.base / "cache"),
            "XDG_CONFIG_HOME": str(self.base / "config"),
            "TMPDIR": str(self.base),
            "PATH": str(self.bin) + os.pathsep + os.environ["PATH"],
            "AGENT_SANDBOX_MODE": "rootful",
            "ANTHROPIC_API_KEY": "environment-anthropic-secret",
            "OPENAI_API_KEY": "environment-openai-secret",
            "CAPTURE": str(self.base / "capture.json"),
        }
        self.config = self.base / "config/agent-sandbox/config.toml"
        self.config.parent.mkdir(parents=True)
        self.config.write_text(PROFILES)
        self.write(self.host / "custom codex/auth.json", LOGIN)
        self.setup = self.host / "custom codex"
        (self.setup / "config.toml").write_text(CONFIG)
        (self.setup / "work.config.toml").write_text('model = "profile-model"\n')
        (self.setup / "AGENTS.md").write_text("Personal instructions\n")
        (self.setup / "rules").mkdir()
        (self.setup / "rules/default.rules").write_text('prefix_rule(pattern=["git"], decision="allow")\n')
        (self.setup / "agents").mkdir()
        (self.setup / "agents/reviewer.toml").write_text(CONFIG)
        (self.setup / "skills").mkdir()
        shared = self.host / ".agents/skills/example"
        shared.mkdir(parents=True)
        (shared / "SKILL.md").write_text("Shared skill\n")
        (shared / "helper.sh").write_text("#!/bin/sh\nexit 0\n")
        (shared / "helper.sh").chmod(0o755)
        (self.setup / "skills/linked").symlink_to(shared, target_is_directory=True)
        (self.setup / "history.jsonl").write_text("private host history\n")
        (self.setup / "sessions").mkdir()
        (self.setup / "sessions/session.jsonl").write_text("private session\n")
        self.write(self.host / ".claude/.credentials.json", {
            "claudeAiOauth": {"accessToken": "claude-oauth"}, "primaryApiKey": "secret"
        })
        self.write(self.host / ".claude.json", {"primaryApiKey": "secret"})
        self.write(self.host / ".local/share/opencode/auth.json", {
            "openai": {"type": "api", "key": "secret"},
            "anthropic": {"type": "oauth", "access": "opencode-oauth"},
        })
        self.write(self.host / ".config/opencode/opencode.json", {
            "provider": {"openai": {"options": {"apiKey": "secret"}}}
        })
        self.write(self.host / ".gemini/antigravity-cli/antigravity-oauth-token", AGY_LOGIN)
        self.write(self.host / ".gemini/antigravity-cli/settings.json", {
            "colorScheme": "dark", "trustedWorkspaces": ["/host/project"]})
        self.write(self.host / ".gemini/config/mcp_config.json", {
            "mcpServers": {"example": {"command": "example-mcp", "env": {"TOKEN": "secret"}}}})
        # Never the real OS keyring.
        for command in ("security", "secret-tool"):
            self.executable(command, "#!/bin/bash\nexit 1\n")
        self.executable("docker", '''#!/usr/bin/env python3
import json, os, pathlib, sys
stopped = pathlib.Path(os.environ["CAPTURE"]).with_suffix(".stop")
if "inspect" in sys.argv:
    print("" if stopped.exists() else os.environ.get("SANDBOX_STATE", ""))
if sys.argv[1] == "stop":
    stopped.write_text(sys.argv[2])
if "build" in sys.argv:
    pathlib.Path(os.environ["CAPTURE"]).with_suffix(".build.json").write_text(json.dumps(sys.argv[1:]))
if "run" in sys.argv:
    stage = pathlib.Path(os.environ["SANDBOX_AUTH_DIR"])
    staged = {str(path.relative_to(stage)): path for path in stage.rglob("*") if path.is_file()}
    files = [sys.argv[i + 1] for i, arg in enumerate(sys.argv) if arg == "-f"]
    data = {"args": sys.argv[1:], "stage": str(stage),
            "compose": [pathlib.Path(path).read_text() for path in files],
            "files": {name: path.read_text() for name, path in staged.items()},
            "modes": {name: path.stat().st_mode & 0o777 for name, path in staged.items()},
            "links": [str(path) for path in stage.rglob("*") if path.is_symlink()],
            "env": dict(os.environ)}
    pathlib.Path(os.environ["CAPTURE"]).write_text(json.dumps(data))
''')

    def write(self, path, data):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(data))

    def executable(self, name, contents):
        path = self.bin / name
        path.write_text(contents)
        path.chmod(0o755)

    def wrapper(self, *args):
        return subprocess.run([str(ROOT / "agent-sandbox"), *args, str(self.host)],
                              env=self.env, capture_output=True, text=True,
                              stdin=subprocess.DEVNULL)

    def launch(self, *args, success=True):
        Path(self.env["CAPTURE"]).unlink(missing_ok=True)
        result = self.wrapper(*args)
        if not success:
            self.assertNotEqual(result.returncode, 0)
            self.assertFalse(Path(self.env["CAPTURE"]).exists())
            return result
        self.assertEqual(result.returncode, 0, result.stderr + result.stdout)
        data = json.loads(Path(self.env["CAPTURE"]).read_text())
        data["status"], data["stderr"] = result.stdout, result.stderr
        return data

    def run_override(self, data):
        return json.loads(data["compose"][-1].split("\n", 1)[1])["services"]["agent-dev"]

    def test_every_profile_agent_is_staged_privately_and_cleaned_up(self):
        data = self.launch()
        self.assertEqual(data["args"][-1], "agent-dev")
        self.assertEqual(data["env"]["SANDBOX_ANTHROPIC_API_KEY"], "")
        self.assertEqual(data["env"]["SANDBOX_OPENAI_API_KEY"], "")
        files = data["files"]
        self.assertEqual(json.loads(files["codex/auth.json"])["tokens"], LOGIN["tokens"])
        self.assertEqual(json.loads(files["claude/credentials.json"]),
                         {"claudeAiOauth": {"accessToken": "claude-oauth"}})
        self.assertEqual(json.loads(files["opencode/auth.json"]),
                         {"anthropic": {"type": "oauth", "access": "opencode-oauth"}})
        self.assertEqual(json.loads(files["agy/oauth-token"]), AGY_LOGIN)
        self.assertEqual(json.loads(files["agy/settings.json"]), {"colorScheme": "dark"})
        self.assertEqual(json.loads(files["agy/mcp_config.json"]),
                         {"mcpServers": {"example": {"command": "example-mcp"}}})
        self.assertEqual(files["agy/onboarding.json"], "")
        self.assertNotIn("secret", str(files))
        self.assertTrue(all(mode == 0o600 for name, mode in data["modes"].items()
                            if name.endswith(".json") or name == "agy/oauth-token"))
        self.assertFalse(Path(data["stage"]).exists())
        self.assertFalse(list(self.base.glob("agent-sandbox-auth.*")))
        self.assertEqual(json.loads((self.host / "custom codex/auth.json").read_text()), LOGIN)

    def test_agents_outside_the_profile_are_not_staged(self):
        files = self.launch("-p", "gpu")["files"]
        self.assertEqual(sorted(files), ["claude/claude.json", "claude/credentials.json"])

    def test_default_codex_home(self):
        del self.env["CODEX_HOME"]
        self.write(self.host / ".codex/auth.json", LOGIN)
        (self.host / ".codex/config.toml").write_text('model = "default-home-model"\n')
        files = self.launch()["files"]
        self.assertIn("oauth-access", files["codex/auth.json"])
        self.assertIn("default-home-model", files["codex/setup/codex/config.toml"])

    def test_codex_setup_is_copied_and_filtered(self):
        data = self.launch()
        setup = {name[len("codex/setup/"):]: text for name, text in data["files"].items()
                 if name.startswith("codex/setup/")}
        config = tomllib.loads(setup["codex/config.toml"])
        self.assertEqual(config["profiles"]["work"]["model"], "work-model")
        self.assertEqual(config["mcp_servers"]["example"]["env"], {"NORMAL_SETTING": "keep-me"})
        self.assertEqual(config["model_providers"]["custom"], {"base_url": "https://example.invalid/v1"})
        self.assertIn("profile-model", setup["codex/work.config.toml"])
        self.assertEqual(setup["codex/AGENTS.md"], "Personal instructions\n")
        self.assertIn("prefix_rule", setup["codex/rules/default.rules"])
        self.assertEqual(setup["codex/skills/linked/SKILL.md"], "Shared skill\n")
        self.assertEqual(setup["agents/skills/example/SKILL.md"], "Shared skill\n")
        self.assertFalse(data["links"])
        self.assertNotIn("private", str(setup))
        self.assertNotIn("codex/auth.json", setup)
        self.assertEqual((self.setup / "config.toml").read_text(), CONFIG)

    def test_missing_codex_setup_leaves_host_untouched(self):
        missing = self.host / "missing codex"
        self.env["CODEX_HOME"] = str(missing)
        files = self.launch()["files"]
        self.assertFalse(missing.exists())
        self.assertFalse(any(name.startswith("codex/setup/codex/") for name in files))

    def test_malformed_codex_config_is_not_forwarded(self):
        (self.setup / "config.toml").write_text("[broken")
        data = self.launch()
        self.assertIn("could not read the host Codex setup", data["stderr"])
        self.assertFalse(any(name.startswith("codex/setup/codex/") for name in data["files"]))

    def test_api_keys_require_opt_in(self):
        data = self.launch("--api-keys")
        self.assertEqual(json.loads(data["files"]["codex/auth.json"]), LOGIN)
        self.assertEqual(data["env"]["SANDBOX_OPENAI_API_KEY"], "environment-openai-secret")
        self.assertEqual(data["files"]["codex/setup/codex/config.toml"], CONFIG)

    def test_missing_malformed_and_api_only_logins_only_warn(self):
        path = self.host / "custom codex/auth.json"
        for contents in (None, "{bad json", '{"OPENAI_API_KEY": "secret"}'):
            with self.subTest(contents=contents):
                if contents is None:
                    path.unlink()
                else:
                    path.write_text(contents)
                self.assertEqual(self.launch()["files"]["codex/auth.json"], "")
        (self.host / ".claude/.credentials.json").unlink()
        (self.host / ".local/share/opencode/auth.json").unlink()
        (self.host / ".gemini/antigravity-cli/antigravity-oauth-token").write_text("{bad json")
        data = self.launch()
        for agent in ("Claude", "Codex", "opencode"):
            self.assertIn(f"Warning: no {agent} host", data["stderr"])
        self.assertIn("agy host login is not in a format", data["stderr"])
        self.assertEqual(data["files"]["agy/oauth-token"], "")
        (self.host / ".gemini/antigravity-cli/antigravity-oauth-token").unlink()
        self.assertIn("Warning: no agy host login", self.launch()["stderr"])

    def test_removed_flags_explain_their_replacement(self):
        for flags, message in ((("--gpu", "--rust"), "replaced by profiles"),
                               (("--codex", "--opencode", "--agents"), "always starts in tmux")):
            for flag in flags:
                self.assertIn(message, self.launch(flag, success=False).stderr)
        self.launch("--bogus", success=False)

    def test_opencode_port_setting_enables_host_networking(self):
        self.assertEqual(self.launch("-p", "oc")["env"]["OPENCODE_API_PORT"], "")
        self.config.write_text(PROFILES + "opencode_port = 8080\n")
        data = self.launch("-p", "oc")
        self.assertEqual(data["env"]["OPENCODE_API_PORT"], "8080")
        self.assertEqual(self.run_override(data), {"network_mode": "host"})
        self.assertIn("opencode on host port 8080", data["status"])
        project = self.host / ".agent-sandbox.toml"
        project.write_text("opencode_port = 9090\n")
        self.assertEqual(self.launch("-p", "oc")["env"]["OPENCODE_API_PORT"], "9090")
        self.assertIn("does not install", self.launch("-p", "gpu", success=False).stderr)
        project.unlink()
        self.assertIn("replaced by the 'opencode_port' key",
                      self.launch("--port", "8080", success=False).stderr)

    def test_running_sandbox_is_attached_and_refuses_start_flags(self):
        self.env["SANDBOX_STATE"] = "running"
        result = self.wrapper()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("Attach from a terminal", result.stdout)
        for flag in ("--update", "--host-network", "--api-keys"):
            error = self.launch(flag, success=False).stderr
            self.assertIn(f"already running, so {flag} cannot take effect", error)
            self.assertIn("agent-sandbox stop ", error)
        self.assertFalse(Path(self.env["CAPTURE"]).with_suffix(".build.json").exists())

    def test_stop_targets_the_container_a_start_names(self):
        args = self.launch()["args"]
        name = args[args.index("--name") + 1]
        self.assertRegex(name, r"^agent-sandbox-dev-host-with-spaces-[0-9a-f]{8}$")
        self.assertIn(f"agent-sandbox.project={self.host.resolve()}", args)
        self.assertIn("agent-sandbox.profile=dev", args)
        self.assertIn("No sandbox is running", self.wrapper("stop").stdout)
        self.env["SANDBOX_STATE"] = "running"
        stopped = Path(self.env["CAPTURE"]).with_suffix(".stop")
        for profile in ("dev", "oc"):
            stopped.unlink(missing_ok=True)
            self.assertIn(f"(profile {profile})", self.wrapper("stop", "-p", profile).stdout)
            self.assertEqual(stopped.read_text(), name.replace("-dev-", f"-{profile}-"))

    def test_profile_precedence_and_project_file(self):
        project = self.host / ".agent-sandbox.toml"
        project.write_text('profile = "oc"\nports = [8080]\n')
        data = self.launch()
        self.assertIn("profile oc", data["status"])
        self.assertEqual(self.run_override(data), {"ports": ["127.0.0.1:8080:8080"]})
        data = self.launch("-p", "dev")
        self.assertIn("profile dev", data["status"])
        self.assertEqual(self.run_override(data),
                         {"ports": ["127.0.0.1:3000:3000", "127.0.0.1:8080:8080"]})
        project.write_text('network = "host"\nports = [8080]\n')
        data = self.launch()
        self.assertIn("profile dev, host networking", data["status"])
        self.assertIn("ignoring ports", data["stderr"])
        project.write_text('profile = "missing"\n')
        self.assertIn("'missing' (from .agent-sandbox.toml) does not exist",
                      self.launch(success=False).stderr)

    def test_missing_config_without_terminal(self):
        self.config.unlink()
        result = self.launch(success=False)
        self.assertIn("Run 'agent-sandbox config' in a terminal", result.stderr)

    def test_legacy_claude_key_is_opt_in(self):
        (self.host / ".claude/.credentials.json").unlink()
        self.write(self.host / ".claude/config.json", {"primaryApiKey": "legacy-secret"})
        self.env["ANTHROPIC_API_KEY"] = ""
        self.assertEqual(self.launch()["env"]["SANDBOX_ANTHROPIC_API_KEY"], "")
        data = self.launch("--api-keys")
        self.assertEqual(data["env"]["SANDBOX_ANTHROPIC_API_KEY"], "legacy-secret")

    def test_update_stamp_persists_as_agent_cache_bust(self):
        build = Path(self.env["CAPTURE"]).with_suffix(".build.json")
        self.launch()
        self.assertIn("AGENT_CACHE_BUST=0", json.loads(build.read_text()))
        self.launch("--update")
        stamp = (self.base / "cache/agent-sandbox/update-stamp").read_text().strip()
        self.launch()
        self.assertIn(f"AGENT_CACHE_BUST={stamp}", json.loads(build.read_text()))

    def test_macos_keychain_logins(self):
        keychain = json.loads(json.dumps(AGY_LOGIN))
        keychain["token"].update(refresh_token="keychain-refresh", expiry="2026-12-02T00:00:00Z")
        encoded = base64.b64encode(json.dumps(keychain).encode()).decode()
        self.executable("uname", "#!/bin/bash\necho Darwin\n")
        self.executable("security", f'''#!/bin/bash
case "$*" in
    *"-s gemini -a antigravity"*) echo 'go-keyring-base64:{encoded}' ;;
    *) echo '{{"claudeAiOauth":{{"accessToken":"keychain-oauth"}},"primaryApiKey":"secret"}}' ;;
esac
''')
        data = self.launch()
        self.assertEqual(json.loads(data["files"]["claude/credentials.json"]), {
            "claudeAiOauth": {"accessToken": "keychain-oauth"}
        })
        self.assertEqual(json.loads(data["files"]["agy/oauth-token"]), keychain)
        self.assertFalse(list(self.base.glob("agent-sandbox-auth.*")))

    @unittest.skipUnless(shutil.which("docker"), "Docker Compose is not installed")
    def test_rendered_compose_all_profiles_and_modes(self):
        docker = shutil.which("docker")
        # The fake HOME hides the compose CLI plugin; keep the real docker config.
        docker_config = os.environ.get("DOCKER_CONFIG", str(Path.home() / ".docker"))
        for mode in ("rootful", "rootless"):
            self.env["AGENT_SANDBOX_MODE"] = mode
            for profile in ("dev", "gpu"):
                with self.subTest(mode=mode, profile=profile):
                    data = self.launch("-p", profile)
                    args = data["args"][:data["args"].index("run") - 2]
                    # The per-run override lives in the wrapper's temp dir, gone by now.
                    args[-1] = str(self.base / "run.yml")
                    Path(args[-1]).write_text(data["compose"][-1])
                    result = subprocess.run([docker, *args, "config", "--format", "json"],
                                            env={**data["env"], "DOCKER_CONFIG": docker_config},
                                            capture_output=True, text=True)
                    self.assertEqual(result.returncode, 0, result.stderr)
                    rendered = json.loads(result.stdout)
                    self.assertEqual(rendered["name"], "agent-sandbox")
                    service = rendered["services"]["agent-dev"]
                    self.assertEqual(service["image"], f"agent-sandbox-{profile}")
                    self.assertEqual(service["environment"]["OPENAI_API_KEY"], "")
                    self.assertEqual(service["environment"]["ANTHROPIC_API_KEY"], "")
                    self.assertEqual(service["environment"]["CODEX_HOME"], "/home/dev/.codex")
                    mounts = {m["target"]: m for m in service["volumes"]}
                    self.assertTrue(mounts["/tmp/host-auth"]["read_only"])
                    self.assertEqual(mounts["/tmp/host-auth"]["source"], data["stage"])
                    self.assertEqual(mounts["/home/dev/.codex"]["type"], "volume")
                    self.assertEqual(mounts["/home/dev/.gemini"]["source"], "agy-config")
                    self.assertEqual(mounts["/home/dev/.cache/uv"]["source"], "uv-cache")
                    self.assertEqual(rendered["volumes"]["uv-cache"], {"name": "agent-sandbox_uv-cache"})
                    self.assertEqual("/home/dev/.cargo/target" in mounts, profile == "dev")
                    self.assertEqual(service.get("runtime"), "nvidia" if profile == "gpu" else None)
                    host = mode == "rootless" or profile == "gpu"
                    self.assertEqual(service.get("network_mode"), "host" if host else None)
                    self.assertEqual([p["host_ip"] for p in service.get("ports", [])],
                                     [] if host else ["127.0.0.1"])

    def run_entrypoint(self, host_login, persisted=None, api_keys="false", setup=False, config=None,
                       agents="codex", opencode_config=None):
        sandbox = self.base / "container"
        sandbox.mkdir(exist_ok=True)
        for directory in ("home/dev/.codex", "home/dev/.config/opencode", "run/user", "tmp", "etc"):
            (sandbox / directory).mkdir(parents=True, exist_ok=True)
        staged = sandbox / "tmp/host-auth"
        if host_login is not None:
            self.write(staged / "codex/auth.json", host_login)
        if persisted is not None:
            self.write(sandbox / "home/dev/.codex/auth.json", persisted)
        (sandbox / "home/dev/.codex/local.config.toml").write_text(CONFIG)
        (sandbox / "home/dev/.codex/history.jsonl").write_text("sandbox history\n")
        if config is not None:
            (sandbox / "home/dev/.codex/config.toml").write_text(config)
        if opencode_config is not None:
            (sandbox / "home/dev/.config/opencode/opencode.json").write_text(opencode_config)
        if setup:
            destination = staged / "codex/setup"
            auth.stage_codex_setup(self.setup, destination / "codex", api_keys == "true")
            shutil.copytree(self.host / ".agents", destination / "agents")
        for command in ("chown", "setfacl"):
            self.executable(command, "#!/bin/bash\nexit 0\n")
        self.executable("gosu", '#!/bin/bash\nprintf "%s\\n" "$*" >> "$GOSU_LOG"\n')
        script = (ROOT / "entrypoint.sh").read_text()
        for prefix in ("/home/dev", "/opt/", "/workspace/", "/tmp/host-", "/run/user", "/etc/asound.conf"):
            script = script.replace(prefix, str(sandbox) + prefix)
        script = script.replace("/usr/local/lib/agent-sandbox/prepare-auth.py", str(ROOT / "prepare-auth.py"))
        result = subprocess.run(["bash", "-c", script, "entrypoint", "the-session"],
                                env={**self.env, "SANDBOX_AGENTS": agents, "SANDBOX_API_KEYS": api_keys,
                                     "AGENT_SANDBOX_NO_MPS": "1",
                                     "GOSU_LOG": str(self.base / "gosu.log")},
                                capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        return sandbox / "home/dev/.codex/auth.json"

    def test_entrypoint_copies_codex_login_and_setup(self):
        path = self.run_entrypoint(auth.filter_auth("codex", LOGIN), setup=True)
        self.assertEqual(json.loads(path.read_text())["tokens"], LOGIN["tokens"])
        self.assertEqual(path.stat().st_mode & 0o777, 0o600)
        calls = (self.base / "gosu.log").read_text()
        self.assertNotIn("mcp", calls)
        self.assertIn("dev the-session", calls)
        self.assertEqual(tomllib.loads((path.parent / "config.toml").read_text())["profile"], "work")
        self.assertEqual((path.parent / "AGENTS.md").read_text(), "Personal instructions\n")
        self.assertTrue(os.access(path.parent / "skills/linked/helper.sh", os.X_OK))
        self.assertEqual((path.parent.parent / ".agents/skills/example/SKILL.md").read_text(), "Shared skill\n")
        self.assertEqual((path.parent / "history.jsonl").read_text(), "sandbox history\n")

    def test_entrypoint_sets_up_every_installed_agent(self):
        home = self.base / "container/home/dev"
        staged = self.base / "container/tmp/host-auth"
        self.write(staged / "claude/credentials.json", {"claudeAiOauth": {"accessToken": "host"}})
        self.write(staged / "claude/claude.json", {"theme": "dark"})
        # An empty staged login means the host has none: the sandbox's own login stays.
        (staged / "opencode").mkdir(parents=True)
        (staged / "opencode/auth.json").write_text("")
        self.write(home / ".local/share/opencode/auth.json", {"sandbox": "login"})
        self.write(staged / "agy/oauth-token", AGY_LOGIN)
        self.write(staged / "agy/settings.json", {"colorScheme": "dark"})
        for name in ("onboarding.json", "mcp_config.json"):
            (staged / "agy" / name).write_text("")
        agy = home / ".gemini/antigravity-cli"
        self.write(agy / "settings.json", {"model": "sandbox-model", "modelProvider": "gemini"})
        self.write(agy / "cache/onboarding.json", {"onboardingComplete": True})
        self.run_entrypoint(auth.filter_auth("codex", LOGIN), agents="claude opencode codex agy")
        self.assertEqual(json.loads((agy / "antigravity-oauth-token").read_text()), AGY_LOGIN)
        self.assertEqual((agy / "antigravity-oauth-token").stat().st_mode & 0o777, 0o600)
        self.assertEqual(json.loads((agy / "settings.json").read_text()), {
            "model": "sandbox-model", "colorScheme": "dark", "toolPermission": "always-proceed",
            "allowNonWorkspaceAccess": True, "trustedWorkspaces": ["/workspace/project"]})
        self.assertEqual(json.loads((agy / "cache/onboarding.json").read_text()), {"onboardingComplete": True})
        # The same host login does not replace a login made in the sandbox since;
        # a forwarded Gemini API key, and only that, selects the API-key provider.
        self.write(agy / "antigravity-oauth-token", {"sandbox": "login"})
        self.env["GEMINI_API_KEY"] = "environment-gemini-secret"
        self.run_entrypoint(None, agents="agy", api_keys="true")
        self.assertEqual(json.loads((agy / "settings.json").read_text())["modelProvider"], "gemini")
        self.assertEqual(json.loads((agy / "antigravity-oauth-token").read_text()), {"sandbox": "login"})
        relogin = json.loads(json.dumps(AGY_LOGIN))
        relogin["token"]["refresh_token"] = "new-host-login"
        self.write(staged / "agy/oauth-token", relogin)
        self.run_entrypoint(None, agents="agy")
        self.assertEqual(json.loads((agy / "antigravity-oauth-token").read_text()), relogin)
        self.assertIn("host", (home / ".claude/.credentials.json").read_text())
        config = json.loads((home / ".claude.json").read_text())
        self.assertEqual(config["theme"], "dark")
        self.assertTrue(config["projects"][str(self.base / "container") + "/workspace/project"]
                        ["hasTrustDialogAccepted"])
        self.assertEqual(json.loads((home / ".local/share/opencode/auth.json").read_text()),
                         {"sandbox": "login"})
        self.assertIn("oauth-access", (home / ".codex/auth.json").read_text())

    def test_entrypoint_removes_stale_codex_playwright_mcp(self):
        self.run_entrypoint(None, config='[mcp_servers.playwright]\ncommand = "playwright-mcp"\n')
        self.assertIn("codex mcp remove playwright", (self.base / "gosu.log").read_text())

    def test_entrypoint_keeps_other_codex_playwright_mcp(self):
        self.run_entrypoint(None, config='[mcp_servers.playwright]\ncommand = "npx"\n')
        self.assertNotIn("mcp remove", (self.base / "gosu.log").read_text())

    def test_entrypoint_removes_stale_opencode_playwright_mcp(self):
        # Shaped like `opencode mcp add` output, trailing comma included.
        self.run_entrypoint(None, agents="opencode", opencode_config="""{
  "model": "keep-me",
  "mcp": {
    "playwright": {"type": "local", "command": ["playwright-mcp", "--headless"]},
    "other": {"type": "local", "command": ["other-mcp"]}
  },
}""")
        config = json.loads((self.base / "container/home/dev/.config/opencode/opencode.json").read_text())
        self.assertEqual(config["model"], "keep-me")
        self.assertEqual(list(config["mcp"]), ["other"])

    def test_entrypoint_keeps_sandbox_login_without_host_login(self):
        path = self.run_entrypoint(None, persisted=LOGIN)
        self.assertEqual(json.loads(path.read_text())["tokens"], LOGIN["tokens"])
        self.assertNotIn("OPENAI_API_KEY", json.loads(path.read_text()))
        config = (path.parent / "local.config.toml").read_text()
        self.assertEqual(tomllib.loads(config)["profile"], "work")
        self.assertNotIn("secret", config)

    def test_entrypoint_removes_old_api_only_auth_without_opt_in(self):
        path = self.run_entrypoint(None, persisted={"OPENAI_API_KEY": "secret"})
        self.assertFalse(path.exists())

    def test_entrypoint_api_key_login_requires_opt_in(self):
        self.run_entrypoint(LOGIN, api_keys="true")
        calls = (self.base / "gosu.log").read_text()
        self.assertIn('codex -c cli_auth_credentials_store="file" login --with-api-key', calls)
        self.assertNotIn("environment-openai-secret", calls)


if __name__ == "__main__":
    unittest.main()
