"""Terminal-only model profiles and tasks, separate from Claude daemon jobs."""
import json
import os
import uuid
from datetime import datetime, timezone
from functools import partial
from pathlib import Path

from . import core, paths

PROVIDERS = {
    "claude": "Claude Code",
    "openai": "OpenAI GPT",
    "gemini": "Gemini",
    "deepseek": "DeepSeek",
    "groq": "Groq",
    "anthropic": "Anthropic",
    "ollama": "Ollama",
    "lmstudio": "LM Studio",
}
LOCAL = {"ollama", "lmstudio"}


def runtime():
    from .task_chat import chat_class
    chat_class()  # Locate the installed package or sibling checkout.
    from loft_cli import providers
    if not hasattr(providers, "local_models"):
        raise RuntimeError("Update loft-cli to use the provider menu.")
    return providers


def profiles():
    path = paths.config_dir() / "ai-profiles.json"
    if not path.exists():
        return []
    return json.loads(path.read_text())


def status(profile):
    provider = profile["provider"]
    if provider in LOCAL:
        return "Local"
    key = runtime().key_name(provider, profile["profile"])
    return "API key set" if os.getenv(key) else f"Set {key}"


def setup(ui, provider):
    api = runtime()
    from loft_cli.actions import redact
    profile = ""
    model = ""
    if provider in LOCAL:
        models = api.local_models(provider)
        if models:
            index = ui.choose("Local model", models + ["Enter a model ID"])
            if index is None:
                return
            if index < len(models):
                model = models[index]
        else:
            ui.scr.erase()
            ui.put(2, 2, "No models found. Start Ollama or LM Studio and load a model.")
    else:
        prefix = provider.upper() + "_"
        suffix = "_API_KEY"
        names = [api.key_name(provider)]
        names.extend(sorted(k for k in os.environ if k.startswith(prefix) and k.endswith(suffix)
                            and k != names[0] and k[len(prefix):-len(suffix)]))
        if len(names) > 1:
            choice = ui.choose("API key environment variable", names)
            if choice is None:
                return
            profile = names[choice][len(prefix):-len(suffix)] if choice else ""
        key = api.key_name(provider, profile)
        ui.scr.erase()
        ui.put(1, 2, PROVIDERS[provider] + " · API billing", ui.CYAN)
        ui.put(3, 2, f"{key}  " + ("set" if os.getenv(key) else "missing"))
        ui.put(4, 2, "Set the key in your shell. Never paste it here.")
    if not model:
        model = ui.ask("Model ID:")
    if not model:
        return
    name = ui.ask("Profile name:", model if provider in LOCAL else "Default")
    if not name:
        return
    if redact(name) != name or redact(model) != model:
        raise ValueError("Use a label and model ID only.")
    items = profiles()
    if any(p["provider"] == provider and p["label"].casefold() == name.casefold() for p in items):
        raise ValueError("Profile name already in use for this provider.")
    item = dict(id="ai-" + uuid.uuid4().hex, label=name, provider=provider, profile=profile,
                model=model, color="cyan" if provider in LOCAL else "purple")
    paths.write_private(paths.config_dir() / "ai-profiles.json", json.dumps(items + [item]))
    return item


def location(task_id):
    return paths.data_dir() / "ai-tasks" / (task_id + ".json")


def save(task):
    task["updated"] = datetime.now(timezone.utc).isoformat()
    paths.write_private(location(task["id"]), json.dumps(task))


def create(profile, cwd, name, prompt):
    runtime()
    from loft_cli.actions import redact
    root = Path(cwd).expanduser().resolve()
    if not root.is_dir():
        raise ValueError("Choose an existing project directory.")
    task = dict(id="chat-" + uuid.uuid4().hex, account=profile["id"], name=redact(name),
                cwd=str(root), prompt=redact(prompt), model=profile["model"],
                col="todo", history=[], pinned=False, tools=True)
    save(task)
    return task


def cards(accounts):
    by_id = {a["id"]: a for a in accounts if "provider" in a}
    result = []
    if not by_id:
        return result
    for file in (paths.data_dir() / "ai-tasks").glob("chat-*.json"):
        task = json.loads(file.read_text())
        acc = by_id.get(task["account"])
        if not acc or file.stem != task["id"] or task["col"] == "archived":
            continue
        text = task["history"][-1]["content"] if task["history"] else task["prompt"]
        result.append(dict(kind="native", id=task["id"], name=task["name"], account=acc["id"],
                           profile=acc, client=PROVIDERS[acc["provider"]], model=task["model"],
                           cwd=task["cwd"], folderName=Path(task["cwd"]).name,
                           detail=text or task["model"], result=text, updated=core.parse_t(task["updated"]),
                           col=task["col"], state=task["model"], pinned=task["pinned"],
                           links=[], live=False, failed=False))
    return result


def change(card, **fields):
    task = json.loads(location(card["id"]).read_text())
    task.update(fields)
    save(task)


def conversation(screen, card):
    from .task_chat import chat_class
    api = runtime()
    from loft_cli.__main__ import turn
    from loft_cli.actions import Workspace, redact
    task = json.loads(location(card["id"]).read_text())
    profile = card["profile"]
    provider = profile["provider"]
    root = Path(task["cwd"])
    if not root.is_dir():
        raise RuntimeError("Task directory is missing.")

    class NativeChat(chat_class()):
        def key(self):
            key = super().key()
            return "\x04" if key == "\x1b" and self.review is None else key

        def footer(self):
            if self.review is not None or self.offset or self.status:
                return super().footer()
            mode = "Tools" if task.get("tools", True) else "Text"
            return f"Enter send   Esc board   {mode}" if self.width < 55 else f"Enter send   Esc board   /tools {mode.lower()}   /help"

    screen.timeout(-1)
    label = PROVIDERS[provider]
    if profile["label"] != profile["model"]:
        label += " · " + profile["label"]
    ui = NativeChat(screen, root, label, task["model"], False, task["history"])
    workspace = Workspace(root, ui.approve)
    client = partial(api.complete, profile=profile["profile"])
    ui.draft = task["prompt"]
    ui.pos = len(ui.draft)
    while True:
        prompt = ui.read()
        if prompt in ("/exit", "/back"):
            return
        if prompt == "/done":
            task["col"] = "done"
            save(task)
            return
        if prompt == "/tools":
            task["tools"] = not task.get("tools", True)
            save(task)
            ui.add("Activity", "Tools enabled" if task["tools"] else "Text only · tools disabled")
            continue
        if prompt.startswith("/model "):
            ui.model = task["model"] = redact(prompt.split(maxsplit=1)[1])
            save(task)
            continue
        if prompt.startswith("/"):
            ui.add("Commands", "/model ID  Change this task's model\n/tools  Toggle tools and text only\n/done  Mark complete\n/back  Return to board")
            continue
        ui.add("You", prompt)
        ui.status = "Working…"
        ui.draw()
        try:
            answer = turn(provider, ui.model, task["history"], prompt, workspace if task.get("tools", True) else None,
                          client=client, progress=ui.show)
        except (RuntimeError, OSError, ValueError, KeyboardInterrupt) as exc:
            ui.add("Error", str(exc) or "Interrupted")
            ui.draft, ui.pos = prompt, len(prompt)
            continue
        ui.add("Loft", answer)
        task["history"] = task["history"][-18:] + [dict(role="user", content=redact(prompt)),
                                                   dict(role="assistant", content=answer)]
        task.update(prompt="", col="needs")
        save(task)
