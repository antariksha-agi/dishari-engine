"""Compiler tests.

Run:  python -m unittest discover tests      (or: python -m pytest tests, once pytest is installed)
The JS-11 test calls the live Groq API. It runs only when RUN_LIVE_LLM_TESTS=1, and then needs
GROQ_API_KEY (environment or .env) and network access. A key alone never triggers it.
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


@unittest.skipUnless(
    os.getenv("RUN_LIVE_LLM_TESTS") == "1" and os.getenv("GROQ_API_KEY"),
    "live LLM test: set RUN_LIVE_LLM_TESTS=1 and GROQ_API_KEY to run",
)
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
