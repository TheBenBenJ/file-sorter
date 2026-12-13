#!/usr/bin/env python3
"""Offline checks of the file classifier's stand-in agents (usage limit, signed out, not installed)."""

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

    def test_signed_out_agent_hands_over(self):
        expired = RuntimeError(
            "claude failed (1): Failed to authenticate: OAuth session expired and could not be refreshed"
        )
        with (
            patch.object(models, "ENGINE", "claude"),
            patch.object(models, "ask_claude", side_effect=expired),
            patch.object(models, "ask_codex", return_value=[{"fichier": "example.pdf"}]),
        ):
            decisions = models.ask_cloud([], object())
        self.assertEqual(models.cloud_attribution(decisions[0])["engine"], "codex")

    def test_missing_agent_hands_over(self):
        with (
            patch.object(models, "ENGINE", "antigravity"),
            patch.object(models, "ask_antigravity", side_effect=FileNotFoundError("/usr/local/bin/agy")),
            patch.object(models, "ask_codex", return_value=[{"fichier": "example.pdf"}]),
        ):
            decisions = models.ask_cloud([], object())
        self.assertEqual(models.cloud_attribution(decisions[0])["engine"], "codex")

    def test_failing_stand_in_hands_over_to_the_last_agent(self):
        with (
            patch.object(models, "ENGINE", "claude"),
            patch.object(models, "ask_claude", side_effect=RuntimeError("Failed to authenticate")),
            patch.object(models, "ask_codex", side_effect=RuntimeError("codex failed (1)")),
            patch.object(models, "ask_antigravity", return_value=[{"fichier": "example.pdf"}]) as antigravity,
        ):
            decisions = models.ask_cloud([], object())
        antigravity.assert_called_once()
        self.assertEqual(models.cloud_attribution(decisions[0])["engine"], "antigravity")

    def test_no_agent_answers_raises_the_selected_ones_error(self):
        with (
            patch.object(models, "ENGINE", "claude"),
            patch.object(models, "ask_claude", side_effect=RuntimeError("Failed to authenticate")),
            patch.object(models, "ask_codex", side_effect=RuntimeError("codex: usage limit reached")),
            patch.object(models, "ask_antigravity", side_effect=FileNotFoundError("agy")),
        ):
            with self.assertRaisesRegex(RuntimeError, "Failed to authenticate"):
                models.ask_cloud([], object())


if __name__ == "__main__":
    unittest.main()
