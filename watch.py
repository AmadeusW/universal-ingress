#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.12"
# dependencies = [
#     "pyyaml",
#     "websockets>=14",
# ]
# ///
"""watch.py - Universal Ingress Watcher for Obsidian Vault

Holds a websocket open to universal-ingress (/watch), and for each pushed event writes the raw
payload to Daily/attachments and integrates the note into the Obsidian daily note.
On connect the server replays everything after last_seq, so a restart or dropped
connection never loses events. Reconnects automatically with backoff.

`watch.py --once` instead does a single GET /pull of everything after last_seq and exits,
for cron or any setup that can't keep a process running.
"""
from __future__ import annotations

import argparse
import asyncio
import datetime as dt
import json
import logging
import os
import re
import subprocess
import sys
import time
import urllib.request
from pathlib import Path
from typing import Any, Callable

import websockets
import yaml

CONFIG_RELATIVE_PATH = Path("Setup/universal-ingress.json")
DEV_VARS_PATH = Path(__file__).resolve().with_name(".dev.vars")
HERMES_ENV_PATH = Path(os.path.expanduser("~/.hermes/.env"))

DEFAULT_PULL_ENDPOINT = "https://universal-ingress.operator-notes.workers.dev/pull"
DEFAULT_WATCH_ENDPOINT = "wss://universal-ingress.operator-notes.workers.dev/watch"
PING_INTERVAL_SECONDS = 30
MAX_BACKOFF_SECONDS = 60


def load_setting(name: str, env_path: Path) -> str | None:
    """Read a watcher setting from the environment or the given vars file."""
    value = os.environ.get(name, "").strip()
    if value:
        return value

    if env_path.exists():
        for line in env_path.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line or line.startswith("#"):
                continue
            if "=" in line:
                k, v = line.split("=", 1)
                k = k.strip()
                v = v.strip().strip('"').strip("'")
                if k == name:
                    return v or None

    return None


def load_config(config_path: Path) -> dict[str, Any]:
    """Read configuration from Setup/universal-ingress.json."""
    if not config_path.exists():
        default_cfg = {
            "endpoint": DEFAULT_PULL_ENDPOINT,  # used by --once
            "watch_endpoint": DEFAULT_WATCH_ENDPOINT,
            "last_seq": 0,
            "daily_folder": "Daily",
            "attachments_folder": "Daily/attachments",
            "log_file": "Setup/universal-ingress.log",
            "default_tags": ["ingress"],
        }
        config_path.parent.mkdir(parents=True, exist_ok=True)
        config_path.write_text(json.dumps(default_cfg, indent=2) + "\n", encoding="utf-8")
        return default_cfg

    with open(config_path, "r", encoding="utf-8") as f:
        return json.load(f)


def save_config(cfg: dict[str, Any], config_path: Path) -> None:
    """Save configuration and updated cursor to Setup/universal-ingress.json."""
    config_path.parent.mkdir(parents=True, exist_ok=True)
    with open(config_path, "w", encoding="utf-8") as f:
        json.dump(cfg, f, indent=2)
        f.write("\n")


def setup_logger(vault_root: Path, log_rel_path: str) -> logging.Logger:
    logger = logging.getLogger("universal-ingress")
    logger.setLevel(logging.INFO)
    logger.handlers.clear()

    formatter = logging.Formatter("[%(asctime)s] %(levelname)s: %(message)s")

    ch = logging.StreamHandler(sys.stdout)
    ch.setFormatter(formatter)
    logger.addHandler(ch)

    log_file = vault_root / log_rel_path
    log_file.parent.mkdir(parents=True, exist_ok=True)
    fh = logging.FileHandler(log_file, encoding="utf-8")
    fh.setFormatter(formatter)
    logger.addHandler(fh)

    return logger


def pull_events(endpoint: str, after_seq: int, token: str) -> list[dict[str, Any]]:
    """Query ingress worker for events after sequence number."""
    url = f"{endpoint}?after={after_seq}"
    headers = {
        "Authorization": f"Bearer {token}",
        "User-Agent": "curl/8.6.0",
    }
    req = urllib.request.Request(url, headers=headers)
    with urllib.request.urlopen(req, timeout=15) as resp:
        data = json.loads(resp.read().decode("utf-8"))
        return data.get("events", [])


def handle_event(event: dict[str, Any], cfg: dict[str, Any], logger: logging.Logger, vault_root: Path) -> None:
    """Integrate an event unless already handled. integrate_event advances the cursor."""
    seq = event.get("seq", 0)
    if seq <= int(cfg.get("last_seq", 0)):
        return  # delivery is at-least-once, so skip what we already handled
    integrate_event(event, cfg, logger, vault_root)


def extract_title(text: str, default: str = "Note") -> str:
    """Generate a clean title from note text."""
    clean = text.strip().replace("\n", " ")
    if not clean:
        return default
    # If first sentence is short enough, use it
    m = re.match(r"^([^.!?]{5,60})[.!?]", clean)
    if m:
        return m.group(1).strip()
    words = clean.split()
    if len(words) <= 7:
        return clean
    return " ".join(words[:7]) + "..."


def read_daily_note_frontmatter(content: str) -> tuple[dict[str, Any], str]:
    """Parse YAML frontmatter and body from note."""
    if content.startswith("---"):
        parts = content.split("---", 2)
        if len(parts) >= 3:
            fm_text = parts[1]
            body = parts[2]
            try:
                fm = yaml.safe_load(fm_text) or {}
                return fm, body
            except Exception:
                pass
    return {}, content


def serialize_daily_note(fm: dict[str, Any], body: str) -> str:
    """Format frontmatter and body back into markdown."""
    fm_lines = ["---"]
    for k, v in fm.items():
        if k == "tags" and isinstance(v, list):
            fm_lines.append("tags:")
            for tag in v:
                fm_lines.append(f"  - {tag}")
        else:
            fm_lines.append(f"{k}: {v}")
    fm_lines.append("---")
    
    body = body.lstrip("\r\n")
    return "\n".join(fm_lines) + "\n" + body


def integrate_event(event: dict[str, Any], cfg: dict[str, Any], logger: logging.Logger, vault_root: Path) -> None:
    """Process a single event into attachment storage and daily note."""
    seq = event.get("seq")
    source = event.get("source", "ingress")
    ext_id = event.get("externalId", f"evt-{seq}")
    received_at_ms = event.get("receivedAt", int(dt.datetime.now().timestamp() * 1000))
    content_type = event.get("contentType", "text/plain")
    raw_payload = event.get("payload", "")

    # Parse payload if JSON
    parsed_payload: dict[str, Any] = {}
    transcription = ""
    recorded_at_ms = received_at_ms

    if content_type == "application/json" and isinstance(raw_payload, str):
        try:
            parsed_payload = json.loads(raw_payload)
            transcription = parsed_payload.get("transcription", "")
            if "recordedAt" in parsed_payload and parsed_payload["recordedAt"]:
                recorded_at_ms = parsed_payload["recordedAt"]
        except Exception as e:
            logger.warning("Failed to parse event JSON payload: %s", e)
            transcription = raw_payload
    else:
        transcription = str(raw_payload)

    # Calculate local timestamp
    local_dt = dt.datetime.fromtimestamp(recorded_at_ms / 1000.0)
    date_str = local_dt.strftime("%Y-%m-%d")
    folder_ts = local_dt.strftime("%Y-%m-%d-%H%M%S")

    logger.info("Processing seq=%s source=%s date=%s ts=%s", seq, source, date_str, folder_ts)

    # 1. Save raw attachment
    att_dir = vault_root / cfg.get("attachments_folder", "Daily/attachments") / folder_ts
    att_dir.mkdir(parents=True, exist_ok=True)
    att_filename = f"{source}-{ext_id}.json"
    att_path = att_dir / att_filename
    with open(att_path, "w", encoding="utf-8") as f:
        json.dump(event, f, indent=2)
    logger.info("Saved raw event attachment to %s", att_path)

    # 2. Daily note path
    daily_dir = vault_root / cfg.get("daily_folder", "Daily")
    daily_dir.mkdir(parents=True, exist_ok=True)
    daily_file = daily_dir / f"{date_str}.md"

    if not daily_file.exists():
        template_file = daily_dir / "Template.md"
        if template_file.exists():
            tmpl = template_file.read_text(encoding="utf-8")
            initial_content = tmpl.replace("{{date:YYYY-MM-DD}}", date_str)
        else:
            initial_content = f"---\ncreated: {date_str}\ntags:\n  - daily-notes\n---\n"
        daily_file.write_text(initial_content, encoding="utf-8")
        logger.info("Created new daily note: %s", daily_file)

    note_text = daily_file.read_text(encoding="utf-8")
    fm, body = read_daily_note_frontmatter(note_text)

    # 3. Merge tags
    tags: list[str] = []
    existing_tags = fm.get("tags", [])
    if isinstance(existing_tags, list):
        tags = [str(t) for t in existing_tags]
    elif isinstance(existing_tags, str):
        tags = [existing_tags]

    to_add = list(cfg.get("default_tags", ["ingress", "pebble"]))
    if source and source not in to_add:
        to_add.append(source)

    for t in to_add:
        if t not in tags:
            tags.append(t)
    fm["tags"] = tags

    # 4. Format entry
    title = extract_title(transcription, default=f"{source.capitalize()} Note")
    rel_att_path = f"attachments/{folder_ts}/{att_filename}"

    entry_lines = [
        f"## {title}",
        "",
        f"[[{rel_att_path}|verbal]]",
        "",
        f"> {transcription.strip()}",
        "",
        "---",
        "",
    ]
    entry_text = "\n".join(entry_lines)

    # 5. Insert under "# Received notes"
    section_header = "# Received notes"
    if section_header in body:
        # Split at section header and append
        parts = body.split(section_header, 1)
        pre = parts[0] + section_header + "\n\n"
        post = parts[1].strip()
        if post:
            new_body = pre + post + "\n\n" + entry_text
        else:
            new_body = pre + entry_text
    else:
        # Append section at bottom
        body_stripped = body.rstrip()
        if body_stripped:
            new_body = body_stripped + "\n\n" + section_header + "\n\n" + entry_text
        else:
            new_body = section_header + "\n\n" + entry_text

    # Write updated daily note
    updated_content = serialize_daily_note(fm, new_body)
    daily_file.write_text(updated_content, encoding="utf-8")
    logger.info("Integrated event into %s under '%s'", daily_file, title)

    # Save cursor immediately after vault writes succeed
    if seq is not None and int(seq) > int(cfg.get("last_seq", 0)):
        cfg["last_seq"] = int(seq)
        save_config(cfg, vault_root / CONFIG_RELATIVE_PATH)
        logger.info("Updated cursor last_seq to %d", seq)

    if cfg.get("invoke_hermes", True):
        invoke_hermes_for_event(transcription, rel_att_path, daily_file, source, logger)


def invoke_hermes_for_event(
    transcription: str,
    rel_att_path: str,
    daily_file: Path,
    source: str,
    logger: logging.Logger,
) -> None:
    """Trigger Hermes Agent to act on incoming note if actionable."""
    prompt = f"""A new note was received via Universal Ingress from {source}:
\"{transcription.strip()}\"

Attachment: [[{rel_att_path}|verbal]]
Daily Note: {daily_file}

Your task is to review the note:
1. The transcription may be both imperfect and literal. 
Interpret what the author intended. Minimally rewrite fragments that need correction, only if needed. If not sure, mark it with [?] and follow with ["verbatim"] sentence.
2. Synthesize a brief H2 header for the note entry, 
follow with the attachment link and the blockquoted (potentially rewritten) note. 
3. Check if the note asks you to do something, asks a question, or has clear action items.
If it is actionable and safe to do, perform the requested work or research.
4. Handle your answer (interpretation or findings):
4.a Preface all assistant-written content with a robot emoji (🤖).
4.b If the note or task refers to a specific project, append it there, and within the daily note print a link to there.
4.c If the note mentions Max or Zoe, append it to `Kids/Diary staging area.md` (under the date and child section), and within the daily note print a link to [[Kids/Diary staging area]].
4.d If the note is not related to any project, write your answer after the quote
4.e If the interpretation is the same as the quote, no answer is required.
5. Finish the note with the trailing '---' divider).
"""
    logger.info("Invoking Hermes for event from %s...", source)
    try:
        env = os.environ.copy()
        user_bin = str(Path.home() / ".local" / "bin")
        if user_bin not in env.get("PATH", ""):
            env["PATH"] = f"{user_bin}:{env.get('PATH', '')}"

        p = subprocess.run(
            ["hermes", "chat", "-Q", "-s", "obsidian,codex-delegate", "--query-file", "-"],
            input=prompt,
            text=True,
            capture_output=True,
            timeout=600,
            env=env,
        )
        if p.returncode == 0:
            logger.info("Hermes invocation completed successfully.")
        else:
            logger.warning(
                "Hermes invocation exited with code %s: %s",
                p.returncode,
                p.stderr.strip(),
            )
    except Exception as e:
        logger.error("Failed to invoke Hermes: %s", e)


def get_boottime() -> float:
    """Return boottime in seconds (includes sleep/suspend time on Linux)."""
    if hasattr(time, "CLOCK_BOOTTIME"):
        return time.clock_gettime(time.CLOCK_BOOTTIME)
    return time.time()


async def sleep_detector(ws: websockets.ClientConnection, logger: logging.Logger) -> None:
    """Detect when the machine wakes from sleep and tear down the stale socket."""
    check_interval = 3.0
    last_time = get_boottime()
    while True:
        await asyncio.sleep(check_interval)
        now = get_boottime()
        gap = now - last_time
        last_time = now
        # If actual time jumped by more than check_interval + 5s, the system was suspended
        if gap > check_interval + 5.0:
            logger.info("System resumed from sleep (gap of %.1fs). Reconnecting websocket...", gap)
            await ws.close()
            break


async def keepalive(ws: websockets.ClientConnection, last_seen: list[float], logger: logging.Logger) -> None:
    """Application-level ping; the server answers 'pong' without waking its Durable Object."""
    while True:
        await asyncio.sleep(PING_INTERVAL_SECONDS)
        # If no message or pong has been received in 2 ping intervals, connection is dead
        idle = time.monotonic() - last_seen[0]
        if idle > PING_INTERVAL_SECONDS * 2:
            logger.warning("No pong/message received in %.1fs (connection dead). Reconnecting...", idle)
            await ws.close()
            break
        try:
            await ws.send("ping")
        except Exception as e:
            logger.warning("Failed to send keepalive ping: %s", e)
            await ws.close()
            break


async def process_events(queue: asyncio.Queue[dict[str, Any] | None], cfg: dict[str, Any], logger: logging.Logger, vault_root: Path) -> None:
    """Handle queued events one at a time until a None sentinel arrives.

    Runs separately from the socket reader so a slow event (Hermes can take minutes)
    never stops us from reading pongs. handle_event runs in a thread to keep the loop free.
    """
    while (event := await queue.get()) is not None:
        await asyncio.to_thread(handle_event, event, cfg, logger, vault_root)


async def watch_once(
    cfg: dict[str, Any], token: str, logger: logging.Logger, vault_root: Path, on_connected: Callable[[], None]
) -> None:
    """One connection: replay from the cursor, then handle events as they are pushed."""
    endpoint = cfg.get("watch_endpoint", DEFAULT_WATCH_ENDPOINT)
    last_seq = int(cfg.get("last_seq", 0))
    url = f"{endpoint}?after={last_seq}"

    logger.info("Connecting to %s with after=%d", endpoint, last_seq)
    async with websockets.connect(
        url,
        additional_headers={"Authorization": f"Bearer {token}"},
        user_agent_header="curl/8.6.0",
        ping_interval=None,  # we send our own text pings
    ) as ws:
        logger.info("Connected")
        on_connected()
        last_seen = [time.monotonic()]
        queue: asyncio.Queue[dict[str, Any] | None] = asyncio.Queue()
        worker = asyncio.create_task(process_events(queue, cfg, logger, vault_root))
        # If the worker dies (an event failed to integrate), drop the connection so the error surfaces below.
        worker.add_done_callback(lambda _: asyncio.ensure_future(ws.close()))
        watchdogs = [
            asyncio.create_task(keepalive(ws, last_seen, logger)),
            asyncio.create_task(sleep_detector(ws, logger)),
        ]
        try:
            async for message in ws:
                last_seen[0] = time.monotonic()
                if message == "pong":
                    continue
                for event in json.loads(message).get("events", []):
                    queue.put_nowait(event)
        finally:
            for task in watchdogs:
                task.cancel()
        # Let the worker finish what it already has, so a reconnect can't replay an event still in flight.
        queue.put_nowait(None)
        await worker  # re-raises if an event failed


def pull_once(cfg: dict[str, Any], token: str, logger: logging.Logger, vault_root: Path) -> None:
    """Fetch everything after last_seq with GET /pull, handle it, and return."""
    endpoint = cfg.get("endpoint", DEFAULT_PULL_ENDPOINT)
    last_seq = int(cfg.get("last_seq", 0))

    logger.info("Pulling %s with after=%d", endpoint, last_seq)
    events = pull_events(endpoint, last_seq, token)
    logger.info("Received %d new event(s)", len(events))
    for event in events:
        handle_event(event, cfg, logger, vault_root)


async def watch_forever(cfg: dict[str, Any], token: str, logger: logging.Logger, vault_root: Path) -> None:
    backoff = 1
    connected_at: float | None = None

    def mark_connected() -> None:
        nonlocal connected_at
        connected_at = time.monotonic()

    while True:
        connected_at = None
        try:
            await watch_once(cfg, token, logger, vault_root, mark_connected)
            logger.warning("Connection closed")
        except Exception as e:
            logger.warning("Connection lost: %s", e)

        # A connection that stayed up (even idle, even closed by our own sleep detector) was healthy.
        if connected_at is not None and time.monotonic() - connected_at >= PING_INTERVAL_SECONDS:
            backoff = 1
        logger.info("Reconnecting in %ds", backoff)
        await asyncio.sleep(backoff)
        backoff = min(backoff * 2, MAX_BACKOFF_SECONDS)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("--once", action="store_true", help="pull new events once over HTTP and exit")
    args = parser.parse_args()

    vault_path = load_setting("VAULT_ROOT", DEV_VARS_PATH)
    if not vault_path:
        parser.error("set VAULT_ROOT in .dev.vars or the environment to the path of your Obsidian vault")
    vault_root = Path(vault_path).expanduser()
    if not vault_root.is_dir():
        parser.error(f"VAULT_ROOT is not an existing directory: {vault_root}")

    token = load_setting("UNIVERSAL_INGRESS_READ_TOKEN", HERMES_ENV_PATH)
    if not token:
        parser.error("set UNIVERSAL_INGRESS_READ_TOKEN in the environment or ~/.hermes/.env")
    cfg = load_config(vault_root / CONFIG_RELATIVE_PATH)
    logger = setup_logger(vault_root, cfg.get("log_file", "Setup/universal-ingress.log"))

    if args.once:
        pull_once(cfg, token, logger, vault_root)
    else:
        asyncio.run(watch_forever(cfg, token, logger, vault_root))


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        pass
