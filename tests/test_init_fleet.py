"""First-run CLI tests. Use a throwaway Meute checkout and a separate Git project."""
from concurrent.futures import ThreadPoolExecutor
import os
from pathlib import Path
import shutil
import stat
import subprocess
import tempfile
import unittest

import yaml


ROOT = Path(__file__).resolve().parents[1]


class InitTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        home = Path(tmp.name).resolve()
        self.env = {"HOME": str(home), "PATH": os.environ["PATH"]}
        self.root = home / "meute"
        self.root.mkdir()
        for name in ("bin", "lib", "tasks", "contrib", "etiquette"):
            (self.root / name).symlink_to(ROOT / name)
        for name in ("repos.yaml", ".gitignore"):
            shutil.copyfile(ROOT / name, self.root / name)
        self.target = self.root / "repos.local.yaml"
        self.git(self.root, "init", "-q")
        self.repo = home / "project space" / "demo"
        self.repo.mkdir(parents=True)
        self.git(self.repo, "init", "-q")

    def git(self, cwd, *args):
        subprocess.run(["git", *args], cwd=cwd, env=self.env, check=True, capture_output=True)

    def commit(self):
        self.git(self.repo, "-c", "user.name=Example", "-c", "user.email=test@example.invalid",
                 "commit", "--allow-empty", "-qm", "fixture")

    def init(self, *args, stdin="", ok=True):
        result = subprocess.run([self.root / "bin/meute", "init", *args], input=stdin,
                                text=True, env=self.env, cwd=self.repo, capture_output=True)
        self.assertEqual(result.returncode == 0, ok, result.stderr + result.stdout)
        self.assertNotIn("Traceback", result.stderr)
        return result.stdout if ok else result.stderr

    def test_empty_private_and_idempotent(self):
        starter = (self.root / "repos.yaml").read_bytes()
        self.assertIn("No jobs or timers started", self.init())
        self.assertEqual(self.target.read_bytes(), starter)
        self.assertEqual(stat.S_IMODE(self.target.stat().st_mode), 0o600)
        self.git(self.root, "check-ignore", "-q", "--", self.target.name)
        self.target.write_text("# private content\n")
        self.assertIn("left unchanged", self.init())
        self.assertIn("already exists", self.init("--weekly-cost", "5", ok=False))
        self.assertEqual(self.target.read_text(), "# private content\n")
        self.assertEqual((self.root / "repos.yaml").read_bytes(), starter)

    def test_concurrent_first_setup_creates_one_complete_manifest(self):
        def create(cost):
            result = subprocess.run([self.root / "bin/meute", "init", "--weekly-cost", str(cost)],
                                    cwd=self.root, env=self.env, capture_output=True)
            if result.returncode:
                self.assertIn(b"already exists", result.stderr)
            return result.returncode == 0

        with ThreadPoolExecutor(2) as pool:
            winners = list(pool.map(create, [3, 7]))
        self.assertEqual(sum(winners), 1)
        cost = yaml.safe_load(self.target.read_text())["policy"]["weekly_cost_usd"]
        self.assertEqual(cost, 3 if winners[0] else 7)
        self.assertFalse(list(self.root.glob(".repos.local.*")))

    def test_git_check_failure(self):
        (self.root / ".git").rename(self.root / "saved-git")
        (self.root / ".git").write_text("invalid git directory")
        self.assertIn("working Git checkout", self.init(ok=False))
        self.assertFalse(self.target.exists())

    def test_host_review_both_limits_and_schedule(self):
        self.commit()
        output = self.init("--repo", ".", "--engine", "codex", "--weekly-cost", "7.50",
                           "--weekly-codex-runs", "0", "--weekly-at", "Sat 09:00")
        self.assertIn("MEUTE_CODEX_QUOTA_CMD", output)
        self.assertIn("weekly --dry-run", output)
        data = yaml.safe_load(self.target.read_text())
        self.assertEqual(len(data["repos"]), 1)
        project = data["repos"][0]
        self.assertEqual(project["name"], "demo")
        self.assertEqual(project["path"], str(self.repo))
        self.assertEqual(project["tasks"], ["architecture-review"])
        self.assertEqual(project["runtime"], "host")
        self.assertEqual(project["engine"], "codex")
        policy = data["policy"]
        self.assertEqual(policy["weekly_cost_usd"], 7.5)
        self.assertEqual(policy["weekly_codex_runs"], 0)
        self.assertEqual(policy["weekly_calendar"], "Sat *-*-* 09:00:00")
        self.assertFalse((self.root / "state/fleet-writes.enabled").exists())
        self.assertFalse((self.root.parent / ".config/systemd").exists())
        subprocess.run([self.root / "bin/run.sh", "--validate"], cwd=self.root,
                       env=self.env, check=True, capture_output=True)

    def test_interactive_default_engine(self):
        self.commit()
        self.init("--interactive", stdin=".\n\n4\n3\n\n")
        data = yaml.safe_load(self.target.read_text())
        self.assertEqual(data["repos"][0]["engine"], "claude")
        self.assertEqual(data["policy"]["weekly_cost_usd"], 4)
        self.assertEqual(data["policy"]["weekly_codex_runs"], 3)

    def test_bad_inputs_leave_no_file(self):
        for flags in (("--repo", "."), ("--repo", "missing"), ("--engine", "codex"),
                      ("--weekly-cost", "0"), ("--weekly-codex-runs", "-1"),
                      ("--weekly-at", "Sun 24:00"), ("--interactive", "--repo", "."),
                      ("--interactive",)):
            with self.subTest(flags=flags):
                self.init(*flags, ok=False)
                self.assertFalse(self.target.exists())
        self.commit()
        (self.repo / "nested").mkdir()
        self.init("--repo", "nested", ok=False)
        self.init("--interactive", stdin=".\nother\n\n\n\n", ok=False)
        self.assertFalse(self.target.exists())

    def test_symlinks_override_and_missing_ignore_refused(self):
        self.target.symlink_to("missing")
        self.assertIn("link", self.init(ok=False))
        self.assertTrue(self.target.is_symlink())
        self.target.unlink()
        self.env["MEUTE_MANIFEST"] = str(self.root / "custom.yaml")
        self.assertIn("MEUTE_MANIFEST", self.init(ok=False))
        del self.env["MEUTE_MANIFEST"]
        (self.root / ".gitignore").unlink()
        self.assertIn("gitignored", self.init(ok=False))
        self.assertFalse(self.target.exists())

    def test_ignored_but_tracked_name_cannot_receive_private_data(self):
        self.target.touch()
        self.git(self.root, "add", "-f", self.target.name)
        self.target.unlink()
        self.assertIn("gitignored", self.init(ok=False))
        self.assertFalse(self.target.exists())

    def test_unsafe_checkout_name(self):
        self.commit()
        self.repo = self.repo.rename(self.repo.with_name("bad name"))
        self.assertIn("checkout name", self.init("--repo", ".", ok=False))
        self.assertFalse(self.target.exists())

    def test_modified_starter_cannot_enroll_write_task(self):
        starter = self.root / "repos.yaml"
        starter.write_text(starter.read_text().replace("writes_code: false", "writes_code: true", 1))
        self.commit()
        self.assertIn("read-only", self.init("--repo", ".", ok=False))
        self.assertFalse(self.target.exists())


if __name__ == "__main__":
    unittest.main()
