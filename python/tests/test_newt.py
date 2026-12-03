"""Run with the pinned NewtUI and Newt Agent Python bindings installed."""

import tempfile
import unittest
from pathlib import Path

from monitor_dashboard.newt import ChoiceSetting, SettingsPanel, Transcript


class NewtBindingsTest(unittest.TestCase):
    def test_settings_returns_edits_only_after_apply(self):
        glyphs = ChoiceSetting("glyphs", "Glyphs", "auto", ("auto", "ascii"))
        panel = SettingsPanel([glyphs])
        self.assertTrue(panel.rows[0].selected)
        self.assertIsNone(panel.handle("right"))
        self.assertEqual(panel.rows[0].value, "ascii")
        self.assertEqual(panel.handle("escape").changes, {})

        panel = SettingsPanel([glyphs])
        panel.handle("right")
        result = panel.handle("enter")
        self.assertEqual((result.kind, result.changes), ("apply", {"glyphs": "ascii"}))

    def test_transcript_restores_and_keeps_backend_context_separate(self):
        with tempfile.TemporaryDirectory() as temporary:
            directory = Path(temporary) / "transcript"
            transcript = Transcript(directory)
            transcript.append("You", "Is the system ready?", backend="local")
            transcript.append("Monty", "Ready.", backend="local")
            transcript.append("You", "A separate question", backend="other")
            with self.assertRaises(ValueError):
                Transcript(directory)
            transcript.close()

            restored = Transcript(directory)
            self.assertEqual(restored.messages[-1], ("You", "A separate question"))
            self.assertEqual(restored.context("local")[-1], ("Monty", "Ready."))
            self.assertEqual(restored.context("other"), [("You", "A separate question")])
            restored.clear()
            restored.close()
            self.assertEqual(Transcript(directory).messages, [])


if __name__ == "__main__":
    unittest.main()
