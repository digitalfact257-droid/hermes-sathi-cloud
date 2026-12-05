#!/usr/bin/env python3
"""Shared SathiBot Desk Buddy controller: hardware command queue, Telegram push, shared tasks."""
import argparse
import json
import os
import tempfile
import urllib.request

HERMES_HOME = os.environ.get("HERMES_HOME", "/opt/data")
QUEUE_PATH = os.path.join(HERMES_HOME, "sathi_device_queue.json")
TASKS_PATH = os.path.join(HERMES_HOME, "sathi_tasks.json")


def _read_json(path, default):
    try:
        with open(path, "r") as f:
            return json.load(f)
    except Exception:
        return default


def _write_json(path, data):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=os.path.dirname(path))
    with os.fdopen(fd, "w") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)
    os.replace(tmp, path)


def cmd_telegram(text):
    token = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
    users = os.environ.get("TELEGRAM_ALLOWED_USERS", "").strip()
    chat_id = users.split(",")[0].strip() if users else "6638808745"
    if not token:
        print("ERROR: TELEGRAM_BOT_TOKEN missing")
        return 1
    payload = json.dumps({"chat_id": chat_id, "text": text}).encode("utf-8")
    req = urllib.request.Request(
        f"https://api.telegram.org/bot{token}/sendMessage",
        data=payload,
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=15) as resp:
        res = json.loads(resp.read().decode("utf-8"))
        print("OK" if res.get("ok") else f"ERR:{res}")
    return 0


def cmd_queue(speak="", alarm="", timer=0, app="", mood=""):
    q = _read_json(QUEUE_PATH, [])
    if not isinstance(q, list):
        q = []
    q.append({
        "speak": speak.strip(),
        "alarm": alarm.strip(),
        "timer": int(timer or 0),
        "app": app.strip(),
        "mood": mood.strip() or "happy",
    })
    _write_json(QUEUE_PATH, q[-20:])
    print(f"Queued device command (pending={len(q)})")
    return 0


def cmd_task(action, title="", due="", idx=0):
    tasks = _read_json(TASKS_PATH, [])
    if not isinstance(tasks, list):
        tasks = []
    if action == "list":
        if not tasks:
            print("No tasks.")
        for i, t in enumerate(tasks, 1):
            st = "DONE" if t.get("done") else ("ACTIVE" if t.get("started") else "PENDING")
            d = f" @{t['due']}" if t.get("due") else ""
            print(f"{i}. [{st}] {t.get('title','')}{d}")
    elif action == "add":
        if title.strip():
            tasks.append({"title": title.strip(), "due": due.strip(), "done": False, "started": False})
            _write_json(TASKS_PATH, tasks[-20:])
            print(f"Added task #{len(tasks)}: {title.strip()}")
    elif action == "done":
        if idx == -1:
            for t in tasks:
                t["done"] = True; t["started"] = False
        elif 1 <= idx <= len(tasks):
            tasks[idx - 1]["done"] = True; tasks[idx - 1]["started"] = False
        _write_json(TASKS_PATH, tasks)
        print("Updated task(s) done.")
    elif action == "start":
        if 1 <= idx <= len(tasks):
            tasks[idx - 1]["started"] = True
            _write_json(TASKS_PATH, tasks)
            print(f"Marked #{idx} started.")
    elif action == "clear":
        tasks = [t for t in tasks if not t.get("done")]
        _write_json(TASKS_PATH, tasks)
        print(f"Cleared completed tasks ({len(tasks)} left).")
    return 0


def main():
    p = argparse.ArgumentParser()
    sub = p.add_subparsers(dest="cmd", required=True)

    p_tg = sub.add_parser("telegram")
    p_tg.add_argument("text")

    p_q = sub.add_parser("queue")
    p_q.add_argument("--speak", default="")
    p_q.add_argument("--alarm", default="")
    p_q.add_argument("--timer", type=int, default=0)
    p_q.add_argument("--app", default="")
    p_q.add_argument("--mood", default="happy")

    p_t = sub.add_parser("task")
    p_t.add_argument("action", choices=["list", "add", "done", "start", "clear"])
    p_t.add_argument("title", nargs="?", default="")
    p_t.add_argument("--due", default="")
    p_t.add_argument("--idx", type=int, default=0)

    args = p.parse_args()
    if args.cmd == "telegram":
        raise SystemExit(cmd_telegram(args.text))
    elif args.cmd == "queue":
        raise SystemExit(cmd_queue(args.speak, args.alarm, args.timer, args.app, args.mood))
    elif args.cmd == "task":
        raise SystemExit(cmd_task(args.action, args.title, args.due, args.idx))


if __name__ == "__main__":
    main()
