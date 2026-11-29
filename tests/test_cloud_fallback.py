#!/usr/bin/env python3
"""Offline checks of the file classifier quota fallback."""

import sys
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_models_and_files import models  # noqa: E402


class FallbackTest(unittest.TestCase):
    def test_quota_retries_the_same_batch(self):
        items = [("example.pdf", "text")]
        question = object()
        with (
            patch.object(models, "ENGINE", "claude"),
            patch.object(models, "ask_claude", side_effect=RuntimeError("usage limit reached")),
            patch.object(models, "ask_codex", return_value=[{"fichier": "example.pdf"}]) as codex,
        ):
            decisions = models.ask_cloud(items, question)
            self.assertEqual(decisions[0]["fichier"], "example.pdf")
            self.assertEqual(models.cloud_attribution(decisions[0])["engine"], "codex")
            codex.assert_called_once_with(items, question)

    def test_codex_primary_uses_compatible_fallback(self):
        with (
            patch.object(models, "ENGINE", "codex"),
            patch.dict(models.os.environ, {"AI_PROVIDER": "claude"}),
            patch.object(models, "ask_codex", side_effect=RuntimeError("usage limit reached")) as codex,
            patch.object(models, "ask_claude", return_value=[{"fichier": "example.pdf"}]) as claude,
        ):
            decisions = models.ask_cloud([], object())
        codex.assert_called_once()
        claude.assert_called_once()
        self.assertEqual(models.cloud_attribution(decisions[0])["engine"], "claude")

    def test_non_quota_failure_does_not_retry(self):
        with (
            patch.object(models, "ENGINE", "claude"),
            patch.object(models, "ask_claude", side_effect=RuntimeError("invalid configuration")),
            patch.object(models, "ask_codex") as codex,
        ):
            with self.assertRaisesRegex(RuntimeError, "invalid configuration"):
                models.ask_cloud([], object())
            codex.assert_not_called()


if __name__ == "__main__":
    unittest.main()
