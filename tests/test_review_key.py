"""The `review:` opt-in key (PRP-004 phase 4, R2): where it is refused."""
import os
import sys
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "lib"))
import manifest  # noqa: E402

TIERS = {"tier3": {}, manifest.REVIEW_TIER: {}}


def sections(review, ticket_id="T-1", community=()):
    repo = {"name": "r", "tickets": [{"id": ticket_id}]}
    if review is not None:
        repo["review"] = review
    return {"triage": [], "repos": [repo], "community": [{"name": name} for name in community]}


class ReviewKeyTest(unittest.TestCase):
    def test_ticket_rejects_review(self):
        with self.assertRaisesRegex(manifest.ManifestError, r"\.review: set per repo"):
            manifest.checked_ticket("repos.r.tickets[T-1]", {"id": "T-1", "review": True})

    def test_opted_in_repo_needs_the_review_tier(self):
        with self.assertRaisesRegex(manifest.ManifestError, "tiers.tier3-review: required"):
            manifest.checked_review_optin(sections(True), {}, {"tier3": {}})

    def test_opted_in_repo_refuses_an_id_that_cannot_be_a_row_key(self):
        for bad in ("T\t1", "T\n1", "T\x001", "T\x7f1", "T\\0551"):
            with self.assertRaisesRegex(manifest.ManifestError, "no control character or backslash"):
                manifest.checked_review_optin(sections(True, bad), {}, TIERS)

    def test_opted_in_repo_refuses_such_an_id_from_the_machine_tickets(self):
        with self.assertRaisesRegex(manifest.ManifestError, "no control character or backslash"):
            manifest.checked_review_optin(sections(True), {"r": [{"id": "M\t2"}]}, TIERS)

    def test_opted_in_repo_refuses_a_community_entry_of_its_name(self):
        with self.assertRaisesRegex(manifest.ManifestError, "also named 'r'"):
            manifest.checked_review_optin(sections(True, community=("r",)), {}, TIERS)

    def test_opted_in_repo_with_plain_ids_passes(self):
        manifest.checked_review_optin(sections(True, "NL-14", community=("other",)), {}, TIERS)

    def test_nothing_is_checked_when_no_repo_opts_in(self):
        for review in (None, False):
            manifest.checked_review_optin(
                sections(review, "T\t\\1", community=("r",)), {"r": [{"id": "M\t2"}]}, {})
        manifest.checked_ticket("w", {"id": "T\t\\1", "title": "x"})


if __name__ == "__main__":
    unittest.main()
