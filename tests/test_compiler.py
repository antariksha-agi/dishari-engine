"""Compiler tests.

Run:  python -m unittest discover tests      (or: python -m pytest tests, once pytest is installed)
The JS-11 test calls the Groq API, so it needs GROQ_API_KEY in .env and network access.
"""

import os
import sys
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT / "dishari"))

from dotenv import load_dotenv  # noqa: E402

import compiler  # noqa: E402

load_dotenv(REPO_ROOT / ".env")


@unittest.skipUnless(os.getenv("GROQ_API_KEY"), "needs GROQ_API_KEY (calls the LLM)")
class TestExpiredRule(unittest.TestCase):
    """JS-11 (NHDP) ended 2026-03-31. The compiler must carry that date into the envelope.

    Only metadata is checked here, never the rule tree. Date-blocking itself is
    tested in evaluate() with a hand-written envelope.
    """

    def test_js11_metadata_from_index(self):
        row = compiler.load_index_row("JS-11")
        envelope = compiler.compile_source("JS-11")

        self.assertIsNotNone(envelope, "compile_source('JS-11') failed; see printed error")
        self.assertEqual(envelope["valid_to"], "2026-03-31")
        self.assertEqual(envelope["scheme_id"], row["scheme_key"])


if __name__ == "__main__":
    unittest.main()
