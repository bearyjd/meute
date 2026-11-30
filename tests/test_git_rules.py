"""Allow rules name only harmless git subcommands: others approve --output."""

import sys
import unittest
from pathlib import Path

import yaml

SOURCE = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(SOURCE / "lib"))
import manifest  # noqa: E402


def stock():
    data = yaml.safe_load((SOURCE / "repos.yaml").read_text())
    data["repos"] = [{"name": "demo", "path": str(SOURCE), "spec": "demo",
                      "tasks": ["lint-sweep"]}]
    return data


class GitRuleTest(unittest.TestCase):
    def queue(self, data):
        return manifest.build_queue(data, "daily", str(SOURCE))

    def test_no_stock_allow_list_covers_them(self):
        data = stock()
        for section in ("tiers", "tasks"):
            for name, item in data[section].items():
                self.assertIsNone(
                    manifest.GIT_RULE.search(str(item.get("allowed_tools", ""))), name)

    def test_rules_covering_them_are_refused_everywhere(self):
        rules = ("Bash(git diff:*)", "Bash(git log:*)", "Bash(git show:*)", "Bash(git diff)",
                 "Bash(git log *)", "Bash(git:*)", "Bash(git)", "Bash(git *)", "Bash(git*)",
                 "Bash(gi*)", "Bash( git diff:*)", "Bash(/usr/bin/git log:*)",
                 "Bash(git -C x log:*)", "Bash(git --no-pager diff:*)", "Bash(git diff*)",
                 "Bash(git format-patch:*)", "Bash(git archive:*)", "Bash(ls:*) Bash(git show:*)",
                 "Bash(git d*)", "Bash(git di*:*)", "Bash(git l*)", "Bash(git s*)",
                 "Bash(git sh*)", "Bash(git status*)", "Bash(git stash:*)",
                 "Bash(git stash show:*)", "Bash(git reflog:*)", "Bash(git diff-tree:*)",
                 "Bash(git diff-index:*)", "Bash(git diff-files:*)", "Bash(git range-diff:*)",
                 "Bash(git shortlog:*)", "Bash(git bundle:*)", "Bash(git fetch:*)",
                 "Bash(git status-x:*)", "Bash(/usr/bin/gi*)", "Bash(/usr/bin/gi*:*)")
        places = (lambda d: d["tiers"]["tier1"], lambda d: d["tasks"]["lint-sweep"],
                  lambda d: d["repos"][0])
        for rule in rules:
            for place in places:
                with self.subTest(rule=rule):
                    data = stock()
                    place(data)["allowed_tools"] = rule
                    with self.assertRaisesRegex(manifest.ManifestError,
                                                "git rules other than status, ls-files and rev-parse"):
                        self.queue(data)

    def test_other_rules_are_left_alone(self):
        data = stock()
        data["tasks"]["lint-sweep"]["allowed_tools"] = (
            "Bash(git status:*) Bash(git status --short) Bash(git ls-files *) "
            "Bash(git rev-parse:*) Bash(git-cliff:*) Bash(gitleaks:*) Bash(ls:*) Bash(cat:*) "
            "Bash(~/git/tools/lint.sh:*) Bash(/home/me/git/proj/run-tests.sh:*) "
            "Bash(./scripts/git.sh:*) Bash(git/run.sh:*),Read(//home/me/git)")
        self.assertTrue(self.queue(data))


if __name__ == "__main__":
    unittest.main()
