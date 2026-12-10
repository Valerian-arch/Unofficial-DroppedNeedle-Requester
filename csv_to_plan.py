#!/usr/bin/env python3
"""Turn a CSV list of songs into a DroppedNeedle request plan.

For each row it looks the song up in MusicBrainz (the public server or your
own mirror, see settings) and picks the best recording:
  1. the artist must match;
  2. if the CSV gives a length, the recording must be within 5 seconds of it;
  3. then the highest search score;
  4. then a plain studio album over a single, compilation or live release.

Confident matches go into the plan. Everything else goes into a review CSV.
The review CSV is itself a valid input: paste the right MusicBrainz recording
ID into its "mbid" column (or leave it blank to search again) and run this
script on it to make a second plan.

Input CSV columns (header names are not case-sensitive):
  required: artist, title     (also accepted: "Artist Name", "Song", "Song Name", "Track")
  optional: length            ("3:45", "1:02:03" or seconds; also "Duration")
            album             (only used as a hint in the review file)
            mbid              (a MusicBrainz recording ID; skips the search)

Writes, next to the CSV (or in --out-dir):
  <name>_plan.json     the plan for dn_request.py
  <name>_review.csv    songs that need a human look (re-usable as input)
  <name>_matches.csv   every row with its result, for your records

Library check (optional): with --library-csv, or when LIBRARY_CHECK is not
"off", songs already in your library list are left out (status IN_LIBRARY),
and songs whose title is in the library by another artist go to review.
See library.py.

Sends GET requests to MusicBrainz only. Never contacts DroppedNeedle.

Usage:
  python3 csv_to_plan.py songs.csv
  python3 csv_to_plan.py songs.csv --out-dir plans --overwrite
"""

import argparse
import csv
import json
import re
import sys
import threading
import time
import unicodedata
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

import dn_config

HERE = Path(__file__).resolve().parent
SEARCH_LIMIT = 25
MAX_ERRORS_IN_A_ROW = 5
RETRIES = 3
PROGRESS_EVERY = 25

COLUMN_ALIASES = {
    "artist": ("artist", "artist name", "artists", "performer"),
    "title": ("title", "song", "song name", "song title", "track", "track title", "track name", "name"),
    "length": ("length", "duration", "time", "duration seconds"),
    "album": ("album", "album title", "album name", "release"),
    "mbid": ("mbid", "recording mbid", "recording id", "musicbrainz id", "mb recording id"),
}

REVIEW_FIELDS = [
    "artist", "title", "length", "album", "mbid",
    "status", "reason",
    "guess_artist", "guess_title", "guess_album", "guess_length", "guess_mbid", "guess_link",
]
MATCH_FIELDS = [
    "row", "artist", "title", "length", "status", "reason", "score",
    "mb_artist", "mb_title", "mb_album", "mb_length", "recording_mbid",
    "release_id", "release_group_mbid",
]
REVIEW_STATUSES = ("REVIEW", "NONE", "ERROR", "NOT_CHECKED")


# ---------------------------------------------------------------- text helpers

def norm(text):
    text = unicodedata.normalize("NFKD", text or "")
    text = "".join(ch for ch in text if not unicodedata.combining(ch))
    text = text.replace("’", "'").replace("‐", "-").lower()
    return re.sub(r"[^a-z0-9]+", " ", text).strip()


def artist_words(text):
    text = " " + norm(text) + " "
    text = text.replace(" and ", " ").replace(" the ", " ")
    return " ".join(text.split())


def artist_matches(wanted, found):
    a, b = artist_words(wanted), artist_words(found)
    return bool(a) and bool(b) and (a in b or b in a)


def lucene_escape(text):
    return re.sub(r'[\\"]', " ", text or "")


def parse_length(text):
    """'3:45', '1:02:03' or '225' (seconds) -> int seconds, or None."""
    text = (text or "").strip()
    if not text:
        return None
    if re.fullmatch(r"\d+(\.\d+)?", text):
        seconds = round(float(text))
        return seconds if seconds > 0 else None
    match = re.fullmatch(r"(?:(\d+):)?(\d{1,2}):(\d{2})", text)
    if not match:
        return None
    hours, minutes, seconds = match.groups()
    total = int(hours or 0) * 3600 + int(minutes) * 60 + int(seconds)
    return total if total > 0 else None


def format_length(seconds):
    if not seconds:
        return ""
    return str(seconds // 60) + ":" + str(seconds % 60).zfill(2)


def clean_mbid(text):
    match = re.search(
        r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}", (text or "").lower()
    )
    return match.group(0) if match else None


# ---------------------------------------------------------------- MusicBrainz

class MusicBrainz:
    def __init__(self, settings, stop=None):
        self.base = settings["mb_url"]
        self.delay = settings["mb_delay"]
        self.user_agent = settings.user_agent
        self.stop = stop or threading.Event()
        self.last_call = 0.0

    def _sleep(self, seconds):
        if seconds > 0 and self.stop.wait(seconds):
            raise KeyboardInterrupt

    def get(self, path, params):
        url = self.base + path + "?" + urllib.parse.urlencode({**params, "fmt": "json"})
        request = urllib.request.Request(url, headers={"User-Agent": self.user_agent})
        for attempt in range(1, RETRIES + 1):
            self._sleep(self.delay - (time.monotonic() - self.last_call))
            self.last_call = time.monotonic()
            try:
                with urllib.request.urlopen(request, timeout=30) as response:
                    return json.load(response)
            except urllib.error.HTTPError as error:
                if error.code == 404:
                    return None
                if error.code in (429, 500, 502, 503, 504) and attempt < RETRIES:
                    self._sleep(5 * attempt)
                    continue
                raise
            except (urllib.error.URLError, OSError):
                if attempt < RETRIES:
                    self._sleep(5 * attempt)
                    continue
                raise
        return None

    def search(self, query):
        data = self.get("/recording/", {"query": query, "limit": SEARCH_LIMIT}) or {}
        return data.get("recordings", [])

    def lookup(self, mbid):
        return self.get(
            "/recording/" + mbid, {"inc": "releases+release-groups+artist-credits"}
        )


def credit_names(recording):
    parts = []
    for credit in recording.get("artist-credit", []) or []:
        if isinstance(credit, dict):
            parts.append(credit.get("name") or (credit.get("artist") or {}).get("name", ""))
            parts.append(credit.get("joinphrase", ""))
    return "".join(parts).strip()


def release_rank(release):
    group = release.get("release-group") or {}
    primary = (group.get("primary-type") or "").lower()
    secondary = [s.lower() for s in (group.get("secondary-types") or [])]
    if primary == "album" and not secondary:
        base = 0
    elif primary in ("single", "ep") and not secondary:
        base = 1
    elif primary == "album":
        base = 2
    else:
        base = 3
    official = 0 if (release.get("status") or "Official") == "Official" else 1
    return (base, official, release.get("date") or "9999")


def pick_release(recording):
    releases = [r for r in (recording.get("releases") or []) if r.get("id")]
    return min(releases, key=release_rank) if releases else {}


def choose(recordings, artist, seconds):
    """Return (recording, status) for the best candidate."""
    candidates = []
    for recording in recordings:
        if not artist_matches(artist, credit_names(recording)):
            continue
        length = recording.get("length")
        length_ok = True
        if seconds and length:
            length_ok = abs(length / 1000 - seconds) <= 5
        candidates.append((length_ok, int(recording.get("score", 0)), recording))
    if not candidates:
        return None, "NONE"
    candidates.sort(key=lambda c: (not c[0], -c[1], release_rank(pick_release(c[2]))))
    length_ok, score, recording = candidates[0]
    if score >= 95 and length_ok:
        return recording, "MATCH"
    if score >= 80:
        return recording, "REVIEW"
    return recording, "NONE"


def find_song(mb, artist, title, seconds):
    query = 'recording:"' + lucene_escape(title) + '" AND artist:"' + lucene_escape(artist) + '"'
    recording, status = choose(mb.search(query), artist, seconds)
    if status != "MATCH":
        fallback, fallback_status = choose(
            mb.search('recording:"' + lucene_escape(title) + '"'), artist, seconds
        )
        order = {"MATCH": 0, "REVIEW": 1, "NONE": 2}
        if fallback is not None and (
            recording is None or order[fallback_status] < order[status]
        ):
            recording, status = fallback, fallback_status
    return recording, status


# ---------------------------------------------------------------- CSV

def map_columns(header):
    normalized = {name: " ".join(name.replace("_", " ").replace("-", " ").lower().split())
                  for name in header if name}
    mapping = {}
    for key, aliases in COLUMN_ALIASES.items():
        for name, norm_name in normalized.items():
            if norm_name in aliases:
                mapping[key] = name
                break
    missing = [key for key in ("artist", "title") if key not in mapping]
    if missing:
        raise ValueError(
            "The CSV needs columns for " + " and ".join(missing)
            + ". Found columns: " + ", ".join(h for h in header if h)
        )
    return mapping


def read_rows(path):
    """Read a song CSV. Raises ValueError if it has no artist/title columns."""
    with Path(path).open(newline="", encoding="utf-8-sig") as handle:
        sample = handle.read(4096)
        handle.seek(0)
        try:
            dialect = csv.Sniffer().sniff(sample, delimiters=",;\t")
        except csv.Error:
            dialect = csv.excel
        reader = csv.DictReader(handle, dialect=dialect)
        mapping = map_columns(reader.fieldnames or [])
        rows = []
        for number, row in enumerate(reader, 2):
            def get(key):
                return (row.get(mapping[key]) or "").strip() if key in mapping else ""
            if not get("artist") and not get("title"):
                continue
            rows.append({
                "row": number,
                "artist": get("artist"),
                "title": get("title"),
                "length": get("length"),
                "album": get("album"),
                "mbid": get("mbid"),
            })
    return rows


def write_csv(path, fields, rows):
    path = Path(path)
    temporary = path.with_name(path.name + ".tmp")
    with temporary.open("w", newline="", encoding="utf-8") as handle:
        writer = csv.DictWriter(handle, fieldnames=fields, extrasaction="ignore")
        writer.writeheader()
        writer.writerows(rows)
    temporary.replace(path)


# ---------------------------------------------------------------- matching

def process(mb, song):
    """Return (result, action or None) for one CSV row."""
    seconds = parse_length(song["length"])
    result = {**song, "status": "", "reason": "", "score": ""}
    if song["mbid"]:
        mbid = clean_mbid(song["mbid"])
        if not mbid:
            result.update(status="REVIEW", reason="the mbid column is not a valid MusicBrainz ID")
            return result, None
        recording = mb.lookup(mbid)
        if not recording:
            result.update(status="REVIEW", reason="no MusicBrainz recording with that mbid")
            return result, None
        status = "MANUAL"
    else:
        if not song["artist"] or not song["title"]:
            result.update(status="REVIEW", reason="artist or title is empty")
            return result, None
        recording, status = find_song(mb, song["artist"], song["title"], seconds)
        if recording is None:
            result.update(status="NONE", reason="no recording by this artist found")
            return result, None

    release = pick_release(recording)
    group = release.get("release-group") or {}
    length = recording.get("length")
    mb_seconds = round(length / 1000) if length else None
    result.update({
        "score": recording.get("score", ""),
        "mb_artist": credit_names(recording),
        "mb_title": recording.get("title", ""),
        "mb_album": release.get("title", ""),
        "mb_length": format_length(mb_seconds),
        "recording_mbid": recording.get("id", ""),
        "release_id": release.get("id", ""),
        "release_group_mbid": group.get("id", ""),
    })
    if status == "REVIEW":
        reason = "length differs by more than 5 s" if seconds and mb_seconds else "low search score"
        result.update(status="REVIEW", reason=reason)
        return result, None
    if status == "NONE":
        result.update(status="NONE", reason="only weak matches found")
        return result, None
    if not release.get("id") or not group.get("id") or not release.get("title"):
        result.update(status="REVIEW", reason="recording has no release (album) in MusicBrainz")
        return result, None
    duration = mb_seconds or seconds
    if not duration:
        result.update(status="REVIEW", reason="no length known; add a length column")
        return result, None
    result["status"] = status
    action = {
        "action": "request_track",
        "recording_mbid": recording["id"],
        "payload": {
            "artist_name": credit_names(recording) or song["artist"],
            "track_title": recording.get("title") or song["title"],
            "album_title": release["title"],
            "release_id": release["id"],
            "release_group_mbid": group["id"],
            "duration_seconds": int(duration),
        },
        "source": {"row": song["row"], "artist": song["artist"], "title": song["title"]},
    }
    return result, action


def review_row(result):
    return {
        "artist": result["artist"],
        "title": result["title"],
        "length": result["length"],
        "album": result["album"],
        "mbid": "",
        "status": result["status"],
        "reason": result["reason"],
        "guess_artist": result.get("mb_artist", ""),
        "guess_title": result.get("mb_title", ""),
        "guess_album": result.get("mb_album", ""),
        "guess_length": result.get("mb_length", ""),
        "guess_mbid": result.get("recording_mbid", ""),
        "guess_link": (
            "https://musicbrainz.org/recording/" + result["recording_mbid"]
            if result.get("recording_mbid") else ""
        ),
    }


def library_check(library, song, result, action):
    """Apply the library check to one song. Returns (result, action)."""
    manual = bool(song["mbid"])  # an ID picked by hand: only an ID match counts
    before = None if manual else library.check(song["artist"], song["title"])
    if before and before[0] == "owned":
        return {**result, "status": "IN_LIBRARY", "reason": before[1]}, None
    if action is None:
        if before and result.get("status") in REVIEW_STATUSES:
            result = {**result, "reason": result.get("reason", "") + "; " + before[1]}
        return result, None
    payload = action["payload"]
    after = library.check(payload["artist_name"], payload["track_title"],
                          action["recording_mbid"], names=not manual)
    if after and after[0] == "owned":
        return {**result, "status": "IN_LIBRARY", "reason": after[1]}, None
    near = before or after
    if near:
        return {**result, "status": "REVIEW", "reason": near[1]}, None
    return result, action


def match_songs(songs, mb, say=print, progress=None, library=None):
    """Look up every song. Returns (results, actions, stopped_early).

    progress(done, total, in_plan) is called after each song if given.
    library (library.Library, optional): songs already in it are left out.
    Stops early on Ctrl+C / mb.stop, or after repeated MusicBrainz errors.
    """
    results, actions, seen = [], [], set()
    errors_in_a_row = 0
    stopped_early = False
    try:
        for index, song in enumerate(songs, 1):
            try:
                owned = None
                if library is not None and not song["mbid"]:
                    owned = library.check(song["artist"], song["title"])
                if owned and owned[0] == "owned":
                    # Already in the library: no MusicBrainz lookup needed.
                    result, action = {**song, "status": "IN_LIBRARY", "reason": owned[1], "score": ""}, None
                else:
                    result, action = process(mb, song)
                    if library is not None:
                        result, action = library_check(library, song, result, action)
                errors_in_a_row = 0
            except (urllib.error.URLError, OSError, ValueError) as error:
                errors_in_a_row += 1
                result, action = {**song, "status": "ERROR", "reason": str(error)[:200]}, None
                if errors_in_a_row >= MAX_ERRORS_IN_A_ROW:
                    results.append(result)
                    say("Stopping: MusicBrainz failed " + str(errors_in_a_row) + " times in a row.")
                    stopped_early = True
                    break
            if action is not None:
                if action["recording_mbid"] in seen:
                    result.update(status="DUPLICATE", reason="same recording as an earlier row")
                    action = None
                else:
                    seen.add(action["recording_mbid"])
                    actions.append(action)
            results.append(result)
            if progress:
                progress(index, len(songs), len(actions))
            if index % PROGRESS_EVERY == 0 or index == len(songs):
                say("  " + str(index) + " / " + str(len(songs)) + " checked | "
                    + str(len(actions)) + " in plan")
    except KeyboardInterrupt:
        say("Stopped. Saving what is done.")
        stopped_early = True

    done = {r["row"] for r in results}
    for song in songs:
        if song["row"] not in done:
            results.append({**song, "status": "NOT_CHECKED", "reason": "run stopped before this row"})
    return results, actions, stopped_early


def write_outputs(plan_path, review_path, matches_path, plan_name, source_name, results, actions):
    """Write the plan (if any), review CSV and matches CSV. Returns status counts."""
    review = [review_row(r) for r in results if r["status"] in REVIEW_STATUSES]
    if actions:
        plan = {
            "plan_name": plan_name,
            "created_utc": datetime.now(timezone.utc).isoformat(),
            "source_csv": source_name,
            "actions": actions,
        }
        plan_path = Path(plan_path)
        temporary = plan_path.with_name(plan_path.name + ".tmp")
        temporary.write_text(json.dumps(plan, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        temporary.replace(plan_path)
    write_csv(review_path, REVIEW_FIELDS, review)
    write_csv(matches_path, MATCH_FIELDS, results)
    counts = {}
    for r in results:
        counts[r["status"]] = counts.get(r["status"], 0) + 1
    return counts, len(review)


# ---------------------------------------------------------------- command line

def main():
    parser = argparse.ArgumentParser(
        description="Turn a CSV song list into a DroppedNeedle request plan.",
        epilog="See README.md for the CSV format and the full workflow.",
    )
    parser.add_argument("csv", type=Path, help="the song list (CSV)")
    parser.add_argument("--out-dir", type=Path, help="where to write the outputs (default: next to the CSV)")
    parser.add_argument("--settings", type=Path, default=HERE / "settings.ini")
    parser.add_argument("--overwrite", action="store_true", help="replace existing output files")
    parser.add_argument("--library-csv", type=Path,
                        help="leave out songs already in this library list (see library.py)")
    args = parser.parse_args()

    try:
        settings = dn_config.load(args.settings)
        settings.require_musicbrainz()
        if not args.csv.is_file():
            raise ValueError("CSV not found: " + str(args.csv))
        songs = read_rows(args.csv)
        library = None
        library_path = args.library_csv
        if library_path is None and settings["library_check"] != "off":
            # This script never contacts DroppedNeedle, so it always uses the CSV.
            library_path = settings.library_csv_path
        if library_path is not None:
            import library as library_module
            library = library_module.Library(library_module.read_csv(library_path), Path(library_path).name)
            print("Library list:", library.summary())
    except ValueError as error:
        sys.exit("STOP: " + str(error))
    if not songs:
        sys.exit("No songs found in " + str(args.csv))

    out_dir = args.out_dir or args.csv.resolve().parent
    out_dir.mkdir(parents=True, exist_ok=True)
    stem = args.csv.stem
    plan_path = out_dir / (stem + "_plan.json")
    review_path = out_dir / (stem + "_review.csv")
    matches_path = out_dir / (stem + "_matches.csv")
    if not args.overwrite:
        existing = [p for p in (plan_path, review_path, matches_path) if p.exists()]
        if existing:
            sys.exit(
                "Output already exists: " + ", ".join(p.name for p in existing)
                + "\nUse --overwrite to replace it. Do not overwrite a plan that"
                " dn_request.py has already started; make a new CSV name instead."
            )

    print("Songs in CSV:", len(songs), "| MusicBrainz:", settings["mb_url"])
    estimate = len(songs) * settings["mb_delay"] * 2 / 60
    print("Rough time: up to", max(1, round(estimate)), "min. Ctrl+C stops and saves what is done.")

    mb = MusicBrainz(settings)
    results, actions, stopped_early = match_songs(songs, mb, say=lambda text: print(text, flush=True),
                                                  library=library)
    counts, review_count = write_outputs(
        plan_path, review_path, matches_path, stem, args.csv.name, results, actions
    )

    print()
    print("Results:", ", ".join(k + " " + str(v) for k, v in sorted(counts.items())))
    if actions:
        print("Plan:   ", plan_path, "(" + str(len(actions)) + " songs)")
    else:
        print("Plan:    none written (no confident matches)")
    print("Review: ", review_path, "(" + str(review_count) + " songs)")
    print("All:    ", matches_path)
    if review_count:
        print("\nTo add review songs: put the right MusicBrainz recording ID in the 'mbid'"
              " column (guess_mbid is the best guess), then run this script on the review CSV.")
    if stopped_early:
        print("The run stopped early. Run this script on the review CSV to carry on.")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
