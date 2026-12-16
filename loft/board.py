"""Cards and actions for Loft (shared by the web app and the terminal board).

A card is either a background agent (~/.claude/jobs/<id>/state.json) or a todo
of your own (~/.claude/jobs-board/todos.json); starting a todo turns it into a
real background agent on the account it was written for.

Terminal board columns move by themselves as agents change state:
    TODO  ->  WORKING  ->  NEEDS YOU  ->  DONE
"""
import contextlib, curses, io, json, os, re, shlex, shutil, subprocess, textwrap, time, unicodedata, uuid
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path

from . import accounts as A
from . import browser as BR
from . import core as C
from . import native, paths
from . import projects as P
from . import usage as U

HOME = paths.HOME
COLS = [("todo", "TODO"), ("running", "WORKING"), ("needs", "NEEDS YOU"), ("done", "DONE")]
REFRESH_MS = 2000


def jobs():
    return C.jobs_dir()


def board_dir():
    return paths.claude_home() / "jobs-board"


def todos_file():
    return board_dir() / "todos.json"


# Kept as attributes for code that reads B.JOBS (the server's timeline route).
class _Lazy:
    def __truediv__(self, other):
        return jobs() / other

    def __str__(self):
        return str(jobs())


JOBS = _Lazy()


# ---------------------------------------------------------------- data

def now_utc():
    return datetime.now(timezone.utc)


def live_shorts():
    try:
        return C.live_sessions()
    except Exception:
        return set()


def load_todos():
    try:
        return json.loads(todos_file().read_text())
    except Exception:
        return []


def save_todos(todos):
    board_dir().mkdir(parents=True, exist_ok=True)
    tmp = todos_file().with_suffix(".tmp")
    tmp.write_text(json.dumps(todos, indent=2))
    tmp.replace(todos_file())


def pins_read():
    try:
        return list(json.loads((jobs() / "pins.json").read_text()))
    except Exception:
        return []


def pins_write(pins):
    if (jobs() / "pins.json.lock").exists():
        raise RuntimeError("pins.json is locked by Claude, try again")
    (jobs() / "pins.json").write_text(json.dumps(pins, indent=2))


def _acc_fields(acc, cfg):
    """`account` (id, None = a login Loft doesn't know) and the legacy `work` flag
    (true for any account that isn't the default one)."""
    dflt = cfg.get("default")
    return {"account": acc["id"] if acc else None, "work": (acc["id"] != dflt) if acc else True}


def todo_account(t, cfg):
    return A.get(t.get("account"), cfg) or A.default_account(cfg)


def session_label(card):
    """Identify the session client independently of the billing account or task title."""
    if card.get("kind") == "todo":
        return "Not started"
    for key in ("client", "agentType", "provider"):
        value = card.get(key)
        if isinstance(value, str) and value.strip():
            name = " ".join(value.split())
            return {"claude": "Claude", "claude-code": "Claude", "claude code": "Claude",
                    "codex": "Codex", "codex-cli": "Codex", "gemini": "Gemini",
                    "gemini-cli": "Gemini", "opencode": "OpenCode", "ollama": "Ollama",
                    "openai": "OpenAI", "anthropic": "Anthropic"}.get(name.casefold(), name)
    return "Unknown"


def session_account(card):
    return f"{session_label(card)} · {account_label(card)}"


def load_cards(show_all_done):
    cfg = A.load()
    try:
        pcfg = P.load()
    except SystemExit:
        pcfg = P.empty()
    live = live_shorts()
    pins = set(pins_read())
    cards = []
    for sf in jobs().glob("*/state.json"):
        try:
            st = json.loads(sf.read_text())
        except Exception:
            continue
        jid = sf.parent.name
        b = C.bucket(st)
        if b == "failed":
            b = "needs"
        detail = (st.get("detail") or "").replace("\n", " ")
        if detail.startswith("(idle") and b == "needs":
            b = "todo"  # opened but never given a prompt: it is a todo
        upd = C.parse_t(st.get("updatedAt") or st.get("createdAt") or "")
        if b == "done" and not show_all_done and upd and (now_utc() - upd).days >= C.DONE_DAYS:
            continue
        out = st.get("output") if isinstance(st.get("output"), dict) else {}
        acc, _ = C.job_account(st, cfg)
        cards.append({
            "kind": "agent", "id": jid, "name": st.get("name") or jid,
            "client": st.get("client") or st.get("agentType") or st.get("provider") or "claude",
            **_acc_fields(acc, cfg), "col": b, "state": st.get("state"),
            "detail": detail, "result": (out or {}).get("result") or "",
            "cwd": st.get("worktreePath") or st.get("cwd") or "", "folderName": C.project(st),
            "updated": upd, "live": jid in live, "pinned": jid in pins,
            "failed": st.get("state") == "failed",
            "links": [ch.get("href") for ch in (st.get("children") or []) if isinstance(ch, dict) and ch.get("href")],
            "pending": _pending_view(jid),
            "queue": _queue_view(jid, acc["id"] if acc else None, cfg),
        })
    for t in load_todos():
        cwd = os.path.expanduser(t.get("cwd") or "~")
        cards.append({
            "kind": "todo", "id": t["id"], "name": t.get("title") or "untitled", **_acc_fields(todo_account(t, cfg), cfg),
            "col": "todo", "state": "todo", "detail": t.get("prompt") or "(no prompt yet)", "result": "",
            "cwd": cwd, "folderName": Path(cwd).name, "projectPin": t.get("project"),
            "updated": C.parse_t(t.get("created") or ""), "live": False, "pinned": False, "failed": False, "links": [],
            "pending": None,
            "queue": {"items": [], "until": limit_until(todo_account(t, cfg)["id"], cfg) or ""} if t.get("queued") else None,
        })
    for c in cards:
        c["folder"] = c["cwd"]
        pin = c.pop("projectPin", None)
        if pin and P.get(pin, pcfg) and c["id"] not in pcfg["assignments"]:
            c["project"] = pin           # a todo written for a project
        else:
            c["project"] = P.project_of(c["id"], c["cwd"], pcfg)
    return cards


def _pending_view(jid):
    p = pending_read(jid)
    return {"account": p["account"], "error": p.get("error") or ""} if p else None


def sort_cards(cards):
    order = {a["id"]: i for i, a in enumerate(A.all_accounts())}
    return sorted(cards, key=lambda c: (not c["pinned"], order.get(c["account"], 99), c["name"].lower()))


def usage(account):
    """("5h %", "7d %") strings for an account id ("—" when unknown)."""
    acc = A.get(account)
    if not acc:
        return "—", "—"
    u = U.get(acc)
    s = lambda v: "—" if v is None else str(v)
    return s(u["five"]), s(u["seven"])


def resolve_account(x, cfg=None):
    """An account from a card, account dict, account id, or the legacy work bool."""
    cfg = cfg or A.load()
    if isinstance(x, dict) and "creds_dir" in x:
        return x
    if isinstance(x, dict):
        x = x.get("account")
        if x is None:
            return A.default_account(cfg)
    if isinstance(x, bool):  # legacy callers: True = the first non-default account
        if not x:
            return A.default_account(cfg)
        return A.get("work", cfg) or next((a for a in cfg["accounts"] if a["id"] != cfg.get("default")), A.default_account(cfg))
    return A.get(x, cfg) or A.default_account(cfg)


def account_env(x):
    """os.environ pointed at an account's login (always explicit)."""
    acc = resolve_account(x)
    env = dict(os.environ)
    return A.apply_env(env, acc) if acc else env


def account_label(x):
    if isinstance(x, dict) and x.get("kind") == "native":
        return x["profile"]["label"]
    acc = resolve_account(x)
    return acc["label"] if acc else "?"


def config_dirs():
    try:
        return list(json.loads((paths.config_dir() / "config.json").read_text()).get("dirs") or [])
    except Exception:
        return []


def recent_dirs():
    seen, out = set(), []
    for d in config_dirs():
        p = os.path.expanduser(d)
        if os.path.isdir(p) and p not in seen:
            seen.add(p); out.append(p)
    for sf in sorted(jobs().glob("*/state.json"), key=lambda p: p.stat().st_mtime, reverse=True):
        try:
            st = json.loads(sf.read_text())
        except Exception:
            continue
        p = st.get("originCwd") or st.get("cwd")
        if p and p != str(HOME) and os.path.isdir(p) and "/.claude/worktrees/" not in p and p not in seen:
            seen.add(p); out.append(p)
    return out[:9]


# ---------------------------------------------------------------- actions

def claude(*args, card=None, timeout=60):
    return subprocess.run([paths.claude_bin(), *args], capture_output=True, text=True,
                          env=account_env(card), cwd=str(HOME), timeout=timeout)


def write_state(jid, mutate):
    sf = jobs() / jid / "state.json"
    st = json.loads(sf.read_text())
    new = mutate(dict(st))
    if new != st:
        sf.write_text(json.dumps(new, indent=2))


def settle(card):
    """Finished agents keep an idle worker alive for a while. Stop it so the card can be
    edited. Returns an error string if the agent is actually busy."""
    if not card.get("live"):
        return None
    if card["col"] not in ("done",) and card.get("state") not in ("done", "failed"):
        return "it's running - stop it first"
    claude("stop", card["id"], card=card)
    for _ in range(50):
        if card["id"] not in live_shorts():
            card["live"] = False
            return None
        time.sleep(0.1)
    return "couldn't stop its idle worker, try again"


def act_rename(card, name):
    if card["kind"] == "todo":
        todos = load_todos()
        for t in todos:
            if t["id"] == card["id"]:
                t["title"] = name
        save_todos(todos); return "renamed"
    err = settle(card)
    if err:
        return err
    write_state(card["id"], lambda st: {**st, "name": name, "nameSource": "user"})
    return "renamed"


# ---------------------------------------------------------------- account switch
#
# An agent's login is providerEnv[CLAUDE_SECURESTORAGE_CONFIG_DIR] in its
# state.json. A cold (re)start reads it from there, but the daemon caches the
# env of a live worker in daemon/roster.json and an instant respawn on stop
# (e.g. when notifications are pending) reuses that cached env. So a switch
# writes the login, stops the idle worker, and checks the roster: a worker
# that came back on the old login is stopped again, a few times.
#
# A running agent is switched after its turn by default: the wish is kept in
# a sidecar (PENDING in the job dir) and the server's poll loop applies it once
# the card leaves Working (apply_pending). "now" stops the turn instead.

PENDING = "loft-pending-account.json"
STOP_TRIES = 4          # stops before giving up on a worker that keeps respawning on the old login
STOP_WAIT = 5.0         # seconds to wait for one stop to settle
PENDING_TRIES = 3       # poll-loop attempts before a queued switch is left with its error showing


def pending_read(jid):
    try:
        p = json.loads((jobs() / jid / PENDING).read_text())
        return p if isinstance(p, dict) and p.get("account") else None
    except Exception:
        return None


def pending_write(jid, data):
    f = jobs() / jid / PENDING
    tmp = f.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, indent=2))
    tmp.replace(f)


def pending_clear(jid):
    try:
        (jobs() / jid / PENDING).unlink()
        return True
    except FileNotFoundError:
        return False


def roster_worker(jid):
    """The daemon's live worker record for an agent, or None."""
    try:
        w = (json.loads((paths.claude_home() / "daemon" / "roster.json").read_text()).get("workers") or {}).get(jid)
    except Exception:
        return None
    if not w or not w.get("pid") or not C.pid_alive(w["pid"]):
        return None
    return w


def worker_account(w, cfg):
    """Account id a live worker's cached env bills (None = unknown login)."""
    acc = A.account_of_env(((w or {}).get("dispatch") or {}).get("env") or {}, cfg)
    return acc["id"] if acc else None


def stop_on(card, target, cfg=None, tries=STOP_TRIES, wait=STOP_WAIT, sleep=None):
    """Stop an agent's worker so its next start uses the login just saved for `target`.

    Returns None when no worker is left on the old login (gone, or respawned on the
    new one), else an error string. A worker the daemon respawns instantly from its
    cached env (roster.json) is stopped again, up to `tries` stops."""
    cfg = cfg or A.load()
    sleep = sleep or time.sleep
    jid = card["id"]
    w = roster_worker(jid)
    if not w:
        return None
    for _ in range(tries):
        old_pid = w["pid"]
        claude("stop", jid, card=card)
        waited, w = 0.0, roster_worker(jid)
        while w and w["pid"] == old_pid and waited < wait:
            sleep(0.2); waited += 0.2
            w = roster_worker(jid)
        if not w:
            return None
        if w["pid"] == old_pid:
            return "couldn't stop its worker, try again"
        if worker_account(w, cfg) == target["id"]:
            return None          # respawned, but already on the new login
        sleep(0.5)                # respawned from the cached old env: stop it again
    return (f"its worker keeps restarting on the old login (tried {tries} times); "
            f"{target['label']} is saved and takes over the next time it starts")


def _save_login(jid, target):
    def m(st):
        env = {k: v for k, v in (st.get("providerEnv") or {}).items() if k not in (A.VAR, "CLAUDE_CONFIG_DIR")}
        return {**st, "providerEnv": A.apply_env(env, target), "color": target["color"]}
    write_state(jid, m)


def _who(target):
    return target["label"]


def switch_account(card, to=None, when=None, cfg=None):
    """Move a card to another account. Returns {"ok", "message", "pending"}.

    `to` is an account id (None = the next account in the list). `when` only
    matters for a running agent: "after" (default) queues it for the end of the
    turn, "now" stops the turn. Picking the account the card already bills
    cancels a queued switch."""
    cfg = cfg or A.load()
    accs = cfg["accounts"]
    out = lambda ok, msg, pend=None: {"ok": ok, "message": msg, "pending": pend}
    if when not in (None, "after", "now"):
        return out(False, f"when must be 'after' or 'now', not '{when}'")
    if len(accs) < 2:
        return out(False, "only one account is set up (add one with `loft account add`)")
    if to:
        target = A.get(to, cfg)
        if not target:
            return out(False, f"no account '{to}'")
    else:
        ids = [a["id"] for a in accs]
        cur = ids.index(card["account"]) if card.get("account") in ids else -1
        target = accs[(cur + 1) % len(accs)]
    if card["kind"] == "todo":
        todos = load_todos()
        for t in todos:
            if t["id"] == card["id"]:
                t["account"] = target["id"]
        save_todos(todos)
        return out(True, f"Now bills {_who(target)}")
    jid = card["id"]
    if target["id"] == card.get("account"):
        if pending_clear(jid):
            return out(True, f"Cancelled; it stays on {_who(target)}")
        return out(True, f"Already bills {_who(target)}")
    running = card.get("col") == "running" or card.get("state") == "working"
    if running and when != "now":
        pending_write(jid, {"account": target["id"], "requested": now_utc().isoformat(), "tries": 0})
        return out(True, f"Bills {_who(target)} after this turn", target["id"])
    pending_clear(jid)
    _save_login(jid, target)
    err = stop_on(card, target, cfg)
    if err:
        return out(False, f"Saved {_who(target)}, but {err}")
    if running:
        return out(True, f"Stopped the turn. Now bills {_who(target)}; continues there on your next reply")
    return out(True, f"Now bills {_who(target)} — continues there on your next reply")


def act_switch_account(card, to=None, when=None):
    """Message-only form of switch_account (terminal board, older callers)."""
    return switch_account(card, to, when)["message"]


def apply_pending(cards=None, cfg=None, log=print):
    """Apply queued switches whose agent is no longer Working. Called by the server's
    poll loop. Returns the list of (id, result) it acted on."""
    cfg = cfg or A.load()
    done = []
    for sf in jobs().glob(f"*/{PENDING}"):
        jid = sf.parent.name
        p = pending_read(jid)
        if not p:
            continue
        card = next((c for c in (cards or []) if c["id"] == jid), None) if cards is not None else None
        if card is None:
            card = next((c for c in load_cards(True) if c["id"] == jid), None)
        if not card:
            pending_clear(jid); continue
        if card["col"] == "running" or card.get("state") == "working":
            continue
        if p.get("tries", 0) >= PENDING_TRIES:
            continue                       # gave up; the badge shows the error until cancelled
        target = A.get(p["account"], cfg)
        if not target:
            pending_clear(jid); continue
        if card.get("account") != target["id"]:
            _save_login(jid, target)
        err = stop_on(card, target, cfg)
        if err:
            p.update(tries=p.get("tries", 0) + 1, error=f"Saved {_who(target)}, but {err}")
            pending_write(jid, p)
            r = {"ok": False, "message": p["error"], "pending": target["id"]}
        else:
            pending_clear(jid)
            r = {"ok": True, "message": f"Now bills {_who(target)} — continues there on your next reply", "pending": None}
        log(f"pending switch {jid} -> {target['id']}: {r['message']}")
        done.append((jid, r))
    return done


# ---------------------------------------------------------------- prompt queue
# Prompts wait in <job>/loft-queue.json until the agent is out of Working and its
# account is under its 5-hour and 7-day limits; the server's poll loop sends them
# one at a time. A todo started while its account is limited is marked "queued"
# and launched by the same loop once the limit resets.

QUEUE = "loft-queue.json"
QUEUE_GAP = 20      # seconds after a send before the next: state.json lags the turn's start
QUEUE_TRIES = 3     # failed sends before an item is left with its error showing


def queue_read(jid):
    try:
        q = json.loads((jobs() / jid / QUEUE).read_text())
        return q if isinstance(q, dict) and isinstance(q.get("items"), list) else {"items": []}
    except Exception:
        return {"items": []}


def queue_write(jid, q, keep=False):
    """Save a queue; an empty one is deleted unless keep (to remember when it last sent)."""
    f = jobs() / jid / QUEUE
    if not q.get("items") and not keep:
        f.unlink(missing_ok=True)
        return
    tmp = f.with_suffix(".tmp")
    tmp.write_text(json.dumps(q, indent=2))
    tmp.replace(f)


def queue_add(jid, text):
    """Append a prompt; returns how many are now waiting."""
    q = queue_read(jid)
    q["items"].append({"id": uuid.uuid4().hex[:8], "text": text, "added": now_utc().isoformat()})
    queue_write(jid, q)
    return len(q["items"])


def queue_remove(jid, item_id=None):
    """Drop one item, or all of them when item_id is None. True if anything went."""
    q = queue_read(jid)
    keep = [] if item_id is None else [i for i in q["items"] if i["id"] != item_id]
    if len(keep) == len(q["items"]):
        return False
    q["items"] = keep
    queue_write(jid, q)
    return True


def limit_until(acc_id, cfg=None, now=None):
    """The reset time (ISO) if the account is at its 5-hour or 7-day limit, else None;
    "" when it is at a limit with no known reset. A reset already past counts as free:
    the cached usage can lag the reset by a few minutes."""
    acc = A.get(acc_id, cfg) if acc_id else None
    if not acc:
        return None
    u = U.get(acc)
    now = now or now_utc()
    hit = []
    for pct, reset in ((u["five"], u["fiveReset"]), (u["seven"], u["sevenReset"])):
        if pct is None or pct < 100:
            continue
        t = C.parse_t(reset) if reset else None
        if t and t <= now:
            continue
        hit.append(t)
    if not hit:
        return None
    known = [t for t in hit if t]
    return max(known).isoformat() if len(known) == len(hit) else ""


def busy(card):
    return card.get("col") == "running" or card.get("state") == "working"


def _queue_view(jid, acc_id, cfg):
    q = queue_read(jid)
    if not q["items"]:
        return None
    return {"items": [{"id": i["id"], "text": i["text"], "error": i.get("error") or ""} for i in q["items"]],
            "until": limit_until(acc_id, cfg) or ""}


def queue_due(cards=None, cfg=None, now=None):
    """Take what can go now off the queues. Returns ("send", card, item) for prompts and
    ("start", todo, None) for queued todos. The caller sends them outside its lock and
    hands failures back to queue_failed."""
    cfg = cfg or A.load()
    now = now or now_utc()
    cards = cards if cards is not None else load_cards(True)
    by_id = {c["id"]: c for c in cards}
    out = []
    for f in jobs().glob(f"*/{QUEUE}"):
        jid = f.parent.name
        card = by_id.get(jid)
        if not card:
            continue                    # archived or finished elsewhere; its folder moved with it
        q = queue_read(jid)
        if not q["items"] or busy(card) or limit_until(card.get("account"), cfg, now) is not None:
            continue
        last = C.parse_t(q.get("sentAt") or "")
        if last and (now - last).total_seconds() < QUEUE_GAP:
            continue
        item = q["items"][0]
        if item.get("tries", 0) >= QUEUE_TRIES:
            continue                    # stuck; the card shows the error until removed
        q["items"] = q["items"][1:]
        q["sentAt"] = now.isoformat()
        queue_write(jid, q, keep=True)  # keeps sentAt so the next prompt still waits its gap
        out.append(("send", card, item))
    todos = load_todos()
    ready = [t for t in todos if t.get("queued") and limit_until(todo_account(t, cfg)["id"], cfg, now) is None]
    if ready:
        save_todos([t for t in todos if t not in ready])
        out += [("start", t, None) for t in ready]
    return out


def queue_failed(kind, x, item, err):
    """Put a failed prompt back at the front with its error, or a failed todo back in Todo."""
    if kind == "start":
        save_todos(load_todos() + [{**x, "queued": False}])
        return
    q = queue_read(x["id"])
    q["items"].insert(0, {**item, "tries": item.get("tries", 0) + 1, "error": err})
    queue_write(x["id"], q)


def queue_pending():
    """True while anything waits: a queued prompt or a queued todo."""
    return any(queue_read(f.parent.name)["items"] for f in jobs().glob(f"*/{QUEUE}")) \
        or any(t.get("queued") for t in load_todos())


def act_archive(card):
    if card["kind"] == "todo":
        save_todos([t for t in load_todos() if t["id"] != card["id"]]); return "todo deleted"
    err = settle(card)
    if err:
        return err
    dest = paths.claude_home() / "jobs-archive" / datetime.now().strftime("%Y-%m-%d")
    dest.mkdir(parents=True, exist_ok=True)
    shutil.move(str(jobs() / card["id"]), str(dest / card["id"]))
    try:
        pins_write([p for p in pins_read() if p != card["id"]])
    except Exception:
        pass
    try:
        BR.stop(card["id"])   # its shared browser and profile go with it
    except Exception:
        pass
    return f"archived to {str(dest).replace(str(HOME), '~')}"


def act_pin(card):
    if card["kind"] == "todo":
        return "todos aren't pinnable"
    pins = pins_read()
    if card["id"] in pins:
        pins.remove(card["id"]); msg = "unpinned"
    else:
        pins.append(card["id"]); msg = "pinned"
    pins_write(pins)
    return msg


def act_organize():
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        C.organize(dry=False)
    n = len([l for l in buf.getvalue().splitlines() if l.strip() and "already" not in l])
    return f"organized ({n} changes)"


def launch_todo(todo):
    cwd = os.path.expanduser(todo.get("cwd") or "~")
    if os.path.realpath(cwd) == os.path.realpath(str(HOME)):
        return None, "pick a project folder: Claude won't start background agents in your home folder"
    if not os.path.isdir(cwd):
        return None, f"folder missing: {cwd}"
    cfg = A.load()
    acc = todo_account(todo, cfg)
    try:   # web project: a browser the agent shares with the card (see loft/browser.py)
        br = BR.prepare(cwd)
    except Exception:
        br = None
    extra = ["--mcp-config", BR.mcp_config(br), "--append-system-prompt", BR.AGENT_NOTE] if br else []
    # --mcp-config takes several values: the flags after it end the list before the prompt
    cmd = [paths.claude_bin(), "--bg", *extra, "--name", todo.get("title") or "agent", todo["prompt"]]
    r = subprocess.run(cmd, cwd=cwd, env=account_env(acc), capture_output=True, text=True, timeout=90)
    m = re.search(r"backgrounded\s*·\s*([0-9a-f]{8})", r.stdout + r.stderr)
    if not m:
        BR.discard(br)
        lines = (r.stdout + r.stderr).strip().splitlines()
        return None, lines[-1] if lines else "launch failed"
    jid = m.group(1)
    if br:
        BR.adopt(jid, br)
    for _ in range(20):
        if (jobs() / jid / "state.json").exists():
            try:
                write_state(jid, lambda st: {**st, "color": acc["color"]})
            except Exception:
                pass
            break
        time.sleep(0.1)
    if todo.get("project"):   # keep the project the task was written for, even outside its folders
        try:
            with P.locked() as pcfg:
                if P.get(todo["project"], pcfg) and P.project_of(jid, cwd, {**pcfg, "assignments": {}}) != todo["project"]:
                    P.assign(jid, todo["project"], pcfg)
        except Exception:
            pass
    return jid, f"started {jid} on {acc['label']}"


def terminal_command(card):
    """argv that opens `claude attach <id>` in a new terminal window with the card's login.
    LOFT_TERMINAL (or CAGENTS_TERMINAL) picks the terminal on Linux, e.g. "konsole"."""
    env = account_env(card)
    inner = (f"cd {shlex.quote(str(HOME))} && env -u CLAUDE_CONFIG_DIR {A.VAR}={shlex.quote(env[A.VAR])} "
             f"{shlex.quote(paths.claude_bin())} attach {card['id']}")
    if paths.is_mac():
        script = 'tell application "Terminal" to do script ' + json.dumps(inner) + "\n" \
                 'tell application "Terminal" to activate'
        return ["osascript", "-e", script], env
    term = os.environ.get("LOFT_TERMINAL") or os.environ.get("CAGENTS_TERMINAL")
    if not term:
        term = next((t for t in ("konsole", "gnome-terminal", "kitty", "alacritty", "wezterm", "xfce4-terminal", "x-terminal-emulator", "xterm")
                     if shutil.which(t)), "xterm")
    argv = [paths.claude_bin(), "attach", card["id"]]
    if term == "konsole":
        return ["konsole", "-p", f"tabtitle={account_label(card)} · {card['name']}", "-e", *argv], env
    if term == "gnome-terminal":
        return ["gnome-terminal", "--", *argv], env
    if term == "wezterm":
        return ["wezterm", "start", "--", *argv], env
    return [term, "-e", *argv], env


# ---------------------------------------------------------------- terminal UI

HELP = """
  ← → / h l       switch status tabs
  ↑ ↓ / k j       move between cards
  +               add an AI account or local model
  d               mark a Loft chat done or reopen it
  enter           open Loft chat / start a TODO card
  click           open agent chat or select a todo
  n               new TODO card (account, folder, title, prompt)
  e               rename card
  a               move agent/card to the next account (a working agent moves after its turn)
  s               stop a running agent
  x               archive agent (to ~/.claude/jobs-archive) / delete TODO card
  p               pin / unpin
  0 1-9           show all / one account
  tab             show all DONE (default: last 3 days)
  /               filter by text, AI or directory path (empty = clear)
  o               organize (colors, pins, order) like `loft organize`
  r               refresh now
  q               quit
"""
CURSES_COLORS = {"blue": "BLUE", "green": "GREEN", "purple": "MAGENTA", "cyan": "CYAN", "pink": "MAGENTA",
                 "orange": "YELLOW", "yellow": "YELLOW", "red": "RED"}


def fit(text, width):
    """Clip to terminal cells without letting multiline card text spill into other rows."""
    if width <= 0:
        return ""
    chars = []
    used = 0
    for ch in text:
        if not ch.isprintable():
            ch = " "
        size = 0 if unicodedata.combining(ch) else 2 if unicodedata.east_asian_width(ch) in "WF" else 1
        if used + size > width:
            if used == width:
                while chars and unicodedata.combining(chars[-1]):
                    chars.pop()
                if chars:
                    chars.pop()
            return "".join(chars) + "…"
        chars.append(ch)
        used += size
    return "".join(chars)


def board_colors(scr):
    # Approximate the Loft CLI palette without modifying terminal-wide color definitions.
    roles = {"TEXT": (255, 7), "MUTED": (146, 7), "CYAN": (116, 6),
             "GREEN": (114, 2), "BLUE": (111, 4), "MAGENTA": (183, 5),
             "YELLOW": (222, 3), "RED": (210, 1)}
    pairs = dict.fromkeys(roles, 0)
    if not curses.has_colors() or os.getenv("NO_COLOR"):
        return pairs
    rich = curses.COLORS >= 256
    try:
        for i, (role, colors) in enumerate(roles.items(), 1):
            if i >= curses.COLOR_PAIRS:
                break
            curses.init_pair(i, colors[0 if rich else 1], 233 if rich else 0)
            pairs[role] = curses.color_pair(i)
        if curses.COLOR_PAIRS > 9:
            curses.init_pair(9, 233 if rich else 0, 116 if rich else 6)
            pairs["ACTIVE"] = curses.color_pair(9)
        scr.bkgd(" ", pairs["TEXT"])
    except curses.error:
        pass
    return pairs


def directory_labels(directories):
    """Use short folder names, adding parent names only where needed."""
    paths = {d: Path(d).parts or (".",) for d in directories if d}
    suffixes = Counter(parts[-n:] for parts in paths.values() for n in range(1, len(parts) + 1))
    labels = {"": "No directory"}
    for directory, parts in paths.items():
        for n in range(1, len(parts) + 1):
            if suffixes[parts[-n:]] == 1:
                break
        labels[directory] = str(Path(*parts[-n:]))
    return labels


class Board:
    def __init__(self, scr):
        self.scr = scr
        self.view = None  # None = all, else an account id
        self.show_all_done = False
        self.filter = ""
        self.col = 0
        self.sel = {k: 0 for k, _ in COLS}
        self.top = {k: 0 for k, _ in COLS}
        self.msg = ""
        self.msg_at = 0
        self.cards = []
        curses.curs_set(0)
        self.cfg = {"accounts": []}
        self.bycol = {k: [] for k, _ in COLS}
        self.directory_names = {}
        self.first_load = True
        self.focus_task = None
        self.pair = board_colors(scr)
        self.RED, self.CYAN = self.pair["RED"], self.pair["CYAN"]
        self.muted = self.pair["MUTED"]
        scr.timeout(REFRESH_MS)
        scr.keypad(True)
        self.targets = []
        self.add_button = None
        self.mouse = 0
        try:
            self.mouse, _ = curses.mousemask(curses.BUTTON1_CLICKED | curses.BUTTON1_PRESSED)
        except curses.error:
            pass

    def acc_attr(self, acc_id):
        acc = A.get(acc_id, self.cfg) if acc_id else None
        return self.pair.get(CURSES_COLORS.get(acc["color"] if acc else "", ""), self.muted)

    def refresh_data(self):
        cfg = A.load()
        self.cfg = {**cfg, "accounts": cfg["accounts"] + native.profiles()}
        cards = load_cards(self.show_all_done) + native.cards(self.cfg["accounts"])
        if self.view:
            cards = [c for c in cards if c["account"] == self.view]
        for card in cards:
            cwd = card.get("cwd")
            card["directory"] = os.path.normpath(os.path.expanduser(cwd)) if cwd else ""
        if self.filter:
            q = self.filter.lower()
            cards = [c for c in cards if q in " ".join(
                (c["name"], c["detail"], c["folderName"], c["directory"], session_label(c), c.get("model",""))).lower()]
        self.cards = cards
        self.directory_names = directory_labels(c["directory"] for c in cards)
        for k, _ in COLS:
            old = self.bycol[k]
            selected = old[self.sel[k]]["id"] if old else None
            lane = sort_cards([c for c in cards if c["col"] == k])
            # Stable sorting keeps pins and account order inside each directory.
            lane.sort(key=lambda c: (not c["directory"], self.directory_names[c["directory"]].casefold(),
                                     c["directory"]))
            self.bycol[k] = lane
            if self.focus_task and any(c["id"] == self.focus_task for c in lane):
                selected = self.focus_task
                self.col = next(i for i, (key, _) in enumerate(COLS) if key == k)
            fallback = max(0, min(self.sel[k], len(lane) - 1))
            self.sel[k] = next((i for i, c in enumerate(lane) if c["id"] == selected), fallback)
        self.focus_task = None
        if self.first_load:
            self.first_load = False
            if not self.bycol["todo"]:
                self.col = next((i for i in (2, 1, 3) if self.bycol[COLS[i][0]]), 0)

    def current(self):
        k = COLS[self.col][0]
        lst = self.bycol.get(k) or []
        return lst[self.sel[k]] if lst else None

    def say(self, m):
        self.msg, self.msg_at = m, time.time()

    def put(self, y, x, s, attr=0, w=None):
        h, W = self.scr.getmaxyx()
        if y < 0 or y >= h or x < 0 or x >= W:
            return
        limit = W - x - int(y == h - 1)
        text = fit(s, min(limit, w) if w is not None else limit)
        if text:
            try:
                self.scr.addstr(y, x, text, attr)
            except curses.error:
                pass

    def header(self, width):
        bold = curses.A_BOLD
        self.put(0, 2, "◆ Loft", self.CYAN | bold)
        if width >= 54:
            self.put(0, 11, "Board", bold)
        action = "[ + Add account ]"
        left = width - len(action) - 2
        self.add_button = (left, left + len(action))
        self.put(0, left, action, self.CYAN | bold)
        view_account = A.get(self.view, self.cfg) if self.view else None
        tag = view_account["label"] if view_account else "All accounts"
        if self.filter:
            tag += f"  / {self.filter}"
        if self.show_all_done:
            tag += "  · All done"
        start = 19 if width >= 54 else 10
        if left - start >= len(tag) + 2 or self.view or self.filter or self.show_all_done:
            self.put(0, max(start, left - len(tag) - 3), tag, self.muted, left - start - 2)
        x = 2
        accounts = self.cfg["accounts"]
        if self.show_usage:
            self.put(1, 2, "Click a tab or use ← →" if self.mouse else "← →  Switch tabs", self.muted)
            accounts = []
        for i, acc in enumerate(accounts):
            if width - x < 20:
                break
            label = fit(acc["label"], min(14, width - x - 17))
            if "provider" in acc:
                segment = f"{native.PROVIDERS[acc['provider']]} · {label}"
            else:
                five, seven = usage(acc["id"])
                pct = lambda v: v if v == "—" else v + "%"
                segment = f"{label}  5h {pct(five)}  7d {pct(seven)}"
            if i and x + len(segment) > width - 2:
                self.put(1, x, f"+{len(accounts)-i}", self.muted)
                break
            self.put(1, x, segment, self.acc_attr(acc["id"]), width - x - 2)
            x += len(segment) + 4

        self.tabs(width)

    def tabs(self, width):
        titles = ("Todo", "Working", "Needs you", "Done")
        compact = ("Todo", "Run", "Ask", "Done")
        for i, (key, _) in enumerate(COLS):
            x = 2 + i * (width - 4) // 4
            right = 2 + (i + 1) * (width - 4) // 4
            inner = right - x - 2
            count = str(len(self.bycol[key]))
            title = titles[i] if len(titles[i]) + len(count) + 1 <= inner else compact[i]
            label = fit(title, inner - len(count) - 1) + " " + count
            active = i == self.col
            color = self.pair["YELLOW"] if key == "needs" and self.bycol[key] else self.muted
            face = self.pair.get("ACTIVE", self.CYAN) | curses.A_BOLD if active else color
            # Keep the padded click target without relying on box-drawing glyph widths.
            text = label.center(inner)
            if active and "ACTIVE" not in self.pair:
                self.put(3, x, f"[{text}]", face, right - x)
            else:
                self.put(3, x + 1, text, face, inner)
            self.targets.append((x, 2, right, 5, i, None))

    def empty(self, width, height):
        if any(self.bycol.values()):
            title = ("No todos", "Nothing running", "You’re all caught up", "No completed tasks")[self.col]
            action = "← →  Browse other columns"
        elif self.filter:
            title, action = "No matching tasks", "/  Edit or clear the filter"
        elif self.view:
            title, action = "No tasks for this account", "0  Show all accounts"
        else:
            title, action = "Your board is empty", "n  Create your first task"
        y = 6 + max(0, (height - 14) // 3)
        x = max(2, (width - 30) // 2)
        if self.show_usage:
            accounts = self.cfg["accounts"]
            x = (width - 50) // 2
            y = 6 + max(0, (height - 19 - len(accounts)) // 3)
            self.put(y + 6, x, "Account", self.muted)
            mixed = any("provider" in acc for acc in accounts)
            for offset, label in ((18, "5h / Provider" if mixed else "5 hours"),
                                  (35, "7d / Access" if mixed else "7 days")):
                self.put(y + 6, x + offset, label, self.muted)
            for i, acc in enumerate(accounts):
                row = y + 8 + i
                if row >= height - 3:
                    self.put(row, x, f"+{len(accounts) - i} more accounts", self.muted)
                    break
                color = self.acc_attr(acc["id"])
                self.put(row, x, acc["label"], color | curses.A_BOLD, 16)
                if "provider" in acc:
                    self.put(row, x + 18, native.PROVIDERS[acc["provider"]], color, 16)
                    self.put(row, x + 35, native.status(acc), self.muted, width - x - 36)
                    continue
                for offset, value in zip((18, 35), usage(acc["id"])):
                    try:
                        filled = max(0, min(9, round(float(value) * 9 / 100)))
                    except ValueError:
                        self.put(row, x + offset, "—", self.muted)
                        continue
                    self.put(row, x + offset, "━" * filled, color)
                    self.put(row, x + offset + filled, "─" * (9 - filled), self.muted)
                    self.put(row, x + offset + 10, f"{value}%", w=6)
        self.put(y, x, title, curses.A_BOLD)
        self.put(y + 2, x, action, self.CYAN | curses.A_BOLD)
        if height >= 16 and not self.show_all_done:
            self.put(y + 3, x, "Tab  Show older completed tasks", self.muted)

    def column(self, ci, x, width, bottom):
        key = COLS[ci][0]
        cards = self.bycol[key]
        if not cards:
            self.put(6, x, ("No todos", "Nothing running", "All caught up", "No recent tasks")[ci], self.muted)
            return
        rows = max(1, (bottom - 6) // 4)
        sel = self.sel[key]
        start = max(0, min(self.top[key], sel, len(cards) - rows), sel - rows + 1)
        self.top[key] = start
        if len(cards) > rows:
            self.put(5, x, f"{start+1}–{min(start+rows,len(cards))} of {len(cards)}", self.muted)
        counts = Counter(c["directory"] for c in cards)
        for i, card in enumerate(cards[start:start + rows]):
            y = 7 + 4 * i
            directory = card["directory"]
            if not i or directory != cards[start + i - 1]["directory"]:
                count = f"  ({counts[directory]})"
                label = fit(self.directory_names[directory], width - len(count))
                self.put(y - 1, x, label + count, self.CYAN | curses.A_BOLD, width)
            self.targets.append((x, y, x + width, y + 3, ci, start + i))
            chosen = ci == self.col and start + i == sel
            mark = "✗" if card["failed"] else "★" if card["pinned"] else "●" if card["live"] else "·"
            color = self.RED if card["failed"] else self.CYAN if chosen else self.muted
            self.put(y, x, "›" if chosen else " ", self.CYAN | curses.A_BOLD)
            self.put(y, x + 2, f"{mark} {card['name']}", (color if chosen or card["failed"] else 0) | curses.A_BOLD, width - 2)
            ago = C.ago(card["updated"]) if card["updated"] else ""
            self.put(y + 1, x + 2, session_account(card),
                     self.acc_attr(card["account"]), width - len(ago) - 3)
            self.put(y + 1, x + width - len(ago), ago, self.muted)
            detail = card["detail"]
            if chosen and self.scr.getmaxyx()[0] >= 19 and not card["failed"]:
                detail = "Enter to start" if card["kind"] == "todo" else "Enter to chat"
            self.put(y + 2, x + 2, detail, self.RED if card["failed"] else self.muted, width - 2)

    def preview(self, card, y, width, height):
        self.put(y, 2, "─" * (width - 4), self.muted)
        state = "Todo" if card["kind"] == "todo" else (card["state"] or card["col"]) + (" · live" if card["live"] else "")
        self.put(y + 1, 2, "Result" if card["col"] == "done" and card["result"] else "Details", self.CYAN | curses.A_BOLD)
        path = card["cwd"].replace(str(HOME), "~")
        if card["kind"] == "native":
            parts = dict.fromkeys([session_label(card), account_label(card), card["model"], path])
            summary = " · ".join(parts)
        else:
            summary = f"{session_account(card)} · {state} · {card['id']} · {path}"
        self.put(y + 2, 2, summary, self.muted, width - 4)
        text = card["result"] if card["col"] == "done" and card["result"] else card["detail"]
        lines = height - y - 5 - bool(card["links"])
        for i, line in enumerate(textwrap.wrap(text, width - 4)[:lines]):
            self.put(y + 3 + i, 2, line, w=width - 4)
        if card["links"]:
            self.put(height - 3, 2, "  ".join(card["links"]), self.CYAN, width - 4)

    def draw(self):
        self.targets.clear()
        self.add_button = None
        self.scr.erase()
        h, width = self.scr.getmaxyx()
        if width < 36 or h < 12:
            self.put(0, 0, "Resize to 36 × 12 or larger")
            self.scr.refresh()
            return
        wide = width >= 96
        self.show_usage = (width >= 56 and h >= 21 and not any(self.bycol.values())
                           and not self.filter and not self.view and bool(self.cfg["accounts"]))
        self.header(width)
        card = self.current()
        bottom = h - 2
        if card and h >= 19:
            bottom = h - min(10, h - 10)
            self.preview(card, bottom, width, h)
        if not any(self.bycol.values()) or (not wide and not card):
            self.empty(width, h)
        elif wide:
            for i in range(4):
                self.column(i, 2 + i * (width - 4) // 4, (width - 4) // 4 - 1, bottom)
        else:
            self.column(self.col, 2, width - 4, bottom)
        if self.msg and time.time() - self.msg_at < 6:
            self.put(h - 2, 2, self.msg, self.RED if "error" in self.msg.lower() else self.muted, width - 4)
        keys = ["n New", "←→ Tabs", "/ Filter", "? Help", "q Quit"]
        if card:
            keys.insert(0, "Enter Start" if card["kind"] == "todo" else "Enter Chat")
        if width >= 82:
            keys.insert(-2, "0–9 Accounts")
        if len("   ".join(keys)) > width - 4:
            keys = ["n New", "←→ Tabs", "? Help", "q Quit" if width >= 37 else "q"]
        self.put(h - 1, 2, "   ".join(keys), self.CYAN, width - 4)
        self.scr.refresh()

    def ask(self, prompt, default=""):
        curses.curs_set(1)
        self.scr.timeout(-1)
        buf = list(default)
        while True:
            h, W = self.scr.getmaxyx()
            line = (" " + prompt + " " + "".join(buf))[-max(1, W - 2):]
            self.put(h - 1, 0, line.ljust(W - 1), self.CYAN | curses.A_BOLD)
            self.scr.move(h - 1, min(W - 1, len(line)))
            ch = self.scr.get_wch()
            if ch in ("\n", "\r", curses.KEY_ENTER):
                break
            if ch == "\x1b":
                buf = None; break
            if ch in (curses.KEY_BACKSPACE, "\x7f", "\b"):
                buf = buf[:-1]
            elif isinstance(ch, str) and ch.isprintable():
                buf.append(ch)
        curses.curs_set(0)
        self.scr.timeout(REFRESH_MS)
        return None if buf is None else "".join(buf).strip()

    def confirm(self, q):
        return (self.ask(q + " [y/N]") or "").lower().startswith("y")

    def pick(self, title, options, typed="or type a path"):
        h, W = self.scr.getmaxyx()
        self.scr.erase()
        y = 3
        self.put(y - 1, 2, f" {title} ".ljust(W - 4), self.CYAN | curses.A_BOLD)
        for i, o in enumerate(options, start=1):
            self.put(y + i - 1, 2, f" {i}  {o.replace(str(HOME), '~')}".ljust(W - 4), self.pair["TEXT"])
        if typed:
            self.put(y + len(options), 2, f" {typed} ".ljust(W - 4), self.muted)
        a = self.ask("number:" if not typed else "number or path:")
        if a is None:
            return None
        if a.isdigit() and 1 <= int(a) <= len(options):
            return options[int(a) - 1]
        return os.path.expanduser(a) if a and typed else None

    def open_chat(self, card):
        from .task_chat import conversation
        try:
            if self.mouse:
                curses.mousemask(0)
            curses.nonl()
            if card["kind"] == "native":
                self.focus_task = card["id"]
                native.conversation(self.scr, card)
            else:
                conversation(self.scr, card)
        except (EOFError, KeyboardInterrupt):
            pass
        finally:
            curses.nl()
            if self.mouse:
                curses.mousemask(self.mouse)
            self.scr.timeout(REFRESH_MS)
            curses.curs_set(0)
            board_colors(self.scr)
            self.scr.clear()
            self.msg = ""

    def click(self):
        _, x, y, _, buttons = curses.getmouse()
        if not buttons & (curses.BUTTON1_CLICKED | curses.BUTTON1_PRESSED):
            return
        if y == 0 and self.add_button and self.add_button[0] <= x < self.add_button[1]:
            self.add_account()
            return
        for left, top, right, bottom, col, index in self.targets:
            if left <= x < right and top <= y < bottom:
                self.col = col
                if index is not None:
                    self.sel[COLS[col][0]] = index
                    if self.current()["kind"] in ("agent", "native"):
                        self.enter()
                return

    def choose(self, title, options):
        """Select by click, number or arrows. Scroll long model lists."""
        if not options:
            return None
        index = 0
        self.scr.timeout(-1)
        try:
            while True:
                self.scr.erase()
                h, width = self.scr.getmaxyx()
                page = max(1, h - 4)
                first = max(0, min(index - page + 1, len(options) - page))
                self.put(0, 2, title, self.CYAN | curses.A_BOLD)
                for i, option in enumerate(options[first:first + page], first):
                    attr = self.CYAN | curses.A_BOLD if i == index else self.pair["TEXT"]
                    self.put(2 + i - first, 2, f"{'›' if i == index else ' '} {i+1:2}   {option}", attr, width - 4)
                self.put(h - 1, 2, "↑↓ Choose   Enter select   Esc back", self.muted)
                ch = self.scr.getch()
                if ch in (27, ord("q")):
                    return None
                if ch in (10, 13, curses.KEY_ENTER):
                    return index
                if ord("1") <= ch <= ord("9") and ch - ord("1") < len(options):
                    return ch - ord("1")
                if ch in (curses.KEY_UP, ord("k")):
                    index = (index - 1) % len(options)
                elif ch in (curses.KEY_DOWN, ord("j")):
                    index = (index + 1) % len(options)
                elif ch == curses.KEY_MOUSE:
                    _, _, y, _, buttons = curses.getmouse()
                    if buttons & (curses.BUTTON1_CLICKED | curses.BUTTON1_PRESSED) and 2 <= y < 2 + min(page, len(options)):
                        return first + y - 2
        finally:
            self.scr.timeout(REFRESH_MS)

    def add_account(self):
        from .cli import cmd_account
        providers = list(native.PROVIDERS)
        choices = []
        for provider in providers:
            mode = "Local" if provider in native.LOCAL else "API"
            if provider == "claude":
                mode = "Browser sign-in"
            if provider == "openai":
                mode = "API key · separate from ChatGPT login"
            choices.append(f"{native.PROVIDERS[provider]} · {mode}")
        choice = self.choose("Add account or model", choices)
        if choice is None:
            return
        provider = providers[choice]
        if provider != "claude":
            item = native.setup(self, provider)
            if item:
                self.say(f"Added {item['label']} · {native.status(item)} · n New task")
            return
        name = self.ask("Claude account name (Esc cancels):")
        if not name:
            return self.say("Account setup cancelled")
        if name.startswith("-"):
            return self.say("Account names cannot start with a dash")
        # Let the existing sign-in command own the terminal during browser login.
        curses.def_prog_mode()
        curses.endwin()
        try:
            account = cmd_account(["add", name])
        except KeyboardInterrupt:
            self.say("Account setup cancelled")
        except SystemExit as exc:
            self.say(str(exc))
        else:
            self.say(f"Added {account['label']}" + (" · Press 0 to show all accounts" if self.view else ""))
        finally:
            curses.reset_prog_mode()
            self.scr.clear()

    def new_todo(self):
        accs = self.cfg["accounts"]
        choice = self.choose("New task · choose account or model", [
            f"{native.PROVIDERS[a.get('provider', 'claude')]} · {a['label']}" +
            (f" · {a['model']}" if a.get("model") and a["model"] != a["label"] else "")
            for a in accs])
        if choice is None:
            return self.say("cancelled")
        acc = accs[choice]
        self.draw()
        cwd = self.pick("folder", recent_dirs())
        if not cwd:
            return self.say("cancelled")
        title = self.ask("title:")
        if not title:
            return self.say("cancelled")
        prompt = self.ask("prompt (empty = just a todo for now):") or ""
        if "provider" in acc:
            self.focus_task = native.create(acc, cwd, title, prompt)["id"]
            self.col = 0
            self.filter = ""
            if self.view:
                self.view = acc["id"]
            self.say("Added to Todo · Enter to review and send the prompt")
            return
        if self.view:
            self.view = acc["id"]
        todo = {"id": "t" + uuid.uuid4().hex[:7], "title": title, "account": acc["id"],
                "cwd": cwd.replace(str(HOME), "~"), "prompt": prompt, "created": now_utc().isoformat()}
        todos = load_todos(); todos.append(todo); save_todos(todos)
        self.col = 0
        self.say(f"added to TODO ({acc['label']}). enter on it to start")

    def enter(self):
        c = self.current()
        if not c:
            return
        if c["kind"] == "todo":
            todo = next((t for t in load_todos() if t["id"] == c["id"]), None)
            if not todo:
                return
            if not todo.get("prompt"):
                p = self.ask("prompt to start it with:")
                if not p:
                    return self.say("cancelled")
                todo["prompt"] = p
            self.say("starting…"); self.draw()
            jid, msg = launch_todo(todo)
            if jid:
                save_todos([t for t in load_todos() if t["id"] != todo["id"]])
                self.open_chat({**c, "kind": "agent", "client": "claude", "id": jid, "detail": todo["prompt"]})
                return
            self.say(msg)
            return
        self.open_chat(c)

    def handle(self, ch):
        c = self.current()
        k = COLS[self.col][0]
        n = len(self.bycol.get(k) or [])
        if ch == curses.KEY_MOUSE:
            self.click()
        elif ch == ord("+"):
            self.add_account()
        elif ch in (curses.KEY_RIGHT, ord("l")):
            self.col = (self.col + 1) % len(COLS)
        elif ch in (curses.KEY_LEFT, ord("h")):
            self.col = (self.col - 1) % len(COLS)
        elif ch in (curses.KEY_DOWN, ord("j")):
            self.sel[k] = min(n - 1, self.sel[k] + 1) if n else 0
        elif ch in (curses.KEY_UP, ord("k")):
            self.sel[k] = max(0, self.sel[k] - 1)
        elif ch in (curses.KEY_HOME, ord("g")):
            self.sel[k] = 0
        elif ch in (curses.KEY_END, ord("G")):
            self.sel[k] = max(0, n - 1)
        elif ch in (10, 13, curses.KEY_ENTER):
            self.enter()
        elif ch == ord("n"):
            self.new_todo()
        elif c and c["kind"] == "native" and ch in map(ord, "easxpd"):
            if ch == ord("e"):
                name = self.ask("new name:", c["name"])
                if name:
                    native.change(c, name=name)
            elif ch == ord("p"):
                native.change(c, pinned=not c["pinned"])
            elif ch == ord("d"):
                native.change(c, col="needs" if c["col"] == "done" else "done")
            elif ch == ord("x") and self.confirm("Archive this chat?"):
                native.change(c, col="archived")
            elif ch in (ord("a"), ord("s")):
                self.say("This chat runs in the foreground. Start a new task to change providers.")
        elif ch == ord("e") and c:
            name = self.ask("new name:", c["name"])
            if name:
                self.say(act_rename(c, name))
        elif ch == ord("a") and c:
            self.say(act_switch_account(c))
        elif ch == ord("s") and c and c["kind"] == "agent":
            if self.confirm(f"stop '{c['name']}'?"):
                r = claude("stop", c["id"], card=c)
                out = (r.stdout + r.stderr).strip().splitlines()
                self.say(out[-1] if out else "stopped")
        elif ch == ord("x") and c:
            if self.confirm(f"{'delete todo' if c['kind'] == 'todo' else 'archive'} '{c['name']}'?"):
                self.say(act_archive(c))
        elif ch == ord("p") and c:
            try:
                self.say(act_pin(c))
            except Exception as e:
                self.say(str(e))
        elif ord("0") <= ch <= ord("9"):
            i = ch - ord("0")
            accs = self.cfg["accounts"]
            self.view = None if i == 0 or i > len(accs) else accs[i - 1]["id"]
        elif ch == 9:
            self.show_all_done = not self.show_all_done
        elif ch == ord("/"):
            f = self.ask("filter:", self.filter)
            if f is not None:
                self.filter = f
        elif ch == ord("o"):
            try:
                self.say(act_organize())
            except SystemExit as e:
                self.say(str(e))
        elif ch == ord("?"):
            self.help()
        elif ch == ord("r"):
            self.say("refreshed")

    def help(self):
        h, W = self.scr.getmaxyx()
        self.scr.erase()
        lines = HELP.strip("\n").splitlines()
        y0 = max(1, (h - len(lines) - 2) // 2)
        for i, ln in enumerate([" keys"] + lines + ["", " any key to close"]):
            self.put(y0 + i, 4, ln.ljust(min(W - 8, 70)), self.pair["TEXT"])
        self.scr.timeout(-1); self.scr.getch(); self.scr.timeout(REFRESH_MS)

    def loop(self):
        while True:
            try:
                self.refresh_data()
            except Exception as e:
                self.say(f"load error: {e}")
            self.draw()
            ch = self.scr.getch()
            if ch == -1:
                continue
            if ch in (ord("q"), 27):
                return
            try:
                self.handle(ch)
            except Exception as e:  # never crash the board on one bad action
                self.say(f"error: {e}")


def run():
    os.environ.setdefault("ESCDELAY", "25")
    curses.wrapper(lambda scr: Board(scr).loop())
