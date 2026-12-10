#!/usr/bin/env python3
"""Unofficial DroppedNeedle Requester: web page.

Runs a small web server (Python standard library only) with pages to:
  1. add songs (upload a Spotify export, an Exportify CSV or your own CSV);
  2. match them in MusicBrainz and fix the unsure ones;
  3. send them to DroppedNeedle in batches, with Start / Stop and live progress;
  4. change settings and test the connections.

Run it directly:
  python3 app.py                      then open http://127.0.0.1:8690
  python3 app.py --host 0.0.0.0       reachable from other devices on your network
or as a container (see docker-compose.yml).

Environment variables (all optional):
  APP_HOST, APP_PORT        where the page listens (default 127.0.0.1, 8690)
  DATA_DIR                  where lists, plans, logs and settings are kept (default ./data)
  SETTINGS_FILE             settings file (default DATA_DIR/settings.ini)
  APP_PASSWORD              if set, the page asks for this password (any username)
  AUTO_RESUME               "true" (default): if the app was stopped while sending, carry on
                            after a restart. Needs DN_PASSWORD.
  DN_PASSWORD               DroppedNeedle password, so sending can start without typing it
  plus every setting in dn_config.py (DN_URL, BATCH_SIZE, COOLDOWN_SECONDS, ...)
"""

import argparse
import base64
import collections
import csv
import hmac
import json
import os
import re
import shutil
import signal
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

import csv_to_plan
import dn_config
import dn_request
import library
import playlist_to_csv

HERE = Path(__file__).resolve().parent
VERSION = "1.4.0"
MAX_UPLOAD_BYTES = 100 * 1024 * 1024
MAX_JSON_BYTES = 10 * 1024 * 1024
PREVIEW_ROWS = 1000


def env_flag(name, default):
    value = os.environ.get(name)
    if value is None or value.strip() == "":
        return default
    return value.strip().lower() in ("1", "true", "yes", "on")


def safe_stem(text):
    name = re.sub(r"[^A-Za-z0-9 ._()-]+", "_", text or "").strip(" ._")[:80]
    if not name:
        raise ValueError("Please use a name with letters or numbers.")
    return name


def inside(directory, filename):
    path = (directory / filename).resolve()
    if path.parent != directory.resolve():
        raise ValueError("Invalid file name.")
    return path


def unique_path(directory, stem, suffix):
    path = directory / (stem + suffix)
    number = 2
    while path.exists():
        path = directory / (stem + "_" + str(number) + suffix)
        number += 1
    return path


def count_csv_rows(path):
    try:
        with path.open(newline="", encoding="utf-8-sig") as handle:
            return max(0, sum(1 for _ in csv.reader(handle)) - 1)
    except (OSError, csv.Error, UnicodeDecodeError):
        return None


def csv_header(path):
    try:
        with path.open(newline="", encoding="utf-8-sig") as handle:
            return next(csv.reader(handle), [])
    except (OSError, csv.Error, UnicodeDecodeError):
        return []


# ---------------------------------------------------------------- jobs

class Job:
    def __init__(self, kind, target, description):
        self.kind = kind
        self.target = target
        self.description = description
        self.lines = collections.deque(maxlen=400)
        self.stop = threading.Event()
        self.status = "running"
        self.progress = None
        self.started = time.time()
        self.finished = None
        self.thread = None

    def say(self, text):
        line = time.strftime("%H:%M:%S") + "  " + str(text)
        self.lines.append(line)
        print("[" + self.kind + "] " + line, flush=True)

    def to_dict(self):
        return {
            "kind": self.kind, "target": self.target, "description": self.description,
            "status": self.status, "progress": self.progress,
            "started": self.started, "finished": self.finished,
            "lines": list(self.lines)[-200:],
        }


class App:
    def __init__(self, data_dir, settings_path):
        self.data = Path(data_dir).resolve()
        self.uploads = self.data / "uploads"
        self.lists = self.data / "lists"
        self.plans = self.data / "plans"
        for folder in (self.data, self.uploads, self.lists, self.plans):
            folder.mkdir(parents=True, exist_ok=True)
        self.settings_path = Path(settings_path)
        self.resume_path = self.data / "app_state.json"
        self.lock = threading.Lock()
        self.jobs = {"match": None, "send": None}
        self.shutting_down = False
        self.resume_note = None

    # ------------------------------------------------ settings

    def settings(self):
        return dn_config.load(self.settings_path)

    def settings_info(self):
        try:
            settings = self.settings()
            return {
                "fields": settings.describe(),
                "password_from_env": bool(settings.password_from_env),
                "settings_file": str(self.settings_path),
                "error": None,
            }
        except ValueError as error:
            return {"fields": [], "password_from_env": False,
                    "settings_file": str(self.settings_path), "error": str(error)}

    # ------------------------------------------------ jobs

    def start_job(self, kind, target, description, work):
        with self.lock:
            current = self.jobs.get(kind)
            if current is not None and current.status == "running":
                raise ValueError("Already running: " + current.description + ". Stop it first.")
            job = Job(kind, target, description)
            self.jobs[kind] = job
        job.thread = threading.Thread(target=self._run, args=(job, work), daemon=True)
        job.thread.start()
        return job

    def _run(self, job, work):
        job.say(job.description)
        try:
            code = work(job)
            if job.stop.is_set():
                job.status = "stopped"
            elif code:
                job.status = "stopped on a problem"
            else:
                job.status = "finished"
        except (ValueError, RuntimeError, OSError) as error:
            job.say("STOP: " + str(error))
            job.status = "failed"
        except Exception as error:  # keep the server alive whatever happens
            job.say("STOP (unexpected error): " + repr(error))
            job.status = "failed"
        finally:
            job.finished = time.time()
            if job.kind == "send" and not self.shutting_down:
                self.clear_resume()

    def stop_job(self, kind):
        job = self.jobs.get(kind)
        if job is None or job.status != "running":
            raise ValueError("Nothing is running.")
        job.stop.set()
        job.say("Stop requested. It stops at the next safe point (after the song being sent).")

    def write_resume(self, plan_file, loop):
        self.resume_path.write_text(json.dumps({"plan": plan_file, "loop": loop}), encoding="utf-8")

    def clear_resume(self):
        try:
            self.resume_path.unlink()
        except FileNotFoundError:
            pass

    def auto_resume(self):
        if not self.resume_path.is_file():
            return
        try:
            info = json.loads(self.resume_path.read_text(encoding="utf-8"))
            plan_file = info["plan"]
        except (ValueError, KeyError, OSError):
            self.clear_resume()
            return
        settings = self.settings()
        if env_flag("AUTO_RESUME", True) and settings.password_from_env:
            print("Resuming sending of " + plan_file + " (the app was stopped while sending).", flush=True)
            self.start_send(plan_file, None, bool(info.get("loop", True)))
        else:
            self.resume_note = (
                "The app was stopped while sending " + plan_file
                + ". Press Start on the Send page to carry on."
            )

    # ------------------------------------------------ lists and plans

    @staticmethod
    def newest_first(paths):
        """(path, mtime) pairs, newest first, skipping files deleted meanwhile."""
        found = []
        for path in paths:
            try:
                found.append((path, path.stat().st_mtime))
            except FileNotFoundError:
                continue
        return sorted(found, key=lambda pair: pair[1], reverse=True)

    def list_entries(self):
        entries = []
        for path, modified in self.newest_first(self.lists.glob("*.csv")):
            stem = path.stem
            plan = self.plans / (stem + "_plan.json")
            review = self.lists / (stem + "_review.csv")
            songs = count_csv_rows(path)
            if songs is None and not path.exists():
                continue
            entries.append({
                "name": stem,
                "songs": songs,
                "is_review": "guess_mbid" in csv_header(path),
                "plan": plan.name if plan.exists() else None,
                "review": review.stem if review.exists() else None,
                "modified": modified,
            })
        return entries

    def plan_entries(self):
        entries = []
        for path, modified in self.newest_first(self.plans.glob("*_plan.json")):
            entry = {"name": path.name, "modified": modified}
            try:
                summary = dn_request.Plan(path).summary()
                summary.pop("lists", None)
                entry.update(summary)
            except (ValueError, RuntimeError, OSError, KeyError) as error:
                entry["error"] = str(error)
            entries.append(entry)
        return entries

    def library_info(self):
        try:
            settings = self.settings()
        except ValueError:
            return {"mode": "off", "exists": False}
        path = settings.library_csv_path
        info = {"mode": settings["library_check"], "file": path.name, "exists": path.is_file()}
        if info["exists"]:
            info["tracks"] = count_csv_rows(path)
            try:
                info["modified"] = path.stat().st_mtime
            except OSError:
                info["exists"] = False
        return info

    def overview(self):
        return {
            "version": VERSION,
            "library": self.library_info(),
            "settings": self.settings_info(),
            "lists": self.list_entries(),
            "plans": self.plan_entries(),
            "jobs": {kind: (job.to_dict() if job else None) for kind, job in self.jobs.items()},
            "resume_note": self.resume_note,
        }

    # ------------------------------------------------ add songs

    def upload(self, filename, body):
        original = Path(filename or "upload").name
        suffix = Path(original).suffix.lower()
        if suffix not in (".json", ".csv", ".tsv", ".txt"):
            raise ValueError("Please upload a .json (Spotify data export) or .csv file.")
        stem = safe_stem(Path(original).stem)
        path = unique_path(self.uploads, stem, suffix)
        path.write_bytes(body)

        if suffix == ".json":
            playlists = playlist_to_csv.read_spotify_json(path)
            return {
                "kind": "spotify", "upload": path.name,
                "playlists": [{"name": n, "songs": len(s), "left_out": k} for n, s, k in playlists],
            }
        # Our own CSV format (artist + title columns) is used as it is.
        try:
            songs = csv_to_plan.read_rows(path)
            target = unique_path(self.lists, stem, ".csv")
            target.write_bytes(body)
            return {"kind": "list", "list": target.stem, "songs": len(songs),
                    "message": "Song list added: " + str(len(songs)) + " songs."}
        except ValueError:
            pass
        # Otherwise try Exportify.
        playlists = playlist_to_csv.read_exportify_csv(path, name=stem)
        rows, stats = playlist_to_csv.combine(playlists)
        if not rows:
            raise ValueError("No songs found in " + original + ".")
        target = unique_path(self.lists, stem, ".csv")
        playlist_to_csv.write_rows(target, rows)
        return {"kind": "list", "list": target.stem, "songs": len(rows),
                "message": "Converted from Exportify: " + str(len(rows)) + " songs ("
                + str(stats["duplicates"]) + " duplicates and " + str(stats["left_out"])
                + " local files left out)."}

    def convert(self, upload, names, list_name, keep_duplicates):
        path = inside(self.uploads, upload)
        playlists = playlist_to_csv.select(playlist_to_csv.read_any(path), names)
        rows, stats = playlist_to_csv.combine(playlists, keep_duplicates)
        if not rows:
            raise ValueError("No songs in the chosen playlists.")
        target = unique_path(self.lists, safe_stem(list_name), ".csv")
        playlist_to_csv.write_rows(target, rows)
        return {"list": target.stem, "songs": len(rows), "stats": stats}

    def list_preview(self, name):
        path = inside(self.lists, safe_stem(name) + ".csv")
        if not path.is_file():
            raise ValueError("List not found.")
        with path.open(newline="", encoding="utf-8-sig") as handle:
            reader = csv.DictReader(handle)
            rows = []
            total = 0
            for row in reader:
                total += 1
                if len(rows) < PREVIEW_ROWS:
                    rows.append(row)
            return {"name": path.stem, "columns": reader.fieldnames or [], "rows": rows, "total": total}

    def save_review(self, name, edits):
        path = inside(self.lists, safe_stem(name) + ".csv")
        if not path.is_file():
            raise ValueError("List not found.")
        with path.open(newline="", encoding="utf-8-sig") as handle:
            reader = csv.DictReader(handle)
            fields = reader.fieldnames or []
            rows = list(reader)
        if "mbid" not in fields:
            raise ValueError("This list has no mbid column.")
        by_index = {int(e["index"]): e for e in edits if "index" in e}
        kept = []
        for index, row in enumerate(rows):
            edit = by_index.get(index)
            if edit is not None:
                if edit.get("delete"):
                    continue
                mbid = (edit.get("mbid") or "").strip()
                if mbid and not csv_to_plan.clean_mbid(mbid):
                    raise ValueError("Row " + str(index + 1) + ": not a MusicBrainz ID: " + mbid)
                row["mbid"] = csv_to_plan.clean_mbid(mbid) or ""
            kept.append(row)
        csv_to_plan.write_csv(path, fields, kept)
        return {"saved": len(kept), "removed": len(rows) - len(kept)}

    # ------------------------------------------------ match

    # ------------------------------------------------ library

    def export_library(self, password):
        """Read DroppedNeedle's library and save it as the library list CSV."""
        settings = self.settings()
        settings.require_droppedneedle()
        session = dn_request.Session(settings["dn_url"], settings["dn_username"], self.password(password),
                                     api_version=settings["dn_api"])
        tracks = library.fetch_droppedneedle(session)
        library.write_csv(settings.library_csv_path, tracks)
        with_ids = sum(1 for t in tracks if t["mbid"])
        return {"tracks": len(tracks), "message": "Library list saved: " + str(len(tracks))
                + " tracks (" + str(with_ids) + " with a recording ID)."}

    def upload_library(self, body):
        path = self.settings().library_csv_path
        temporary = path.with_name(path.name + ".upload")
        temporary.write_bytes(body)
        try:
            tracks = csv_to_plan.read_rows(temporary)
        except (ValueError, UnicodeDecodeError, csv.Error) as error:
            temporary.unlink()
            raise ValueError("Not a usable library list: " + str(error))
        if not tracks:
            temporary.unlink()
            raise ValueError("The library list has no tracks.")
        os.replace(temporary, path)
        return {"tracks": len(tracks), "message": "Library list saved: " + str(len(tracks)) + " tracks."}

    def load_library_for_match(self, settings, password, say):
        mode = settings["library_check"]
        if mode == "csv":
            return library.Library(library.read_csv(settings.library_csv_path), "your library list")
        session = dn_request.Session(settings["dn_url"], settings["dn_username"], password, say, settings["dn_api"])
        tracks = library.fetch_droppedneedle(session, say)
        library.write_csv(settings.library_csv_path, tracks)  # keep a copy you can download
        return library.Library(tracks, "DroppedNeedle")

    # ------------------------------------------------ match

    def start_match(self, list_name, password=None):
        list_name = safe_stem(list_name)
        source = inside(self.lists, list_name + ".csv")
        if not source.is_file():
            raise ValueError("List not found.")
        plan_path = self.plans / (list_name + "_plan.json")
        if dn_request.Files(plan_path).state.exists():
            raise ValueError(
                "The plan for this list has already started sending, so it can't be replaced. "
                "Upload the list again under a new name to match it again."
            )
        settings = self.settings()
        settings.require_musicbrainz()
        songs = csv_to_plan.read_rows(source)
        if not songs:
            raise ValueError("The list has no songs.")
        mode = settings["library_check"]
        if mode == "droppedneedle":
            settings.require_droppedneedle()
            password = self.password(password)
        elif mode == "csv" and not settings.library_csv_path.is_file():
            raise ValueError("The library check is set to csv, but there is no library list yet. "
                             "Export or upload one first.")

        def work(job):
            review_path = self.lists / (list_name + "_review.csv")
            matches_path = self.plans / (list_name + "_matches.csv")
            owned = None
            if mode != "off":
                owned = self.load_library_for_match(settings, password, job.say)
                job.say("Library check on: " + owned.summary())
            mb = csv_to_plan.MusicBrainz(settings, stop=job.stop)
            job.progress = {"done": 0, "total": len(songs), "in_plan": 0}
            minutes = max(1, round(len(songs) * settings["mb_delay"] * 2 / 60))
            job.say(str(len(songs)) + " songs | MusicBrainz: " + settings["mb_url"]
                    + " | rough time: up to " + str(minutes) + " min")

            def progress(done, total, in_plan):
                job.progress = {"done": done, "total": total, "in_plan": in_plan}

            results, actions, stopped = csv_to_plan.match_songs(
                songs, mb, say=job.say, progress=progress, library=owned)
            counts, review_count = csv_to_plan.write_outputs(
                plan_path, review_path, matches_path, list_name, source.name, results, actions
            )
            if not actions and plan_path.exists():
                plan_path.unlink()
            if review_count == 0 and review_path.exists():
                review_path.unlink()
            job.say("Results: " + ", ".join(k + " " + str(v) for k, v in sorted(counts.items())))
            job.say("Plan: " + (plan_path.name + " (" + str(len(actions)) + " songs)" if actions else "none (no confident matches)"))
            if review_count:
                job.say("To check: " + review_path.stem + " (" + str(review_count) + " songs). Open it with Review.")
            return 1 if stopped else 0

        self.start_job("match", list_name, "Matching " + list_name, work)

    # ------------------------------------------------ send

    def password(self, given):
        password = (given or "").strip() or self.settings().password_from_env
        if not password:
            raise ValueError("Please enter the DroppedNeedle password.")
        return password

    def start_send(self, plan_file, password, loop):
        path = inside(self.plans, plan_file)
        if not path.name.endswith("_plan.json") or not path.is_file():
            raise ValueError("Plan not found.")
        settings = self.settings()
        settings.require_droppedneedle()
        password = self.password(password)

        library_loader = library.loader(settings)
        if settings["library_check"] == "csv" and not settings.library_csv_path.is_file():
            raise ValueError("The library check is set to csv, but there is no library list yet. "
                             "Export or upload one first.")

        def work(job):
            return dn_request.send_plan(
                path, settings, password, loop=loop, resolve_first=True, say=job.say, stop=job.stop,
                library_loader=library_loader,
            )

        current = self.jobs.get("send")
        if current is not None and current.status == "running":
            raise ValueError("Already running: " + current.description + ". Stop it first.")
        self.resume_note = None
        # Written before the job starts, so a job that fails at once can't
        # leave a stale marker behind (the job clears it when it ends).
        if loop:
            self.write_resume(path.name, loop)
        try:
            self.start_job("send", path.name, ("Sending " if loop else "Sending one batch of ") + path.name, work)
        except ValueError:
            if loop:
                self.clear_resume()
            raise

    def start_resolve(self, plan_file, password):
        path = inside(self.plans, plan_file)
        settings = self.settings()
        settings.require_droppedneedle()
        password = self.password(password)

        def work(job):
            dn_request.resolve(path, settings, password, say=job.say)
            return 0

        self.start_job("send", path.name, "Checking pending songs in " + path.name, work)

    # ------------------------------------------------ remove

    def _running(self, kind, target):
        job = self.jobs.get(kind)
        return job is not None and job.status == "running" and job.target == target

    def remove_list(self, name):
        """Delete a song list and its matches file. Its plan stays."""
        name = safe_stem(name)
        path = inside(self.lists, name + ".csv")
        if not path.is_file():
            raise ValueError("List not found.")
        if self._running("match", name):
            raise ValueError("This list is being matched. Stop the match first.")
        path.unlink()
        matches = self.plans / (name + "_matches.csv")
        if matches.is_file():
            matches.unlink()
        plan = self.plans / (name + "_plan.json")
        message = "Removed the list " + name + "."
        if plan.is_file():
            message += " Its plan " + plan.name + " is still on the Send page."
        return {"message": message}

    def remove_plan(self, plan_file):
        """Remove a plan from the page.

        A plan that never sent anything is deleted. A plan that has started
        sending is moved, with its progress and log, to plans/removed/, so the
        record of what was sent is kept.
        """
        path = inside(self.plans, plan_file)
        if not path.name.endswith("_plan.json") or not path.is_file():
            raise ValueError("Plan not found.")
        if self._running("send", path.name):
            raise ValueError("This plan is sending. Stop it first.")
        files = dn_request.Files(path)
        with dn_request.PlanLock(files):  # also refuses while the command line is sending it
            started = files.state.exists() or files.log.exists()
            if started:
                folder = unique_path(self.plans / "removed", path.stem + "-" + time.strftime("%Y%m%d-%H%M%S"), "")
                folder.mkdir(parents=True)
                for item in (path, files.state, files.log, files.backups):
                    if item.exists():
                        shutil.move(str(item), str(folder / item.name))
            else:
                path.unlink()
        try:
            files.lock.unlink()
        except FileNotFoundError:
            pass
        try:
            marker = json.loads(self.resume_path.read_text(encoding="utf-8"))
            if marker.get("plan") == path.name:
                self.clear_resume()
                self.resume_note = None
        except (OSError, ValueError):
            pass
        if started:
            return {"message": "Removed " + path.name + " from the page. Its progress and log were kept in plans/removed/"
                    + folder.name + "."}
        return {"message": "Deleted " + path.name + " (nothing had been sent from it)."}

    def plan_detail(self, plan_file):
        path = inside(self.plans, plan_file)
        return {"name": path.name, **dn_request.Plan(path).summary()}

    # ------------------------------------------------ tests

    def test_musicbrainz(self):
        settings = self.settings()
        settings.require_musicbrainz()
        mb = csv_to_plan.MusicBrainz(settings)
        mb.delay = 0
        try:
            found = mb.search('recording:"Song 2" AND artist:"Blur"')
        except Exception as error:
            return {"ok": False, "message": "MusicBrainz did not answer: " + str(error)}
        return {"ok": bool(found), "message": "MusicBrainz answered with " + str(len(found)) + " results for a test search."
                if found else "MusicBrainz answered, but the test search found nothing."}

    def test_droppedneedle(self, password):
        settings = self.settings()
        settings.require_droppedneedle()
        try:
            session = dn_request.Session(settings["dn_url"], settings["dn_username"], self.password(password),
                                         api_version=settings["dn_api"])
            count = dn_request.active_count(session)
        except (RuntimeError, ValueError) as error:
            return {"ok": False, "message": str(error)}
        return {"ok": True, "message": "Logged in (DroppedNeedle API " + session.api + "). Active requests right now: "
                + str(count) + "."}

    # ------------------------------------------------ downloads

    def download_path(self, folder, name):
        if folder == "library":
            path = self.settings().library_csv_path
            if not path.is_file():
                raise ValueError("No library list yet.")
            return path
        directory = {"lists": self.lists, "plans": self.plans}.get(folder)
        if directory is None:
            raise ValueError("Unknown folder.")
        path = inside(directory, name)
        if path.suffix not in (".csv", ".json", ".jsonl") or not path.is_file():
            raise ValueError("File not found.")
        return path


# ---------------------------------------------------------------- HTTP

class Handler(BaseHTTPRequestHandler):
    server_version = "DNRequester/" + VERSION
    app = None  # set in main()
    page_password = None

    def log_message(self, fmt, *args):  # keep the console for job output
        pass

    # ------------------------------------------------ helpers

    def authorized(self):
        if not self.page_password:
            return True
        header = self.headers.get("Authorization", "")
        if header.startswith("Basic "):
            try:
                decoded = base64.b64decode(header[6:]).decode("utf-8")
                given = decoded.split(":", 1)[1] if ":" in decoded else ""
                return hmac.compare_digest(given.encode(), self.page_password.encode())
            except (ValueError, UnicodeDecodeError):
                return False
        return False

    def send_body(self, code, body, content_type, extra=None):
        self.send_response(code)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        for key, value in (extra or {}).items():
            self.send_header(key, value)
        self.end_headers()
        self.wfile.write(body)

    def send_json(self, data, code=200):
        self.send_body(code, json.dumps(data).encode("utf-8"), "application/json; charset=utf-8")

    def read_body(self, limit):
        length = int(self.headers.get("Content-Length") or 0)
        if length > limit:
            raise ValueError("The file is too large (limit " + str(limit // (1024 * 1024)) + " MB).")
        return self.rfile.read(length) if length else b""

    def read_json(self):
        body = self.read_body(MAX_JSON_BYTES)
        try:
            data = json.loads(body or b"{}")
        except ValueError:
            raise ValueError("Bad request.")
        if not isinstance(data, dict):
            raise ValueError("Bad request.")
        return data

    def check(self):
        if self.authorized():
            return True
        self.send_body(401, b"Password required", "text/plain; charset=utf-8",
                       {"WWW-Authenticate": 'Basic realm="Unofficial DroppedNeedle Requester"'})
        return False

    # ------------------------------------------------ routes

    def do_GET(self):
        url = urlparse(self.path)
        query = {k: v[0] for k, v in parse_qs(url.query).items()}
        if url.path == "/api/health":
            return self.send_json({"ok": True, "version": VERSION})
        if not self.check():
            return
        try:
            if url.path in ("/", "/index.html"):
                body = (HERE / "web" / "index.html").read_bytes()
                return self.send_body(200, body, "text/html; charset=utf-8")
            if url.path == "/api/overview":
                return self.send_json(self.app.overview())
            if url.path == "/api/list":
                return self.send_json(self.app.list_preview(query.get("name", "")))
            if url.path == "/api/plan":
                return self.send_json(self.app.plan_detail(query.get("name", "")))
            if url.path == "/api/download":
                path = self.app.download_path(query.get("folder", ""), query.get("name", ""))
                kind = "text/csv" if path.suffix == ".csv" else "application/json"
                return self.send_body(200, path.read_bytes(), kind + "; charset=utf-8",
                                      {"Content-Disposition": 'attachment; filename="' + path.name + '"'})
            self.send_json({"error": "Not found"}, 404)
        except (ValueError, RuntimeError, OSError) as error:
            self.send_json({"error": str(error)}, 400)

    def do_POST(self):
        url = urlparse(self.path)
        query = {k: v[0] for k, v in parse_qs(url.query).items()}
        if not self.check():
            return
        app = self.app
        try:
            if url.path == "/api/upload":
                return self.send_json(app.upload(query.get("filename", ""), self.read_body(MAX_UPLOAD_BYTES)))
            if url.path == "/api/library/upload":
                return self.send_json(app.upload_library(self.read_body(MAX_UPLOAD_BYTES)))
            data = self.read_json()
            if url.path == "/api/library/export":
                return self.send_json(app.export_library(data.get("password")))
            if url.path == "/api/convert":
                return self.send_json(app.convert(
                    data.get("upload", ""), data.get("playlists") or [],
                    data.get("name", ""), bool(data.get("keep_duplicates")),
                ))
            if url.path == "/api/review/save":
                return self.send_json(app.save_review(data.get("name", ""), data.get("edits") or []))
            if url.path == "/api/match/start":
                app.start_match(data.get("list", ""), data.get("password"))
                return self.send_json({"ok": True})
            if url.path == "/api/list/remove":
                return self.send_json(app.remove_list(data.get("name", "")))
            if url.path == "/api/plan/remove":
                return self.send_json(app.remove_plan(data.get("plan", "")))
            if url.path == "/api/match/stop":
                app.stop_job("match")
                return self.send_json({"ok": True})
            if url.path == "/api/send/start":
                app.start_send(data.get("plan", ""), data.get("password"), bool(data.get("loop", True)))
                return self.send_json({"ok": True})
            if url.path == "/api/send/stop":
                app.stop_job("send")
                return self.send_json({"ok": True})
            if url.path == "/api/send/resolve":
                app.start_resolve(data.get("plan", ""), data.get("password"))
                return self.send_json({"ok": True})
            if url.path == "/api/settings":
                app.settings().save(data.get("values") or {})
                return self.send_json(app.settings_info())
            if url.path == "/api/test/musicbrainz":
                return self.send_json(app.test_musicbrainz())
            if url.path == "/api/test/droppedneedle":
                return self.send_json(app.test_droppedneedle(data.get("password")))
            self.send_json({"error": "Not found"}, 404)
        except (ValueError, RuntimeError, OSError) as error:
            self.send_json({"error": str(error)}, 400)


def main():
    parser = argparse.ArgumentParser(description="Unofficial DroppedNeedle Requester web page.")
    parser.add_argument("--host", default=os.environ.get("APP_HOST") or "127.0.0.1",
                        help="address to listen on (0.0.0.0 = every network; default 127.0.0.1)")
    parser.add_argument("--port", type=int, default=int(os.environ.get("APP_PORT") or 8690))
    parser.add_argument("--data", type=Path, default=Path(os.environ.get("DATA_DIR") or HERE / "data"),
                        help="folder for lists, plans, logs and settings")
    parser.add_argument("--settings", type=Path, default=None,
                        help="settings file (default: <data>/settings.ini)")
    args = parser.parse_args()

    settings_path = args.settings or (Path(os.environ["SETTINGS_FILE"]) if os.environ.get("SETTINGS_FILE")
                                      else args.data / "settings.ini")
    app = App(args.data, settings_path)
    try:
        app.settings()
    except ValueError as error:
        print("Settings problem: " + str(error), file=sys.stderr)
        print("The page still starts; fix the setting and restart.", file=sys.stderr)

    Handler.app = app
    Handler.page_password = os.environ.get("APP_PASSWORD") or None
    server = ThreadingHTTPServer((args.host, args.port), Handler)
    server.daemon_threads = True

    def shutdown(_signum, _frame):
        app.shutting_down = True
        for job in app.jobs.values():
            if job is not None and job.status == "running":
                job.stop.set()
        threading.Thread(target=server.shutdown, daemon=True).start()

    signal.signal(signal.SIGTERM, shutdown)
    shown = "localhost" if args.host in ("0.0.0.0", "::") else args.host
    print("Unofficial DroppedNeedle Requester " + VERSION + " on http://" + shown + ":" + str(args.port), flush=True)
    print("Data folder: " + str(app.data) + " | settings: " + str(settings_path), flush=True)
    if args.host in ("0.0.0.0", "::") and not Handler.page_password:
        print("Note: reachable from your network with no page password. Set APP_PASSWORD to add one.", flush=True)
    try:
        app.auto_resume()
    except (ValueError, RuntimeError, OSError) as error:
        print("Could not resume: " + str(error), flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        shutdown(None, None)
    finally:
        for job in app.jobs.values():
            if job is not None and job.thread is not None:
                job.thread.join(timeout=8)
        server.server_close()
        print("Stopped.", flush=True)


if __name__ == "__main__":
    main()
