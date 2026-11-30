"""The account-wide gh-triage entry: opt-in, first in the queue, claude only, and
given nothing to act with, since what it reads is other people's text."""

import copy
import json
import os
import re
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "lib"))
import manifest  # noqa: E402
import report  # noqa: E402
import run_selections  # noqa: E402

ENTRY = {"name": "github", "tasks": ["gh-triage"]}


def load():
    return manifest.load(str(ROOT / "repos.yaml"))


def enabled(**entry):
    data = load()
    data["triage"] = [{**copy.deepcopy(ENTRY), **entry}]
    return data


def repo(name="demo", tasks=("lint-sweep",)):
    return {"name": name, "path": str(ROOT), "spec": "demo", "tasks": list(tasks)}


def queue(data, slot="daily", root=ROOT):
    return manifest.build_queue(data, slot, str(root))


class TriageQueueTest(unittest.TestCase):
    def refused(self, data, message):
        for slot in manifest.VALID_SLOTS:
            with self.assertRaisesRegex(manifest.ManifestError, message):
                queue(data, slot)

    def test_inert_by_default(self):
        self.assertNotIn("triage", load())
        for slot in manifest.VALID_SLOTS:
            self.assertFalse([e for e in queue(load(), slot) if e["task"] == "gh-triage"])

    def test_triage_entry_leads_the_queue(self):
        data = enabled()
        data["repos"] = [repo()]
        keys = [entry["key"] for entry in queue(data)]
        self.assertEqual(keys[:2], ["github/gh-triage", "demo/lint-sweep"])

    def test_the_model_gets_file_reads_and_nothing_else(self):
        entry = queue(enabled())[0]
        self.assertEqual(
            {key: entry[key] for key in ("tools", "permission_mode", "allowed_tools",
                                         "writes_code", "runtime", "engine", "collect")},
            {"tools": "Read,Grep,Glob", "permission_mode": "dontAsk", "allowed_tools": "",
             "writes_code": False, "runtime": "host", "engine": "claude", "collect": "github"})
        self.assertEqual(entry["path"], str(ROOT))

    def test_daily_slot_only(self):
        self.assertEqual(load()["tasks"]["gh-triage"]["slots"], ["daily"])
        self.assertEqual(queue(enabled(), "weekly"), [])

    def test_only_a_collecting_entry_carries_the_key(self):
        data = enabled()
        data["repos"] = [repo()]
        self.assertNotIn("collect", queue(data)[1])

    def test_a_collecting_tier_cannot_be_given_anything_to_act_with(self):
        for change in ({"tools": "Read,Grep,Glob,Bash"}, {"tools": "Read,Edit,Write"},
                       {"tools": "Read,WebFetch"}, {"permission_mode": "acceptEdits"},
                       {"permission_mode": "bypassPermissions"}, {"writes_code": True},
                       {"allowed_tools": "Bash(gh:*)"}, {"allowed_tools": "Read(//**)"},
                       {"collect": "gitlab"}):
            with self.subTest(change):
                data = enabled()
                data["tiers"]["tier2-triage"].update(change)
                self.refused(data, r"tiers\.tier2-triage")
        data = enabled()
        del data["tiers"]["tier2-triage"]["runtime"]
        data["tiers"]["tier2-triage"]["network"] = "proxied"
        self.refused(data, r"tiers\.tier2-triage\.collect")
        data = enabled()
        data["tasks"]["gh-triage"]["allowed_tools"] = "Bash(gh:*)"
        self.refused(data, r"tasks\.gh-triage\.allowed_tools")

    def test_a_shell_tier_from_an_older_manifest_is_refused(self):
        data = enabled()
        data["tiers"]["tier2-triage"] = {
            "tools": "Read,Grep,Glob,Bash", "permission_mode": "dontAsk", "writes_code": False,
            "allowed_tools": "Bash(gh repo view:*)", "runtime": "host"}
        self.refused(data, r"tiers\.tier2-triage\.allowed_tools: gh and unrestricted Bash")
        data["tiers"]["tier2-triage"]["allowed_tools"] = "Bash(git status:*)"
        self.refused(data, "does not declare collect: github")

    def test_triage_rejects_undeclared_task(self):
        self.refused(enabled(tasks=["nope"]), "undeclared task")

    def test_triage_takes_account_wide_tasks_only(self):
        for task in ("lint-sweep", "gen-tests", "audit-security", "scout", "draft-ticket"):
            with self.subTest(task):
                self.refused(enabled(tasks=["gh-triage", task]), "is not account-wide")

    def test_an_account_wide_task_runs_only_under_triage(self):
        data = load()
        data["repos"] = [repo(tasks=["gh-triage"])]
        self.refused(data, "runs only under triage")

    def test_triage_entry_fields_that_are_refused(self):
        for field, value in (("tickets", [{"id": 1, "specced": True}]), ("tickets", []),
                             ("allowed_tools", "Bash(gh:*)"), ("runtime", "container"),
                             ("runtime", None),
                             ("image", {"tag": "agent-github:gabc",
                                        "digest": "sha256:" + "0" * 64})):
            with self.subTest(field=field, value=value):
                self.refused(enabled(**{field: value}), rf"triage\.github\.{field}")

    def test_machine_tickets_for_a_triage_entry_are_refused(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            (root / "tasks").symlink_to(ROOT / "tasks", target_is_directory=True)
            (root / "state").mkdir()
            (root / "state" / "tickets.yaml").write_text(
                "tickets:\n  github:\n    - {id: GI-1, title: t, specced: true}\n")
            with self.assertRaisesRegex(manifest.ManifestError, "tickets are not allowed"):
                queue(enabled(), root=root)

    def test_container_default_does_not_reach_a_triage_entry(self):
        data = enabled()
        data["defaults"]["runtime"] = "container"
        self.assertEqual(queue(data)[0]["runtime"], "host")

    def test_engine_is_pinned_to_claude(self):
        data = enabled()
        data["defaults"]["engine"] = "codex"
        self.assertEqual(queue(data)[0]["engine"], "claude")
        del data["tasks"]["gh-triage"]["engine"]
        self.refused(data, "must run on engine: claude")
        data = enabled()
        data["tasks"]["gh-triage"]["engine"] = "codex"
        self.refused(data, "must run on engine: claude")

    def test_name_cannot_collide_across_sections(self):
        data = enabled()
        data["repos"] = [repo("github")]
        self.refused(data, "already used under repos or community")
        data = enabled()
        data["community"] = [{**repo("github", ["scout"]), "repo": "o/r",
                              "etiquette": "etiquette/example-project.yaml"}]
        self.refused(data, "already used under repos or community")

    def test_never_staged_by_a_plan_even_without_portfolio_false(self):
        data = load()
        task = dict(data["tasks"]["gh-triage"])
        del task["portfolio"]
        self.assertEqual(manifest.plan_task_class(task, data["tiers"]["tier2-triage"]),
                         "enrollment")


class PinnedAccountFieldTest(unittest.TestCase):
    """`account:` names the gh login account-wide triage runs as."""

    def refusal(self, data):
        with self.assertRaises(manifest.ManifestError) as caught:
            queue(data)
        return str(caught.exception)

    def test_a_pinned_entry_carries_the_login_as_written(self):
        for login in ("me", "Me-Too", "123", "name_corp", "a" * 39):
            with self.subTest(login):
                self.assertEqual(queue(enabled(account=login))[0]["account"], login)

    def test_an_entry_without_the_field_reads_as_before(self):
        data = enabled()
        data["repos"] = [repo()]
        for entry in queue(data):
            self.assertNotIn("account", entry)

    def test_a_value_that_is_not_a_login_is_refused(self):
        for value in (None, "", 123, True, ["me"], {"login": "me"}, "-me", "--user", "a b",
                      "owner/name", "me@github.com", "me\n", "name[bot]", "a" * 40):
            with self.subTest(value=value):
                self.assertIn("triage.github.account: must be a GitHub login",
                              self.refusal(enabled(account=value)))

    def test_a_pasted_token_is_refused_and_not_echoed(self):
        # The length of a classic token: one more than a login may have.
        pasted = "gho_" + "Z" * 36
        self.assertNotIn(pasted, self.refusal(enabled(account=pasted)))

    def test_refused_on_repos_and_community_entries(self):
        data = enabled()
        data["repos"] = [{**repo(), "account": "me"}]
        self.assertIn("repos.demo.account: allowed on a triage entry only", self.refusal(data))
        data = enabled()
        data["community"] = [{**repo("oss", ["scout"]), "repo": "o/r", "account": "me",
                              "etiquette": "etiquette/example-project.yaml"}]
        self.assertIn("community.oss.account: allowed on a triage entry only",
                      self.refusal(data))

    def test_a_pin_anywhere_else_is_refused(self):
        places = {
            "account": lambda d: d,
            "defaults.account": lambda d: d.setdefault("defaults", {}),
            "tiers.tier2-triage.account": lambda d: d["tiers"]["tier2-triage"],
            "tasks.gh-triage.account": lambda d: d["tasks"]["gh-triage"],
        }
        for where, place in places.items():
            with self.subTest(where):
                data = enabled()
                place(data)["account"] = "me"
                self.assertIn(f"{where}: allowed on a triage entry only", self.refusal(data))
        data = enabled()
        data["repos"] = [{**repo(), "tickets": [{"id": 1, "account": "me"}]}]
        self.assertIn("account: allowed on a triage entry only", self.refusal(data))

    def test_a_pin_hidden_deeper_is_refused(self):
        for where, change in (
                ("policy.account", lambda d: d["policy"].update(account="me")),
                ("x-note.account", lambda d: d.update({"x-note": {"account": "me"}}))):
            with self.subTest(where):
                data = enabled()
                change(data)
                self.assertIn(f"{where}: allowed on a triage entry only", self.refusal(data))

    def test_any_key_written_twice_is_refused_and_a_merge_override_is_not(self):
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "repos.yaml"
            for text in ("version: 1\ndefaults: {account: work}\ndefaults: {model: x}\n",
                         "version: 1\npolicy:\n  a: 1\n  a: 2\n"):
                path.write_text(text)
                with self.assertRaisesRegex(manifest.ManifestError, "set more than once"):
                    manifest.load(str(path))
            path.write_text("version: 1\nx: &a {model: one, engine: claude}\n"
                            "y: &b {<<: *a, model: two}\nz: {<<: *b, model: three}\n")
            self.assertEqual(manifest.load(str(path))["z"],
                             {"model": "three", "engine": "claude"})

    def test_an_unknown_triage_key_is_refused(self):
        self.assertIn("triage.github.acount: unknown field - did you mean account:?",
                      self.refusal(enabled(acount="me")))
        self.assertIn("triage.github.push: unknown field on a triage entry",
                      self.refusal(enabled(push=True)))

    def test_yaml_cannot_silently_replace_or_drop_a_pin(self):
        texts = (
            "version: 1\ntriage:\n  - name: github\n    account: me\ntriage: []\n",
            "version: 1\nx: &a {account: one}\ntriage:\n  - name: github\n"
            "    <<: *a\n    account: two\n",
            "version: 1\nx: &a {account: one}\ny: &b {account: two}\ntriage:\n"
            "  - name: github\n    <<: [*a, *b]\n",
        )
        for text in texts:
            with self.subTest(text=text), tempfile.TemporaryDirectory() as temp:
                path = Path(temp) / "repos.yaml"
                path.write_text(text)
                with self.assertRaisesRegex(manifest.ManifestError, "set more than once"):
                    manifest.load(str(path))

    def test_a_misspelt_pin_and_worktree_files_are_refused(self):
        for field in ("accounts", "Account", "account_name"):
            self.assertIn("did you mean account:?", self.refusal(enabled(**{field: "me"})))
        self.assertIn("triage.github.worktree_files: not allowed",
                      self.refusal(enabled(worktree_files=[".gh/hosts.yml"])))

    def test_a_pin_written_twice_is_refused(self):
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "repos.yaml"
            path.write_text("version: 1\ntriage:\n  - name: github\n"
                            "    account: me\n    account: someone-else\n")
            with self.assertRaisesRegex(manifest.ManifestError, "set more than once"):
                manifest.load(str(path))

    def test_the_commented_example_pins_an_account_and_validates(self):
        text = (ROOT / "repos.yaml").read_text()
        (block,) = re.findall(r"^# triage:\n(?:#   .*\n)+", text, re.M)
        example = yaml.safe_load("".join(line[2:] for line in block.splitlines(True)))
        data = load()
        data["triage"] = example["triage"]
        self.assertEqual(queue(data)[0]["account"], example["triage"][0]["account"])


class ReadmeEnrollmentTest(unittest.TestCase):
    """A private manifest is standalone, so the README has to carry every declaration."""

    def blocks(self):
        text = (ROOT / "README.md").read_text()
        section = text.split("\n## Early GitHub triage\n")[1].split("\n## ")[0]
        return re.findall(r"```yaml\n(.*?)```", section, re.S)

    def test_an_older_private_manifest_validates_after_following_the_readme(self):
        old = load()
        del old["tiers"]["tier2-triage"]
        del old["tasks"]["gh-triage"]
        old["repos"] = [repo()]
        text = yaml.safe_dump(old, sort_keys=False)
        # Paste each block where the README says: the indented ones directly
        # under their mapping, the triage: entry at the top level.
        for block in self.blocks():
            for mapping, name in (("tiers", "tier2-triage"), ("tasks", "gh-triage")):
                if block.startswith(f"  {name}:\n"):
                    text = text.replace(f"\n{mapping}:\n", f"\n{mapping}:\n{block}", 1)
                    break
            else:
                text += block
        merged = yaml.safe_load(text)
        for slot in manifest.VALID_SLOTS:
            queue(merged, slot)
        self.assertEqual(queue(merged)[0]["key"], "github/gh-triage")
        # The example pins an account, which the README recommends.
        self.assertIn("account", queue(merged)[0])
        # And they say what the shipped manifest says, prose aside.
        shipped = load()
        shipped["tiers"]["tier2-triage"].pop("description")
        for mapping, name in (("tiers", "tier2-triage"), ("tasks", "gh-triage")):
            self.assertEqual(merged[mapping][name], shipped[mapping][name])


class TriageCliTest(unittest.TestCase):
    """The commands that read the manifest beside the runner."""

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name) / "meute"
        (self.root / "state").mkdir(parents=True, mode=0o700)
        for name in ("bin", "lib", "tasks"):
            (self.root / name).symlink_to(ROOT / name, target_is_directory=True)
        self.manifest = self.root / "repos.local.yaml"
        self.write(enabled())

    def write(self, data):
        self.manifest.write_text(yaml.safe_dump(data, sort_keys=False))

    def env(self, **extra):
        env = {k: v for k, v in os.environ.items() if not k.startswith("MEUTE_")}
        env.update(PYTHONDONTWRITEBYTECODE="1", MEUTE_SCOPE="off", **extra)
        return env

    def test_add_repo_refuses_the_triage_name(self):
        payload = json.dumps({"name": "github", "path": str(self.root), "spec": "s",
                              "tasks": ["lint-sweep"]})
        before = self.manifest.read_text()
        done = subprocess.run(
            [sys.executable, str(self.root / "lib" / "manifest.py"), "add-repo",
             str(self.manifest), payload], env=self.env(), capture_output=True, text=True,
            timeout=60)
        self.assertEqual(done.returncode, 2, done.stdout)
        self.assertIn("already configured under triage", done.stderr)
        self.assertEqual(self.manifest.read_text(), before)

    def test_discover_is_told_which_tasks_are_account_wide(self):
        done = subprocess.run(
            [sys.executable, str(self.root / "lib" / "manifest.py"), "list-tasks",
             str(self.manifest)], env=self.env(), capture_output=True, text=True, timeout=60,
            check=True)
        wide = [row["name"] for row in map(json.loads, done.stdout.splitlines())
                if row["account_wide"]]
        self.assertEqual(wide, ["gh-triage"])

    def test_select_answers_with_a_rejection_code(self):
        (self.root / "state" / "fleet-writes.enabled").write_text(
            json.dumps({"m2_ack": True, "selftest": {"ok": True}}))
        for number, (task, slot, code) in enumerate((
                ("gh-triage", "daily", "task-not-allowed"),
                ("gh-triage", "weekly", "slot-not-allowed"),
                ("audit-security", "daily", "task-not-allowed"))):
            with self.subTest(task=task, slot=slot):
                status, body = run_selections.stage(
                    str(self.root / "state"), str(self.manifest), repo="github", task=task,
                    slot=slot, operator="alice", key=f"key-{number:08d}", now=1_700_000_000)
                self.assertEqual((status, body["error"]), (1, code), body)
        self.assertFalse((self.root / "state" / "run-selections").exists())

    def test_select_still_stages_a_repo_beside_a_triage_entry(self):
        (self.root / "state" / "fleet-writes.enabled").write_text(
            json.dumps({"m2_ack": True, "selftest": {"ok": True}}))
        data = enabled()
        data["repos"] = [repo(tasks=["audit-security"])]
        self.write(data)
        status, body = run_selections.stage(
            str(self.root / "state"), str(self.manifest), repo="demo", task="audit-security",
            slot="daily", operator="alice", key="key-00000009", now=1_700_000_000)
        self.assertEqual(status, 0, body)

    def sourced(self, script, **env):
        return subprocess.run(["bash", "-c", f'source "$1"; {script}', "_",
                               str(self.root / "bin" / "meute")], env=self.env(**env),
                              capture_output=True, text=True, timeout=120)

    def test_timer_path_includes_gh_for_a_triage_entry(self):
        tools = self.root / "ghdir"
        tools.mkdir()
        (tools / "gh").write_text("#!/bin/sh\n")
        (tools / "gh").chmod(0o755)
        data = enabled()
        for section in (data["tiers"], data["tasks"]):
            for value in section.values():
                value.pop("allowed_tools", None)
        path = f"{tools}:{os.environ['PATH']}"
        self.write(data)
        self.assertIn(str(tools), self.sourced("unit_path_line", PATH=path).stdout.split(":"))
        del data["triage"]
        self.write(data)
        self.assertNotIn(str(tools),
                         self.sourced("unit_path_line", PATH=path).stdout.strip().split(":"))

    def test_doctor_counts_a_triage_only_fleet(self):
        stub = self.root / "stub"
        stub.mkdir()
        (stub / "claude").write_text(
            '#!/bin/sh\necho \'{"loggedIn":true,"authMethod":"claude.ai",'
            '"subscriptionType":"max"}\'\n')
        (stub / "codex").write_text("#!/bin/sh\necho 'Logged in using ChatGPT'\n")
        for tool in stub.iterdir():
            tool.chmod(0o755)
        done = self.sourced("cmd_doctor || true", HOME=str(self.root),
                            XDG_CONFIG_HOME=str(self.root / "config"),
                            PATH=f"{stub}:{os.environ['PATH']}",
                            MEUTE_CLAUDE_QUOTA_CMD="echo 100", MEUTE_CODEX_QUOTA_CMD="echo 100")
        self.assertNotIn("no projects configured", done.stdout)
        self.assertIn("1 account-wide triage entry", done.stdout)
        self.assertIn("next: github/gh-triage", done.stdout)


class TemplateContractTest(unittest.TestCase):
    def setUp(self):
        self.text = (ROOT / "tasks" / "gh-triage.md").read_text()

    def sample(self):
        return re.search(r"```markdown\n(.*?)\n```", self.text, re.S).group(1)

    def test_renders_with_what_the_runner_supplies(self):
        names = set(re.findall(r"\{\{([A-Z0-9_]+)\}\}", self.text))
        self.assertEqual(names, {"DATE", "REPO_PATH", "REPORT_PATH"})

    def test_asks_for_no_command_and_no_action_meute_cannot_take(self):
        for phrase in ("`gh ", "--jq", "broken main", "promote"):
            self.assertNotIn(phrase, self.text)
        self.assertIn("untrusted", self.text)

    def test_the_sample_finding_parses_as_the_inbox_reads_it(self):
        body = self.sample()
        self.assertTrue(report.has_findings_section(body))
        (finding,) = report.parse_findings(body)
        self.assertEqual(finding["severity"], "HIGH")
        self.assertTrue(finding["location"].startswith("octo/widgets#12 "))
        self.assertEqual(report.fingerprint("github", finding["location"], "a", True),
                         report.fingerprint("github", "octo/widgets#12", "b", True))


if __name__ == "__main__":
    unittest.main()
