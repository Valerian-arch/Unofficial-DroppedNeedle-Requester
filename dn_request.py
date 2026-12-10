#!/usr/bin/env python3
"""Send a DroppedNeedle request plan in small batches.

The plan comes from csv_to_plan.py. The script keeps its own record of what
it has sent (a state file and a log next to the plan), so you can stop it and
start it again at any time without sending a song twice.

Safety checks:
  * Without --start it only shows a preview: no login, no requests.
  * The password is typed in each time (or comes from the DN_PASSWORD
    environment variable). It is never saved.
  * Before each batch it reads DroppedNeedle's request history and skips any
    song the server already knows (requested before, by anyone).
  * With LIBRARY_CHECK set (see library.py), it also skips songs already in
    your library. The library list is read once per run.
  * Each song is marked "pending" before it is sent and cleared only when the
    server answers. If the answer is lost (timeout, server error), the script
    stops and the song stays pending until you run --resolve-pending.
  * If the server refuses a song (an HTTP 4xx answer), the song is recorded as
    rejected and the script moves on. Three refusals in a row stop the run.
  * While waiting for downloads it doesn't count requests that wait for a
    person in DroppedNeedle (approval / review / held), or that haven't
    changed for STUCK_AFTER_MINUTES (default 60, 0 = off). They're named in
    the log so you can deal with them.

Usage:
  python3 dn_request.py songs_plan.json                 preview the next batch
  python3 dn_request.py songs_plan.json --start         send one batch, then stop
  python3 dn_request.py songs_plan.json --start --loop  keep going until done
  python3 dn_request.py songs_plan.json --status        counts and lists, no login
  python3 dn_request.py songs_plan.json --resolve-pending

With --loop: send a batch, wait until DroppedNeedle's active requests are at
or below ACTIVE_LIMIT (0 = all finished), wait the cooldown, then send the
next batch. Batch size, active limit and cooldown come from the settings
(settings.ini or environment variables) and can be overridden on the
command line.
"""

import argparse
import getpass
import hashlib
import json
import os
import shutil
import sys
import threading
import time
import urllib.error
import urllib.request
import uuid
from datetime import datetime, timezone
from pathlib import Path

import dn_config

try:
    import fcntl
except ImportError:  # Windows: no file locking; don't run two copies at once.
    fcntl = None

HERE = Path(__file__).resolve().parent
POLL_SECONDS = 30
STATUS_EVERY_SECONDS = 300
MAX_POLL_FAILURES = 10
MAX_REJECTIONS_IN_A_ROW = 3


class Stopped(Exception):
    """Raised when the user presses Stop (web page) during a wait."""


def now():
    return datetime.now(timezone.utc).isoformat()


def clock():
    return datetime.now().strftime("%H:%M:%S")


def console(text):
    print(clock(), text, flush=True)


# ---------------------------------------------------------------- HTTP

def api(base, method, path, payload=None, token=None, timeout=30):
    headers = {"Accept": "application/json"}
    body = None
    if payload is not None:
        body = json.dumps(payload).encode()
        headers["Content-Type"] = "application/json"
    elif method == "POST":
        body = b""
    if token:
        headers["Authorization"] = "Bearer " + token
    request = urllib.request.Request(base + path, data=body, headers=headers, method=method)
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            raw, code = response.read(), response.status
    except urllib.error.HTTPError as error:
        raw, code = error.read(), error.code
    except (TimeoutError, urllib.error.URLError, ConnectionError, OSError):
        return None, {}
    try:
        data = json.loads(raw) if raw else {}
    except (ValueError, UnicodeDecodeError):
        data = {}
    return code, data


# DroppedNeedle has two APIs: v1 (DroppedNeedle 2.x) and v3 (DroppedNeedle 3).
# Same ideas, different addresses. The Session picks one when it logs in.
PATHS = {
    "v1": {
        "login": "/api/v1/auth/login",
        "count": "/api/v1/requests/active/count",
        "active": "/api/v1/requests/active",
        "history": "/api/v1/requests/history",
        "library": "/api/v1/library/tracks",
    },
    "v3": {
        "login": "/api/v3/auth/login",
        "count": "/api/v3/requests/active/count",
        "active": "/api/v3/requests/active",
        "history": "/api/v3/requests/history",
        "library": "/api/v3/library/tracks",
        "held": "/api/v3/held",
    },
}
API_CHOICES = ("auto", "v1", "v3")


def detect_api(base):
    """Return "v3" or "v1".

    A v3 server answers its v3 count address with JSON: a v3 error ({"error": ...})
    when not logged in, or {"count": ...}. A v1 server answers 404, or its web
    page (not JSON) from a catch-all route, so a bare 200 isn't enough.
    """
    code, data = api(base, "GET", PATHS["v3"]["count"])
    if code is None:
        raise RuntimeError("Cannot reach DroppedNeedle at " + base + " (check the address setting)")
    if not isinstance(data, dict):
        return "v1"
    if code in (401, 403) and isinstance(data.get("error"), dict):
        return "v3"
    if code == 200 and isinstance(data.get("count"), int):
        return "v3"
    return "v1"


def error_text(response):
    """The server's error message, in either API's format."""
    if not isinstance(response, dict):
        return None
    error = response.get("error")
    if isinstance(error, dict):
        return error.get("message") or error.get("code")
    return response.get("detail") or error or response.get("message")


class Session:
    """Holds the login. Logs in again once if the server answers 401.

    The password stays in memory only, so a long --loop run can log in again
    when its token expires. It is never written to disk or to the log.
    """

    def __init__(self, base, username, password, say=console, api_version="auto"):
        self.base = base
        self._username = username
        self._password = password
        self.say = say
        self.token = None
        if api_version not in API_CHOICES:
            raise ValueError("DN_API must be one of: " + ", ".join(API_CHOICES))
        self.api = detect_api(base) if api_version == "auto" else api_version
        self.login()

    def path(self, name):
        return PATHS[self.api].get(name)

    def login(self):
        body = {"username": self._username, "password": self._password}
        if self.api == "v3":
            body["transport"] = "bearer"  # v3 gives a token only in bearer mode
        code, auth = api(self.base, "POST", self.path("login"), body)
        if code is None:
            raise RuntimeError("Cannot reach DroppedNeedle at " + self.base + " (check the address setting)")
        if code != 200 or not isinstance(auth, dict) or not auth.get("token"):
            raise RuntimeError("Login failed (HTTP " + str(code) + "). Check the username and password.")
        self.token = auth["token"]

    def request_track(self, action, timeout):
        """Ask DroppedNeedle for one recording. Returns (http_code, response)."""
        mbid, payload = action["recording_mbid"], action["payload"]
        if self.api == "v3":
            body = {
                "recording_mbid": mbid,
                "artist_name": payload["artist_name"],
                "track_title": payload["track_title"],
                "album_title": payload["album_title"],
                "release_mbid": payload["release_id"],
                "release_group_mbid": payload["release_group_mbid"],
                "duration_seconds": payload["duration_seconds"],
            }
            return self.call("POST", "/api/v3/requests/tracks", payload=body, timeout=timeout)
        return self.call("POST", "/api/v1/tracks/" + mbid + "/request", payload=payload, timeout=timeout)

    def call(self, method, path, payload=None, timeout=30):
        code, data = api(self.base, method, path, payload, self.token, timeout)
        if code == 401:
            # 401 means the server did not act on the request, so retrying
            # after a fresh login cannot queue anything twice.
            self.say("Login expired; logging in again.")
            self.login()
            code, data = api(self.base, method, path, payload, self.token, timeout)
        return code, data

    def get(self, path):
        code, data = self.call("GET", path)
        if code != 200 or not isinstance(data, dict):
            raise RuntimeError("DroppedNeedle check failed at " + path + " (HTTP " + str(code) + ")")
        return data


def active_count(session):
    return session.get(session.path("count")).get("count")


MINUTE = 60  # seconds; the tests shorten it
HELD_WORDS = ("approval", "review", "held")


class ActiveWatch:
    """Counts DroppedNeedle's active requests, leaving out ones that wait for a person.

    A request is left out when its status mentions approval, review or held
    (it waits for someone to decide), or when nothing about it has
    changed for stuck_after minutes (0 = never). Such a request would
    otherwise keep the next batch waiting forever. Kept for the whole run,
    so a stuck request is noticed once, not again before every batch.
    """

    def __init__(self, stuck_after_minutes, say):
        self.stuck_after = stuck_after_minutes
        self.say = say
        self.seen = {}        # mbid -> (fingerprint, time it last changed)
        self.reported = {}    # mbid -> reason already logged

    @staticmethod
    def _held(session):
        """Recording IDs of downloads held for a decision (v3 only)."""
        if not session.path("held"):
            return set()
        code, data = session.call("GET", session.path("held"))
        entries = data.get("entries") if isinstance(data, dict) else None
        if code != 200 or not isinstance(entries, list):
            return set()
        return {str(e.get("recording_mbid")) for e in entries
                if isinstance(e, dict) and e.get("state") == "held" and e.get("recording_mbid")}

    @staticmethod
    def _describe(item):
        name = (item.get("artist_name") or "?") + " — " + (item.get("track_title") or item.get("album_title") or "?")
        status = item.get("status") or item.get("download_state") or "?"
        return name + " (status " + str(status) + ")"

    def count(self, session):
        """Active requests that are really moving. Falls back to the plain count."""
        code, data = session.call("GET", session.path("active"))
        items = data.get("items") if isinstance(data, dict) else None
        if code != 200 or not isinstance(items, list):
            return active_count(session)
        held = self._held(session) if items else set()
        now = time.monotonic()
        moving, current = 0, set()
        for item in items:
            if not isinstance(item, dict):
                moving += 1
                continue
            mbid = str(item.get("musicbrainz_id") or id(item))
            current.add(mbid)
            fields = " ".join(str(item.get(k) or "") for k in (
                "status", "download_status", "download_state", "waiting_reason", "task_state")).lower()
            fingerprint = json.dumps([item.get(k) for k in (
                "status", "download_status", "download_state", "progress", "size_remaining",
                "status_messages", "error_message")], sort_keys=True, default=str)
            previous = self.seen.get(mbid)
            if previous is None or previous[0] != fingerprint:
                self.seen[mbid] = (fingerprint, now)
                if mbid in self.reported:
                    self.say("Moving again, waiting for it: " + self._describe(item))
                    self.reported.pop(mbid)
            reason = None
            if mbid in held:
                reason = "its download is held for your decision in DroppedNeedle"
            elif any(word in fields for word in HELD_WORDS):
                reason = "waits for a decision in DroppedNeedle"
            elif self.stuck_after and now - self.seen[mbid][1] >= self.stuck_after * MINUTE:
                reason = "no change for " + str(self.stuck_after) + " min"
            if reason is None:
                moving += 1
            elif self.reported.get(mbid) != reason:
                self.reported[mbid] = reason
                self.say("NOT WAITING for " + self._describe(item) + ": " + reason
                         + ". Check it in DroppedNeedle; sending carries on.")
        for mbid in list(self.seen):
            if mbid not in current:
                self.seen.pop(mbid)
                self.reported.pop(mbid, None)
        return moving


def server_history(session):
    by_mbid = {}
    for page in range(1, 1001):
        data = session.get(session.path("history") + "?page=" + str(page) + "&page_size=100")
        items = data.get("items")
        total_pages = data.get("total_pages")
        if not isinstance(items, list) or type(total_pages) is not int:
            raise RuntimeError("Unexpected request-history format from DroppedNeedle")
        for item in items:
            if isinstance(item, dict) and item.get("musicbrainz_id"):
                by_mbid[item["musicbrainz_id"]] = item
        if page >= total_pages:
            break
    else:
        raise RuntimeError("Request history is longer than 1000 pages")
    return by_mbid


def pause(stop, seconds):
    if seconds > 0 and stop.wait(seconds):
        raise Stopped()


def wait_for_room(session, limit, reason, max_wait_minutes, stop, say, watch=None):
    """Wait until DroppedNeedle's active request count is at or below limit.

    With a watch (ActiveWatch), requests that wait for a person or have stopped
    moving are not counted.
    """
    started = time.monotonic()
    last_status = None
    failures = 0
    while True:
        try:
            count = watch.count(session) if watch else active_count(session)
            failures = 0
        except RuntimeError as error:
            failures += 1
            if failures >= MAX_POLL_FAILURES:
                raise RuntimeError(
                    "Active-request check failed " + str(failures) + " times in a row: " + str(error)
                )
            count = None
        if isinstance(count, int) and count <= limit:
            return
        waited = time.monotonic() - started
        if waited > max_wait_minutes * MINUTE:
            raise RuntimeError(
                "Active requests did not drop to " + str(limit) + " within " + str(max_wait_minutes)
                + " minutes (count=" + str(count) + "). Check DroppedNeedle, then start again."
            )
        if last_status is None or time.monotonic() - last_status >= STATUS_EVERY_SECONDS:
            say("Waiting " + reason + ": active requests = "
                + ("unknown (check failed)" if count is None else str(count))
                + " (need " + str(limit) + " or fewer) | waited " + str(int(waited // MINUTE)) + " min")
            last_status = time.monotonic()
        pause(stop, POLL_SECONDS)


# ---------------------------------------------------------------- plan and state

class Files:
    def __init__(self, plan_path):
        base = str(Path(plan_path).with_suffix(""))
        self.state = Path(base + "_state.json")
        self.log = Path(base + "_log.jsonl")
        self.lock = Path(base + ".lock")
        self.backups = Path(base + "_backups")


def file_hash(path):
    digest = hashlib.sha256()
    with Path(path).open("rb") as source:
        for block in iter(lambda: source.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def validate_plan(plan):
    actions = plan.get("actions") if isinstance(plan, dict) else None
    if not isinstance(actions, list) or not actions:
        raise RuntimeError("The plan has no actions")
    seen = set()
    for action in actions:
        if action.get("action") != "request_track":
            raise RuntimeError("Unsupported action in plan: " + str(action.get("action")))
        mbid = str(uuid.UUID(action["recording_mbid"]))
        if mbid in seen:
            raise RuntimeError("The same recording appears twice in the plan: " + mbid)
        seen.add(mbid)
        payload = action.get("payload")
        if not isinstance(payload, dict):
            raise RuntimeError("Missing payload for " + mbid)
        for key in ("artist_name", "track_title", "album_title"):
            if not isinstance(payload.get(key), str) or not payload[key].strip():
                raise RuntimeError("Invalid " + key + " for " + mbid)
        for key in ("release_id", "release_group_mbid"):
            uuid.UUID(payload[key])
        if type(payload.get("duration_seconds")) is not int or payload["duration_seconds"] <= 0:
            raise RuntimeError("Invalid duration for " + mbid)
    return actions


def load_state(files, plan_hash):
    if not files.state.exists():
        return {
            "plan_sha256": plan_hash,
            "created_utc": now(),
            "completed": {},
            "pending": {},
            "skipped": {},
            "rejected": {},
        }
    state = json.loads(files.state.read_text(encoding="utf-8"))
    if state.get("plan_sha256") != plan_hash:
        raise RuntimeError(
            "The plan file changed after this plan was started (" + files.state.name
            + " belongs to the old version). Make a new plan with a new name instead of editing this one."
        )
    for key in ("completed", "pending", "skipped", "rejected"):
        state.setdefault(key, {})
        if not isinstance(state[key], dict):
            raise RuntimeError("Unexpected format in " + files.state.name)
    return state


def save_state(files, state):
    temporary = files.state.with_name(files.state.name + ".tmp")
    with temporary.open("w", encoding="utf-8") as output:
        json.dump(state, output, ensure_ascii=False, indent=2)
        output.write("\n")
        output.flush()
        os.fsync(output.fileno())
    os.chmod(temporary, 0o600)
    os.replace(temporary, files.state)


def append_log(files, row):
    with files.log.open("a", encoding="utf-8") as output:
        output.write(json.dumps(row, ensure_ascii=False) + "\n")
        output.flush()
        os.fsync(output.fileno())
    os.chmod(files.log, 0o600)


def backup(files, run_id):
    files.backups.mkdir(parents=True, mode=0o700, exist_ok=True)
    folder = files.backups / run_id
    number = 2
    while folder.exists():  # two runs started within the same second
        folder = files.backups / (run_id + "-" + str(number))
        number += 1
    folder.mkdir(mode=0o700)
    for path in (files.state, files.log):
        if path.exists():
            shutil.copy2(path, folder / path.name)


def remaining_actions(actions, state):
    done = set(state["completed"]) | set(state["skipped"]) | set(state["rejected"])
    return [a for a in actions if a["recording_mbid"] not in done]


def describe(action):
    return action["payload"]["artist_name"] + " — " + action["payload"]["track_title"]


class Plan:
    """A plan file plus its state, log and lock files."""

    def __init__(self, plan_path):
        self.path = Path(plan_path).resolve()
        if not self.path.is_file():
            raise RuntimeError("Plan not found: " + str(plan_path))
        self.files = Files(self.path)
        self.actions = validate_plan(json.loads(self.path.read_text(encoding="utf-8")))
        self.state = load_state(self.files, file_hash(self.path))

    def remaining(self):
        return remaining_actions(self.actions, self.state)

    def summary(self):
        state = self.state
        remaining = self.remaining()
        lists = {}
        detail_field = {"pending": "started_utc", "rejected": "reason", "skipped": "server_status"}
        for key, field in detail_field.items():
            lists[key] = [
                {"mbid": mbid, "artist": entry.get("artist", "?"), "title": entry.get("title", "?"),
                 "detail": str(entry.get(field) or "")}
                for mbid, entry in state[key].items()
            ]
        return {
            "total": len(self.actions),
            "completed": len(state["completed"]),
            "skipped": len(state["skipped"]),
            "in_library": sum(1 for e in state["skipped"].values() if e.get("server_status") == IN_LIBRARY),
            "rejected": len(state["rejected"]),
            "pending": len(state["pending"]),
            "to_send": len(remaining) - len(state["pending"]),
            "next": [describe(a) for a in remaining[:10]],
            "lists": lists,
        }


class PlanLock:
    def __init__(self, files):
        self.files = files
        self.handle = None

    def __enter__(self):
        self.handle = self.files.lock.open("a")
        if fcntl is not None:
            try:
                fcntl.flock(self.handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                self.handle.close()
                raise RuntimeError("Another copy is already sending this plan.")
        return self

    def __exit__(self, *exc):
        self.handle.close()


# ---------------------------------------------------------------- actions

def resolve_pending(plan, session, say=console):
    files, state = plan.files, plan.state
    if not state["pending"]:
        say("Nothing is pending.")
        return
    history = server_history(session)
    for mbid, entry in list(state["pending"].items()):
        current = history.get(mbid)
        if current is not None:
            state["skipped"][mbid] = {
                "artist": entry.get("artist"),
                "title": entry.get("title"),
                "server_status": current.get("status"),
                "note": "was pending; found in server history",
                "resolved_utc": now(),
            }
            outcome = "found on the server (status " + str(current.get("status")) + "); marked as skipped"
        else:
            outcome = "not on the server; it will be sent again in the next batch"
        state["pending"].pop(mbid)
        save_state(files, state)
        append_log(files, {"event": "pending_resolved", "recording_mbid": mbid,
                           "outcome": outcome, "timestamp": now()})
        say(entry.get("artist", "?") + " — " + entry.get("title", "?") + ": " + outcome)


IN_LIBRARY = "in library"


def run_batch(plan, batch, session, settings, run_id, rejections, stop, say, library=None):
    """Check and send one batch. Returns (exit_code, accepted_count)."""
    files, state = plan.files, plan.state
    history = server_history(session)
    to_send = []
    for action in batch:
        mbid = action["recording_mbid"]
        current = history.get(mbid)
        owned = None
        if current is None and library is not None:
            owned = library.check(action["payload"]["artist_name"], action["payload"]["track_title"], mbid)
            if owned and owned[0] != "owned":
                owned = None  # near matches were sorted out at match time
        if current is None and owned is None:
            to_send.append(action)
            continue
        entry = {
            "artist": action["payload"]["artist_name"],
            "title": action["payload"]["track_title"],
            "server_status": current.get("status") if current is not None else IN_LIBRARY,
            "skipped_utc": now(),
            "run_id": run_id,
        }
        if owned:
            entry["note"] = owned[1]
        state["skipped"][mbid] = entry
        save_state(files, state)
        append_log(files, {"event": "action_skipped", "recording_mbid": mbid, **entry})
        if owned:
            say("SKIP (already in your library: " + owned[1] + "): " + describe(action))
        else:
            say("SKIP (already on the server, status " + str(entry["server_status"]) + "): " + describe(action))

    accepted_count = 0
    for number, action in enumerate(to_send, 1):
        if stop.is_set():
            raise Stopped()
        mbid = action["recording_mbid"]
        pending = {
            "artist": action["payload"]["artist_name"],
            "title": action["payload"]["track_title"],
            "started_utc": now(),
            "run_id": run_id,
        }
        state["pending"][mbid] = pending
        save_state(files, state)
        append_log(files, {"event": "action_started", "recording_mbid": mbid, **pending})
        say("SEND " + str(number) + "/" + str(len(to_send)) + ": " + describe(action))

        code, response = session.request_track(action, settings["request_timeout"])
        result = {
            "event": "action_result",
            "recording_mbid": mbid,
            "http_status": code,
            "response_status": response.get("status") if isinstance(response, dict) else None,
            "task_id": response.get("task_id") if isinstance(response, dict) else None,
            "timestamp": now(),
            "run_id": run_id,
        }
        detail = error_text(response)
        if detail is not None and code not in (200, 202):
            result["error_detail"] = str(detail)[:500]

        if code in (200, 202) and isinstance(response, dict):  # v1 answers 200, v3 202
            result["outcome"] = "accepted"
            append_log(files, result)
            if response.get("status") == "awaiting_approval":
                say("  waits for approval in DroppedNeedle (your account's requests need an admin's OK)")
            state["pending"].pop(mbid)
            state["completed"][mbid] = {**pending, "http_status": code,
                                        "task_id": result["task_id"], "finished_utc": now()}
            save_state(files, state)
            accepted_count += 1
            rejections[0] = 0
        elif code is not None and 400 <= code < 500 and code not in (401, 408, 429):
            # The server answered and said no; nothing was queued.
            result["outcome"] = "rejected"
            append_log(files, result)
            reason = "HTTP " + str(code) + (": " + result["error_detail"] if "error_detail" in result else "")
            state["pending"].pop(mbid)
            state["rejected"][mbid] = {**pending, "http_status": code, "reason": reason,
                                       "finished_utc": now()}
            save_state(files, state)
            say("  REJECTED (" + reason + ")")
            rejections[0] += 1
            if rejections[0] >= MAX_REJECTIONS_IN_A_ROW:
                say("STOP: the server rejected " + str(rejections[0])
                    + " songs in a row. Check the log and DroppedNeedle before starting again.")
                return 2, accepted_count
        else:
            result["outcome"] = "unknown"
            append_log(files, result)
            say("STOP: no clear answer from the server (HTTP " + str(code) + ") for "
                + describe(action) + ". It stays pending; check pending songs before the next start.")
            return 2, accepted_count
        if number < len(to_send):
            pause(stop, settings["pause_between_songs"])
    return 0, accepted_count


def send_plan(plan_path, settings, password, loop=False, batch_size=None, cooldown=None,
              active_limit=None, resolve_first=False, say=console, stop=None, library_loader=None):
    """Send a plan. Returns 0 when finished/stopped cleanly, 2 on a STOP condition.

    library_loader (optional): a function (session, say) -> library.Library. The
    library list is read once per run and checked before each batch.
    Raises RuntimeError / ValueError for setup problems.
    """
    stop = stop or threading.Event()
    settings.require_droppedneedle()
    batch_size = batch_size if batch_size is not None else settings["batch_size"]
    cooldown = cooldown if cooldown is not None else settings["cooldown"]
    active_limit = active_limit if active_limit is not None else settings["active_limit"]
    if not 1 <= batch_size <= dn_config.MAX_BATCH_SIZE:
        raise ValueError("Batch size must be between 1 and " + str(dn_config.MAX_BATCH_SIZE))
    if cooldown < 0 or active_limit < 0:
        raise ValueError("Cooldown and active limit must be 0 or more")

    plan = Plan(plan_path)
    with PlanLock(plan.files):
        session = Session(settings["dn_url"], settings["dn_username"], password, say, settings["dn_api"])
        if plan.state["pending"]:
            if not resolve_first:
                raise RuntimeError(
                    str(len(plan.state["pending"])) + " song(s) are pending from an earlier run. "
                    "Run with --resolve-pending first (or --status to see them)."
                )
            say("Checking " + str(len(plan.state["pending"])) + " pending song(s) against the server first.")
            resolve_pending(plan, session, say)

        if not plan.remaining():
            say("Nothing left to send. The plan is finished.")
            return 0
        library = library_loader(session, say) if library_loader else None
        watch = ActiveWatch(settings["stuck_after_minutes"], say)
        say("Batches of " + str(batch_size) + " | next batch when active requests <= "
            + str(active_limit) + " | cooldown " + str(cooldown) + " s" + (" | loop" if loop else ""))

        try:
            if loop:
                wait_for_room(session, active_limit, "before the first batch",
                              settings["max_wait_minutes"], stop, say, watch)
            else:
                count = watch.count(session)
                if not isinstance(count, int) or count > active_limit:
                    raise RuntimeError(
                        "DroppedNeedle has " + str(count) + " active request(s) (limit "
                        + str(active_limit) + "). Wait for them to finish, or use --loop to wait automatically."
                    )

            run_base = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
            backup(plan.files, run_base)
            if not plan.files.state.exists():
                save_state(plan.files, plan.state)

            rejections = [0]
            batch_number = 0
            while True:
                remaining = plan.remaining()
                batch = remaining[:batch_size]
                if not batch:
                    say("Nothing left to send. The plan is finished.")
                    return 0
                batch_number += 1
                run_id = run_base + "-b" + str(batch_number)
                say("BATCH " + str(batch_number) + " | still to send: " + str(len(remaining)))
                code, accepted = run_batch(plan, batch, session, settings, run_id, rejections, stop, say, library)
                if code:
                    return code
                if not loop:
                    say("Batch done: " + str(accepted) + " accepted. Start again when the downloads have finished.")
                    return 0
                if accepted == 0:
                    continue
                say("Batch sent (" + str(accepted) + " accepted). Waiting for downloads.")
                wait_for_room(session, active_limit, "for downloads", settings["max_wait_minutes"], stop, say, watch)
                if not plan.remaining():
                    say("Nothing left to send. The plan is finished.")
                    return 0
                if cooldown:
                    say("Waiting " + str(cooldown) + " s before the next batch.")
                    pause(stop, cooldown)
        except Stopped:
            say("Stopped. Start again any time; it carries on where it stopped.")
            return 0


def resolve(plan_path, settings, password, say=console):
    settings.require_droppedneedle()
    plan = Plan(plan_path)
    with PlanLock(plan.files):
        session = Session(settings["dn_url"], settings["dn_username"], password, say, settings["dn_api"])
        resolve_pending(plan, session, say)


def print_status(plan):
    summary = plan.summary()
    print("Songs in plan:", summary["total"])
    print("Sent and accepted:", summary["completed"])
    print("Skipped (already on the server or in your library):", summary["skipped"],
          "(" + str(summary["in_library"]) + " in your library)")
    print("Rejected by the server:", summary["rejected"])
    print("Pending (answer not confirmed):", summary["pending"])
    print("Still to send:", summary["to_send"])
    for title, key in (("Pending", "pending"), ("Rejected", "rejected"), ("Skipped", "skipped")):
        if summary["lists"][key]:
            print("\n" + title + ":")
            for entry in summary["lists"][key]:
                print("  " + entry["artist"] + " — " + entry["title"] + " | " + entry["detail"]
                      + " | " + entry["mbid"])
    if summary["pending"]:
        print("\nRun with --resolve-pending to check pending songs against the server.")


def ask_password(settings):
    return settings.password_from_env or getpass.getpass(
        "DroppedNeedle password for " + settings["dn_username"] + ": "
    )


# ---------------------------------------------------------------- command line

def main():
    parser = argparse.ArgumentParser(
        description="Send a DroppedNeedle request plan in small batches.",
        epilog="See README.md for the full workflow.",
    )
    parser.add_argument("plan", type=Path, help="the plan from csv_to_plan.py")
    parser.add_argument("--start", action="store_true", help="log in and send (without it: preview only)")
    parser.add_argument("--loop", action="store_true", help="keep sending batches until the plan is done")
    parser.add_argument("--status", action="store_true", help="show counts and lists; no login")
    parser.add_argument("--resolve-pending", action="store_true",
                        help="check pending songs against the server history and clear them")
    parser.add_argument("--batch-size", type=int, help="songs per batch (default from settings)")
    parser.add_argument("--cooldown", type=int, help="seconds to wait between batches (default from settings)")
    parser.add_argument("--active-limit", type=int,
                        help="start the next batch when active requests are at or below this (default from settings)")
    parser.add_argument("--settings", type=Path, default=HERE / "settings.ini")
    args = parser.parse_args()

    settings = dn_config.load(args.settings)
    plan = Plan(args.plan)

    if args.status:
        print_status(plan)
        return 0
    if args.resolve_pending:
        settings.require_droppedneedle()
        resolve(args.plan, settings, ask_password(settings))
        return 0

    summary = plan.summary()
    batch_size = args.batch_size if args.batch_size is not None else settings["batch_size"]
    print("Songs in plan:", summary["total"], "| sent:", summary["completed"],
          "| skipped:", summary["skipped"], "| rejected:", summary["rejected"],
          "| pending:", summary["pending"], "| still to send:", summary["to_send"])
    for line in summary["next"][:batch_size]:
        print("NEXT:", line)
    if summary["pending"]:
        print("Pending songs from an earlier run: run --resolve-pending first.")
    if not args.start:
        print("Preview only: nothing was sent. Add --start to send.")
        return 0
    settings.require_droppedneedle()
    import library
    return send_plan(
        args.plan, settings, ask_password(settings), loop=args.loop,
        batch_size=args.batch_size, cooldown=args.cooldown, active_limit=args.active_limit,
        library_loader=library.loader(settings),
    )


if __name__ == "__main__":
    try:
        sys.exit(main() or 0)
    except KeyboardInterrupt:
        print("\nSTOP: stopped with Ctrl+C. Run --status to check for pending songs.", file=sys.stderr)
        sys.exit(130)
    except Exception as error:
        print("STOP:", str(error), file=sys.stderr)
        sys.exit(2)
