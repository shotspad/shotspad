"""Repository invariants: private/ never committed, RULE.md and project.json agree."""

import json
import os
import re
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
B58 = set("123456789ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz")


def read(name):
    with open(os.path.join(ROOT, name)) as fh:
        return fh.read()


class RepoTest(unittest.TestCase):
    def test_private_is_ignored(self):
        lines = [line.strip() for line in read(".gitignore").splitlines()]
        self.assertIn("private/", lines)

    def test_suffix_is_chosen_and_valid(self):
        suffix = json.loads(read("project.json"))["suffix"]
        self.assertEqual(len(suffix), 4, "choose SUFFIX before the first real job")
        self.assertTrue(set(suffix) <= B58, f"{suffix!r} has characters outside base58")

    def test_rule_names_the_same_suffix(self):
        suffix = json.loads(read("project.json"))["suffix"]
        row = re.search(r"\| `SUFFIX` \| `([^`]*)`", read("RULE.md"))
        self.assertIsNotNone(row)
        self.assertEqual(row.group(1), suffix)

    def test_no_forbidden_wording(self):
        # Honesty constraint: the coins are not quantum-resistant in any sense.
        for name in ("README.md",):
            text = read(name).lower()
            for phrase in ("quantum-proof", "quantum proof", "quantum-safe", "quantum safe", "quantum-resistant"):
                self.assertNotIn(phrase, text, f"{name} says {phrase!r}")


if __name__ == "__main__":
    unittest.main()
