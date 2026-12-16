"""Display a board agent's own conversation through Loft CLI's terminal UI."""
import curses
import json
from pathlib import Path
import sys
import time

from . import board, core, paths


def chat_class():
    # Support the standard sibling checkout, the linked launcher, and pip installs.
    try:
        from loft_cli.chat import Chat
    except ModuleNotFoundError as exc:
        if exc.name != "loft_cli":
            raise
        launcher = paths.HOME / ".local/bin/loft-cli"
        roots = [paths.REPO.parent / "loft-cli"]
        if launcher.is_symlink():
            roots.insert(0, launcher.resolve().parent.parent)
        for root in roots:
            if (root / "loft_cli/chat.py").is_file():
                sys.path.insert(0, str(root))
                try:
                    from loft_cli.chat import Chat
                finally:
                    sys.path.pop(0)
                break
        else:
            raise RuntimeError("Install loft-cli to open task chats.")
    return Chat


def messages(path):
    """Only conversational text, never raw tool payloads or thinking blocks."""
    if not path:
        return []
    rows = []
    with path.open("rb") as stream:
        size = stream.seek(0, 2)
        stream.seek(max(0, size - 2_000_000))
        for line in stream:
            try:
                event = json.loads(line)
            except (ValueError, UnicodeError):
                continue
            if not isinstance(event, dict) or event.get("isMeta") or event.get("isSidechain"):
                continue
            message = event.get("message")
            if not isinstance(message, dict):
                continue
            role = message.get("role", event.get("type"))
            if role not in ("user", "assistant"):
                continue
            content = message.get("content")
            if isinstance(content, list):
                content = "\n".join(b["text"] for b in content if isinstance(b, dict)
                                    and b.get("type") == "text" and isinstance(b.get("text"), str))
            if isinstance(content, str) and content.strip():
                rows.append(("You" if role == "user" else "Loft", content.strip()))
    return rows[-80:]


def reply(jid, text):
    # Resolve again on send: the account or running state may have changed.
    from server import send_to_agent
    card = next((c for c in board.load_cards(True)
                 if c["kind"] == "agent" and c["id"] == jid), None)
    if not card:
        raise RuntimeError("Task is no longer available.")
    if board.busy(card) or board.queue_read(jid)["items"] or board.limit_until(card["account"]) is not None:
        from .cli import DEFAULT_PORT, start_server
        if not start_server(DEFAULT_PORT):
            raise RuntimeError("Could not start the Loft queue worker.")
        count = board.queue_add(jid, text)
        return f"Queued · {count} waiting"
    return send_to_agent(card, text)


def conversation(screen, card):
    jid = card["id"]
    state_file = board.jobs() / jid / "state.json"

    class TaskChat(chat_class()):
        def footer(self):
            if self.offset or self.status:
                return super().footer()
            return "Enter send   Esc board" if self.width < 58 else "Enter send   Ctrl-J newline   PgUp history   Esc board"

        def key(self):
            if time.monotonic() >= self.next_poll:
                self.poll()
            try:
                key = super().key()
            except curses.error:  # get_wch timeout
                return None
            return "\x04" if key == "\x1b" else key

        def poll(self):
            self.next_poll = time.monotonic() + 1
            try:
                state = json.loads(state_file.read_text())
                path = core.transcript_of(state)
                stamp = (state_file.stat().st_mtime_ns, path, path.stat().st_mtime_ns if path else None)
                if stamp == self.stamp:
                    return
                rows = messages(path)
            except (OSError, ValueError):
                return  # The daemon may be replacing the state file.
            self.stamp = stamp
            self.model = f"{state.get('state') or 'agent'} · {card['name']}"
            detail = state.get("detail") or card.get("detail")
            result = (state.get("output") or {}).get("result") if isinstance(state.get("output"), dict) else None
            if result and (not rows or result != rows[-1][1]):
                rows.append(("Loft", result))
            elif detail and (not rows or (state.get("state") in ("working", "waiting") and detail != rows[-1][1])):
                rows.append(("Activity", detail))
            offset = self.offset
            self.rows.clear()
            self.cache_key = None
            for label, text in rows:
                self.add(label, text)
            self.offset = offset

    ui = TaskChat(screen, Path(card["cwd"] or "."), board.session_account(card), card["name"], False, [])
    ui.stamp = None
    ui.next_poll = 0
    ui.add("Activity", card.get("detail") or "Waiting for task history…")
    screen.timeout(500)
    while True:
        prompt = ui.read()
        if prompt in ("/exit", "/back"):
            return
        if prompt.startswith("/"):
            ui.add("Commands", "Esc or /back returns to the board. Type a message to reply to this task.")
            continue
        ui.status = "Sending…"
        ui.draw()
        try:
            status = reply(jid, prompt)
        except (RuntimeError, OSError, ValueError) as exc:
            ui.add("Error", str(exc))
            ui.draft, ui.pos = prompt, len(prompt)
        else:
            ui.add("You", prompt)
            ui.add("Activity", status)
