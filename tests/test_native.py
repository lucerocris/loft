import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

from loft import board, native, paths


class ProviderBoardTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        for name in ("data_dir", "config_dir"):
            mock = patch.object(paths, name, return_value=self.root / name)
            mock.start()
            self.addCleanup(mock.stop)
        try:
            self.api = native.runtime()
        except RuntimeError as exc:
            self.skipTest(str(exc))

    def setup_profile(self, provider):
        ui = Mock()
        ui.choose.return_value = 0
        ui.ask.side_effect = ["Work"] if provider in native.LOCAL else ["sample-model", "Work"]
        with patch.object(self.api, "local_models", return_value=["test-local"]):
            return native.setup(ui, provider)

    def test_native_profiles_do_not_become_claude_logins(self):
        with patch.dict(os.environ, GEMINI_API_KEY="test-placeholder"):
            cloud = self.setup_profile("gemini")
            local = self.setup_profile("ollama")
            self.assertEqual(native.status(cloud), "API key set")
            self.assertEqual(native.status(local), "Local")
            self.assertNotIn("test-placeholder", json.dumps(native.profiles()))
            self.assertFalse((paths.config_dir() / "accounts.json").exists())
            self.assertEqual((paths.config_dir() / "ai-profiles.json").stat().st_mode & 0o777, 0o600)

    def test_native_tools_stay_in_selected_task(self):
        from loft_cli import __main__ as runner
        profile = self.setup_profile("deepseek")
        one = native.create(profile, self.root, "First", "question")
        two = native.create(profile, self.root, "Second", "")
        card = next(c for c in native.cards([profile]) if c["id"] == one["id"])
        screen = Mock()
        screen.getmaxyx.return_value = (25, 80)
        screen.get_wch.side_effect = ["\r", "\x1b"]
        with patch("curses.has_colors", return_value=False), patch("curses.curs_set"), \
                patch.object(runner, "turn", return_value="answer") as turn:
            native.conversation(screen, card)
        self.assertEqual(turn.call_args.args[:4], ("deepseek", "sample-model", [], "question"))
        self.assertEqual(turn.call_args.args[4].root, self.root.resolve())
        self.assertEqual(json.loads(native.location(two["id"]).read_text())["history"], [])
        data = json.loads(native.location(one["id"]).read_text())
        self.assertEqual(data["history"][-1]["content"], "answer")
        self.assertEqual(data["col"], "needs")
        self.assertEqual(native.location(one["id"]).stat().st_mode & 0o777, 0o600)

    def test_all_provider_routes(self):
        self.assertEqual(set(native.PROVIDERS) - {"claude"}, set(self.api.ENDPOINTS))
        for provider in self.api.ENDPOINTS:
            with self.subTest(provider=provider):
                profile = self.setup_profile(provider)
                native.create(profile, self.root, provider, "")
                card, = native.cards([profile])
                self.assertEqual(board.session_label(card), native.PROVIDERS[provider])
                self.assertEqual(board.account_label(card), "Work")
                with patch.object(board, "launch_todo") as launch:
                    ui = Mock(spec=board.Board)
                    ui.current.return_value = card
                    board.Board.enter(ui)
                    ui.open_chat.assert_called_once_with(card)
                    launch.assert_not_called()

    def test_profile_isolation_and_archive(self):
        profile = self.setup_profile("openai")
        native.create(profile, self.root, "Sample", "hello")
        card, = native.cards([profile])
        native.change(card, col="done")
        self.assertEqual(native.cards([profile])[0]["col"], "done")
        native.change(card, col="archived")
        self.assertFalse(native.cards([profile]))

    def test_separate_key_per_profile(self):
        with patch.dict(os.environ, {"OPENAI_WORK_API_KEY":"test-placeholder"}, clear=True):
            ui = Mock()
            ui.choose.return_value = 1
            ui.ask.side_effect = ["demo-model", "Work"]
            profile = native.setup(ui, "openai")
            self.assertEqual(profile["profile"], "WORK")
            self.assertEqual(native.status(profile), "API key set")
            self.assertNotIn("test-placeholder", json.dumps(native.profiles()))
        with patch.dict(os.environ, {"OPENAI_API_KEY":"default-placeholder"}, clear=True):
            self.assertEqual(native.status(profile), "Set OPENAI_WORK_API_KEY")
            with self.assertRaisesRegex(RuntimeError, "OPENAI_WORK_API_KEY"):
                self.api.request("openai", "demo-model", [], [], profile=profile["profile"])
