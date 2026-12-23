"""Every setting config.py reads from the environment is listed in .env.example."""

import re
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


class EnvExampleTest(unittest.TestCase):
    def test_every_setting_is_in_the_example(self):
        used = set(re.findall(r"""(?:environ\.get|own_secret)\(\s*["']([A-Z][A-Z0-9_]*)""", (ROOT / "config.py").read_text()))
        listed = re.findall(r"^#? ?([A-Z][A-Z0-9_]*)=", (ROOT / ".env.example").read_text(), re.M)

        self.assertIn("JWT_SECRET_KEY", used)
        self.assertEqual(sorted(used - set(listed)), [], "Add these to .env.example")
        self.assertEqual(sorted({key for key in listed if listed.count(key) > 1}), [], "Listed twice in .env.example")
