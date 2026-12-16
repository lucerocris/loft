import unittest
from unittest.mock import Mock, patch

from loft import board


class BoardUITests(unittest.TestCase):
    def setUp(self):
        profiles = patch("loft.native.profiles", return_value=[])
        profiles.start()
        self.addCleanup(profiles.stop)
        self.screen = Mock()
        self.screen.getch.return_value = 10
        self.screen.getmaxyx.return_value = (50, 94)
        with patch("curses.curs_set"), patch("curses.has_colors", return_value=False):
            self.ui = board.Board(self.screen)
        self.ui.cfg = {"accounts": [{"id": "work", "label": "Work", "color": "blue"}]}

    def render(self):
        self.screen.addstr.reset_mock()
        with patch.object(board, "usage", return_value=("—", "72")), \
                patch.object(board, "account_label", return_value="Work"):
            self.ui.draw()
        cells = set()
        labels = []
        h, w = self.screen.getmaxyx.return_value
        for call in self.screen.addstr.call_args_list:
            y, x, text, attr = call.args
            self.assertFalse(attr & board.curses.A_REVERSE)
            self.assertLess(y, h)
            self.assertLessEqual(x + len(text), w)
            for col in range(x, x + len(text)):
                self.assertNotIn((y, col), cells)
                cells.add((y, col))
            labels.append(text)
        return " ".join(labels)

    def test_empty_and_cancelled(self):
        self.ui.say("cancelled")
        text = self.render()
        for label in ("Your board is empty", "72%", "cancelled", "n New", "q Quit"):
            self.assertIn(label, text)

    def test_filter(self):
        self.ui.filter = "abc"
        self.assertIn("No matching tasks", self.render())

    def test_focus_and_resize(self):
        cards = [dict(col=col, kind="agent", name="Example", account="work", live=True,
                      updated=None, pinned=False, failed=False, folderName="project",
                      state="working", id="test", cwd="/project", result="", detail="Test", links=[])
                 for col in ("running", "needs")]
        with patch.object(board, "load_cards", return_value=cards), \
                patch.object(board.A, "load", return_value=self.ui.cfg), \
                patch.object(board, "sort_cards", side_effect=lambda c: c):
            self.ui.refresh_data()
            self.assertEqual(self.ui.current()["col"], "needs")
            for height, width in ((12, 36), (19, 50), (24, 80), (50, 94), (25, 96), (32, 140)):
                self.screen.getmaxyx.return_value = (height, width)
                self.assertIn("Example", self.render())
            self.ui.handle(board.curses.KEY_LEFT)
            self.ui.refresh_data()
            self.assertEqual(self.ui.current()["col"], "running")

    def test_clip(self):
        self.assertEqual(board.fit("界界abc", 4), "界…")
        self.assertEqual(board.fit("a\nb", 3), "a b")

    def test_directory_groups_and_scroll(self):
        def task(name, cwd):
            return dict(col="todo", kind="todo", name=name, id=name, cwd=cwd,
                        folderName="api", account="work", live=False, failed=False,
                        updated=None, pinned=False, detail="Test", links=[])

        cards = [task("A", "/work/api"), task("B", "/personal/api"),
                 task("C", "/work/api/"), task("D", "")]
        with patch.object(board, "load_cards", return_value=cards), \
                patch.object(board.A, "load", return_value=self.ui.cfg), \
                patch.object(board, "sort_cards", side_effect=lambda c: c):
            self.ui.refresh_data()
            self.assertEqual([c["id"] for c in self.ui.bycol["todo"]], ["B", "A", "C", "D"])
            text = self.render()
            self.assertIn("personal/api  (1)", text)
            self.assertEqual(text.count("work/api  (2)"), 1)
            self.assertIn("No directory  (1)", text)
            self.screen.getmaxyx.return_value = (12, 36)
            self.ui.handle(board.curses.KEY_DOWN)
            self.ui.handle(board.curses.KEY_DOWN)
            self.assertIn("work/api  (2)", self.render())
            self.assertEqual(self.ui.current()["id"], "C")
            self.ui.filter = "/work/"
            self.ui.refresh_data()
            self.assertEqual(len(self.ui.bycol["todo"]), 2)
            self.assertEqual(self.ui.current()["id"], "C")
            self.assertIn("api  (2)", self.render())

    def test_session_identity_is_separate_from_title_and_account(self):
        self.assertEqual(board.session_label({"kind": "todo", "client": "codex"}), "Not started")
        self.assertEqual(board.session_label({"kind": "agent", "name": "Fix Claude"}), "Unknown")
        self.assertEqual(board.session_label({"client": "codex", "provider": "openai"}), "Codex")
        self.assertEqual(board.session_label({"agentType": "gemini-cli"}), "Gemini")
        self.assertEqual(board.session_label({"provider": "Ollama"}), "Ollama")

    def test_ai_in_board_and_details(self):
        cards = [dict(col="needs", kind="agent", name="Review", account="work", live=True,
                      updated=None, pinned=False, failed=False, folderName="project",
                      state="waiting", id=client, cwd="/project", result="", detail="Test",
                      links=[], client=client) for client in ("claude", "codex")]
        with patch.object(board, "load_cards", return_value=cards), \
                patch.object(board.A, "load", return_value=self.ui.cfg), \
                patch.object(board, "sort_cards", side_effect=lambda c: c):
            self.ui.refresh_data()
            text = self.render()
            self.assertEqual(text.count("Claude · Work"), 2)
            self.assertIn("Codex · Work", text)
            self.ui.filter = "codex"
            self.ui.refresh_data()
            self.assertEqual(self.ui.current()["id"], "codex")
            self.assertNotIn("Claude · Work", self.render())

    def test_borderless_tabs_keep_padded_click_targets_and_keyboard_navigation(self):
        for width in (36, 50, 64, 94, 96, 120):
            self.screen.getmaxyx.return_value = (26, width)
            text = self.render()
            self.assertIn("[ + Add account ]", text)
            tabs = [call.args[2] for call in self.screen.addstr.call_args_list
                    if 2 <= call.args[0] <= 4]
            self.assertEqual(len(tabs), 4)
            self.assertTrue(all(tab.isascii() for tab in tabs))
            self.assertTrue(tabs[self.ui.col].startswith("["))
            self.assertIn("←→ Tabs", text)
            for i in range(4):
                x = 2 + i * (width - 4) // 4
                with patch("curses.getmouse", return_value=(0, x, 2, 0, board.curses.BUTTON1_CLICKED)):
                    self.ui.handle(board.curses.KEY_MOUSE)
                    self.assertEqual(self.ui.col, i)
            self.ui.handle(board.curses.KEY_RIGHT)
            self.assertEqual(self.ui.col, 0)

    def test_add_account_button_and_shortcut(self):
        self.render()
        with patch("curses.getmouse", return_value=(0, 82, 0, 0, board.curses.BUTTON1_CLICKED)), \
                patch.object(self.ui, "ask", return_value="Demo"), \
                patch("loft.cli.cmd_account", return_value={"label": "Demo"}) as add, \
                patch("curses.def_prog_mode"), patch("curses.endwin"), patch("curses.reset_prog_mode") as restore:
            self.ui.handle(board.curses.KEY_MOUSE)
            add.assert_called_once_with(["add", "Demo"])
            self.assertEqual(self.ui.msg, "Added Demo")
            add.side_effect = SystemExit("Sign-in cancelled")
            self.ui.handle(ord("+"))
            self.assertEqual(self.ui.msg, "Sign-in cancelled")
            self.assertEqual(restore.call_count, 2)

    def test_add_account_cancel_and_invalid_input(self):
        with patch.object(self.ui, "ask", side_effect=[None, "", "--dry-run"]), \
                patch("loft.cli.cmd_account") as add:
            for _ in range(3):
                self.ui.handle(ord("+"))
            add.assert_not_called()
