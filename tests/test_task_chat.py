import curses
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch

from loft import board, task_chat


class TaskChatTests(unittest.TestCase):
    def setUp(self):
        self.screen = Mock()
        self.screen.getmaxyx.return_value = (26, 80)
        with patch("curses.curs_set"), patch("curses.has_colors", return_value=False), \
                patch("curses.mousemask", return_value=(1, 0)):
            self.ui = board.Board(self.screen)
        self.cards = [dict(kind="agent", col="needs", id=name, name=name, account="work",
                           detail="Waiting", directory="/project", cwd="/project", state="waiting",
                           live=True, failed=False, pinned=False, updated=None, links=[])
                      for name in ("alpha", "beta")]
        self.ui.bycol["needs"] = self.cards
        self.ui.directory_names = {"/project": "project"}
        self.ui.col = 2

    def test_click_and_keyboard_open_same_task(self):
        with patch.object(board, "account_label", return_value="Work"):
            self.ui.draw()
        with patch.object(self.ui, "open_chat") as open_chat, \
                patch("curses.getmouse", return_value=(0, 7, 11, 0, curses.BUTTON1_CLICKED)):
            self.ui.handle(curses.KEY_MOUSE)
            open_chat.assert_called_once_with(self.cards[1])
            open_chat.reset_mock()
            self.ui.handle(10)
            open_chat.assert_called_once_with(self.cards[1])

    def test_todo_waits_for_enter_then_opens_new_job(self):
        self.cards[0]["kind"] = "todo"
        with patch.object(board, "account_label", return_value="Work"), \
                patch("curses.getmouse", return_value=(0, 7, 7, 0, curses.BUTTON1_CLICKED)), \
                patch.object(self.ui, "open_chat") as open_chat, \
                patch.object(board, "load_todos", return_value=[dict(id="alpha", prompt="start")]), \
                patch.object(board, "save_todos") as save, \
                patch.object(board, "launch_todo", return_value=("new-id", "started")) as launch:
            self.ui.draw()
            self.ui.handle(curses.KEY_MOUSE)
            launch.assert_not_called()
            self.ui.handle(10)
            save.assert_called_once_with([])
            self.assertEqual(open_chat.call_args.args[0]["id"], "new-id")

    def test_transcript_text_only(self):
        with TemporaryDirectory() as tmp:
            path = Path(tmp) / "conversation.jsonl"
            events = [
                dict(type="user", message=dict(content="hello")),
                dict(type="assistant", message=dict(content=[dict(type="thinking", text="ignore"),
                                                             dict(type="text", text="answer")])),
                dict(type="user", message=dict(content=[dict(type="tool_result", content="skip")])),
                dict(type="user", isMeta=True, message=dict(content="skip")),
            ]
            path.write_text("\n".join(map(json.dumps, events)) + "\n{")
            self.assertEqual(task_chat.messages(path), [("You", "hello"), ("Loft", "answer")])

    def test_reply_is_bound_to_id(self):
        with patch.object(board, "load_cards", return_value=self.cards), \
                patch.object(board, "queue_read", return_value={"items": []}), \
                patch.object(board, "limit_until", return_value=None), \
                patch("server.send_to_agent") as send:
            task_chat.reply("beta", "continue")
            send.assert_called_once_with(self.cards[1], "continue")
            with self.assertRaises(RuntimeError):
                task_chat.reply("gone", "continue")

    def test_busy_agent_queues_reply(self):
        self.cards[0]["col"] = "running"
        with patch.object(board, "load_cards", return_value=self.cards), \
                patch.object(board, "queue_add", return_value=1) as queue, \
                patch("loft.cli.start_server", return_value=True), patch("server.send_to_agent") as send:
            task_chat.reply("alpha", "later")
            queue.assert_called_once_with("alpha", "later")
            send.assert_not_called()
