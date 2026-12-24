"""`setup:` on a repos: entry: what the validator takes and refuses, and what the runner is handed."""
import copy
import os
import sys
import unittest

import yaml

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "lib"))
import manifest  # noqa: E402


def project(**more):
    return {"name": "r", "path": "/nowhere", "spec": "x", "tasks": [], **more}


def check(setup, key="repos", defaults=None, **more):
    data = {"defaults": defaults or {}, key: [project(setup=setup, **more)]}
    return manifest.checked_projects(data, key, {}, ROOT)


class SetupTest(unittest.TestCase):
    def refused(self, needle, *args, **kwargs):
        with self.assertRaises(manifest.ManifestError) as caught:
            check(*args, **kwargs)
        self.assertIn(needle, str(caught.exception))

    def test_accepted(self):
        for setup in ({"run": "npm ci"}, {"run": "npm ci", "test": "npm test"},
                      {"run": "npm ci", "timeout_seconds": 3600, "env": {"A_TMPDIR": "{tmp}", "N": 3, "E": ""},
                       "path": [".venv/bin", "node_modules/.bin"]}):
            check(copy.deepcopy(setup))

    def test_refused(self):
        run = {"run": "x"}
        for needle, setup in (
                ("must be a mapping", "npm ci"), ("must be a mapping", None),
                ("setup.run: required", {}), ("setup.run: required", {"run": "  "}), ("setup.run: required", {"run": ["a"]}),
                ("setup.comand: unknown field", {**run, "comand": "y"}),
                *(("setup.test: must be", {**run, "test": bad}) for bad in ("", "  ", None, True, ["npm", "test"])),
                *(("timeout_seconds", {**run, "timeout_seconds": bad}) for bad in (0, 3601, True, "60", 1.5)),
                ("setup.env", {**run, "env": ["A"]}), ("every name must match", {**run, "env": {"A-B": "x"}}),
                *(("one line of text", {**run, "env": {"A": bad}}) for bad in ("a\nb", "a\tb", True, None, 1.5, ["x"])),
                ("setup.path", {**run, "path": "bin"}),
                *(("relative path inside", {**run, "path": [bad]})
                  for bad in ("/bin", "../x", "a/../b", ".", "", "a:b", "-x", "a//b", 3))):
            with self.subTest(setup=setup):
                self.refused(needle, setup)

    def test_env_cannot_steer_the_engine_or_carry_a_secret(self):
        for name in ("PATH", "path", "HOME", "TMPDIR", "BASH_ENV", "NODE_OPTIONS", "LD_PRELOAD", "GIT_DIR", "XDG_CONFIG_HOME",
                     "MEUTE_X", "ANTHROPIC_BASE_URL", "CLAUDE_CONFIG_DIR", "CODEX_HOME", "OPENAI_BASE_URL",
                     "NPM_TOKEN", "MY_API_KEY", "HTTPS_PROXY", "https_proxy"):
            with self.subTest(name=name):
                self.refused(f"setup.env.{name}: not allowed", {"run": "x", "env": {name: "zebra"}})

    def test_the_refused_value_is_not_repeated(self):
        with self.assertRaises(manifest.ManifestError) as caught:
            check({"run": "x", "env": {"NPM_TOKEN": "zebra"}})
        self.assertNotIn("zebra", str(caught.exception))

    def test_only_a_host_repo(self):
        image = {"tag": "agent-r:g" + "a" * 7, "digest": "sha256:" + "a" * 64}
        self.refused("host runs only", {"run": "x"}, runtime="container", image=image)
        self.refused("setup", {"run": "x"}, key="triage")

    def test_the_entry(self):
        task, tier = {"template": "t.md"}, {"tools": "Read", "permission_mode": "dontAsk", "writes_code": False}
        entry = lambda p: manifest.build_entry("personal", p, "t", task, "x", tier, {"runtime": "host"}, ROOT)  # noqa: E731
        self.assertNotIn("setup", entry(project()))
        self.assertEqual(entry(project(setup={"run": "npm ci", "env": {"N": 3}}))["setup"],
                         {"run": "npm ci", "timeout_seconds": 900, "env": {"N": "3"}, "path": []})
        self.assertEqual(entry(project(setup={"run": "npm ci", "test": "npm test"}))["setup"]["test"], "npm test")

    def test_the_documented_example_is_valid(self):
        with open(os.path.join(ROOT, "repos.yaml"), encoding="utf-8") as handle:
            lines = handle.read().split("\n")
        start = lines.index(next(line for line in lines if line.startswith("#   setup:")))
        block = [lines[start]]
        for line in lines[start + 1:]:
            if not line.startswith("#    "):
                break
            block.append(line)
        check(yaml.safe_load("\n".join(line[4:] for line in block))["setup"])


if __name__ == "__main__":
    unittest.main()
