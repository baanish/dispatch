"""Read-only herdr view of a Codex Cloud run. The headless relay owns the task."""

import contextlib
import json
import os
from pathlib import Path
import re
import sys
import time

from .config import active_config
from .errors import DispatchError
from .policy import policy
from .processes import resolve_python
from .records import dispatch_home, load_record, open_regular_fd, read_regular_bytes
from .substrates.herdr import HerdrClient, HerdrSubstrate
from .substrates.paneshell import PANE_SHELL


PR_URL = re.compile(r"https://github\.com/[\w-]+/[\w.-]+/pull/[1-9][0-9]*", re.ASCII)
SENSITIVE = re.compile(
    r"bearer\s|(?:token|password|secret|api[_-]?key)[\"']?\s*[:=]|"
    r"https?://[^/\s]+@|[?&](?:signature|key)=|"
    r"\b(?:gh[pousr]_|github_pat_|sk-[\w-]{12}|AKIA[A-Z0-9]{16})",
    re.IGNORECASE)
# Long enough to see how the run ended. The answer itself stays in out.md.
CLOSE_SECONDS = 30


def open_view(rec):
    pinned = os.environ.get("DISPATCH_SUBSTRATE", "").strip() or active_config().substrate
    if pinned == "headless":
        return
    herdr = HerdrSubstrate(HerdrClient(repair=False))
    pane = None
    try:
        if not herdr.available():
            return
        env = {"DISPATCH_HOME": str(dispatch_home().resolve()),
               "PYTHONPATH": str(Path(__file__).resolve().parent.parent)}
        pane = herdr.open(rec["id"], focus=False)
        herdr.wait_for_shell(pane)
        herdr.send_line(pane, PANE_SHELL.export_line(env.items()))
        argv = [resolve_python(), "-P", "-u", "-m", "dispatch.cloud_pane", rec["id"]]
        # The pane closes with its shell, so the view can end no pane but its own.
        herdr.send_line(pane, PANE_SHELL.command_line([], argv) + "; exit")
        rec["cloud_pane"] = pane.id
    except (OSError, DispatchError) as exc:
        print(f"dispatch: no cloud pane: {exc}", file=sys.stderr)
        if pane:
            with contextlib.suppress(OSError, DispatchError):
                herdr.close(pane)


def linked_pr(directory):
    with contextlib.suppress(OSError, DispatchError):
        url = read_regular_bytes(directory / "pr.url", 1024).decode("ascii", "replace").strip()
        if PR_URL.fullmatch(url):
            return url
    return ""


def event_output(line):
    try:
        event = json.loads(line)
    except (ValueError, RecursionError):
        return ""
    if not isinstance(event, dict):
        return ""
    kind = event.get("type")
    if kind == "turn.failed":
        error = event.get("error")
        if isinstance(error, dict) and isinstance(error.get("message"), str):
            return f"turn.failed: {error['message']}"
        return kind
    if kind in ("thread.started", "turn.started"):
        return kind
    item = event.get("item")
    if not isinstance(item, dict) or kind not in ("item.started", "item.completed"):
        return ""
    if item.get("type") == "agent_message" and kind == "item.completed":
        return item.get("text") if isinstance(item.get("text"), str) else ""
    if item.get("type") in ("command_execution", "file_change", "mcp_tool_call"):
        code = item.get("exit_code")
        result = f" (exit {code})" if isinstance(code, int) else ""
        return f"{item['type']} {kind.split('.')[1]}{result}"
    return ""


def follow(run_id):
    rec = load_record(run_id)
    directory = Path(rec["dir"])
    print(f"Codex Cloud: {run_id}")
    if rec.get("state") not in policy().terminal_states:
        print("Dispatch: running")
    offset = 0
    last = ""
    while True:
        state = rec.get("state")
        with contextlib.suppress(FileNotFoundError):
            with os.fdopen(open_regular_fd(directory / "pane.log", os.O_RDONLY), "rb") as log:
                log.seek(offset)
                for line in log:
                    if not line.endswith(b"\n") and state not in policy().terminal_states:
                        break
                    offset += len(line)
                    text = event_output(line)
                    if text:
                        last = text
                        display(text)
        if state in policy().terminal_states:
            break
        time.sleep(1)
        rec = load_record(run_id)
    print(f"Dispatch: {state}")
    if state == "done":
        answer = read_regular_bytes(directory / "out.md", -1)
        text = answer.decode("utf-8", "replace")
        if text.strip() != last.strip():
            display(text)
    url = linked_pr(directory)
    if rec.get("expect_pr") and not url:
        print(f"Waiting for dispatch link-pr {run_id} <url> (Ctrl+C to close)")
        while not url:
            time.sleep(2)
            url = linked_pr(directory)
    if url:
        print(url)
    print(f"Saved in {directory}. Closing in {CLOSE_SECONDS} seconds.")
    time.sleep(CLOSE_SECONDS)


def display(text):
    if "PRIVATE KEY" in text:
        print("[redacted]")
        return
    for line in text.splitlines():
        clean = "".join(c for c in line if c.isprintable() or c == "\t")
        print("[redacted]" if SENSITIVE.search(clean) else clean)


if __name__ == "__main__":
    with contextlib.suppress(KeyboardInterrupt):
        follow(sys.argv[1])
