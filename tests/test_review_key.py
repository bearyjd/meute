"""The `review:` opt-in key (PRP-004 phase 4, R2): where it is refused."""
import os
import sys
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "lib"))
import manifest  # noqa: E402


class ReviewKeyTest(unittest.TestCase):
    def test_ticket_rejects_review(self):
        with self.assertRaisesRegex(manifest.ManifestError, r"\.review: set per repo"):
            manifest.checked_ticket("repos.r.tickets[T-1]", {"id": "T-1", "review": True})

    def test_ticket_id_rejects_control_characters(self):
        for bad in ("T\t1", "T\n1", "T\x001"):
            with self.assertRaisesRegex(manifest.ManifestError, r"\.id: must not contain control"):
                manifest.checked_ticket("w", {"id": bad})

    def test_plain_ticket_ids_pass(self):
        manifest.checked_ticket("w", {"id": "NL-14", "title": "x"})


if __name__ == "__main__":
    unittest.main()
