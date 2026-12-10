#!/usr/bin/env python3
"""Library check: skip songs that are already in your music library.

The library list comes from one of two places (setting LIBRARY_CHECK):
  droppedneedle  read DroppedNeedle's own library (it scans your music folder)
  csv            a CSV file (LIBRARY_CSV, default library.csv next to settings.ini)
  off            no library check (the default)

A song counts as "in the library" when:
  * its MusicBrainz recording ID is in the library, or
  * the library has a track with the same title and the same artist.
A song whose title is in the library, but by another artist, is a "near match":
it goes to the review list so you can decide (it may be a cover, or a
different song with the same name).

Titles are compared without "feat. ..." credits and without remaster / radio
edit / single version labels. Live, remix and acoustic versions count as
different songs.

The library CSV needs artist and title columns. Optional: length, album, and a
recording ID column (mbid / musicbrainz_recording_id). An exiftool export with
Artist and Title columns works too.

Command line: export DroppedNeedle's library to a CSV (read-only on the server):
  python3 library.py export library.csv
"""

import argparse
import csv
import getpass
import re
import sys
import urllib.parse
from datetime import datetime, timezone
from pathlib import Path

import csv_to_plan
import dn_config
import dn_request

HERE = Path(__file__).resolve().parent
PAGE_SIZE = 200
MAX_PAGES = 10000
EXPORT_FIELDS = ["artist", "title", "album", "length", "mbid"]

FEAT = re.compile(r"\s*[\(\[]\s*(feat|ft|featuring|with)\b[^\)\]]*[\)\]]", re.I)
FEAT_TAIL = re.compile(r"\s+(feat|ft|featuring)\b\.?.*$", re.I)
LABEL_WORDS = r"(remaster|remastered|radio edit|single version|album version|explicit|clean|mono|stereo)"
LABEL_BRACKET = re.compile(r"\s*[\(\[][^\)\]]*\b" + LABEL_WORDS + r"\b[^\)\]]*[\)\]]", re.I)
LABEL_DASH = re.compile(r"\s+-\s+[^-]*\b" + LABEL_WORDS + r"\b.*$", re.I)
# A label that also names another version is kept, e.g. "(Clean Bandit Remix)"
# or "- Live / Remastered 2011": those are different songs.
OTHER_VERSION = re.compile(r"\b(remix|mix|live|acoustic|instrumental|karaoke|demo|cover)\b", re.I)


def _drop_label(match):
    return match.group(0) if OTHER_VERSION.search(match.group(0)) else ""


def title_key(title):
    text = title or ""
    for pattern in (FEAT, FEAT_TAIL):
        text = pattern.sub("", text)
    for pattern in (LABEL_BRACKET, LABEL_DASH):
        text = pattern.sub(_drop_label, text)
    return csv_to_plan.norm(text) or csv_to_plan.norm(title)


class Library:
    def __init__(self, tracks, source):
        """tracks: dicts with artist, title, and optional mbid, album, length."""
        self.source = source
        self.count = 0
        self.ids = {}
        self.by_title = {}
        for track in tracks:
            artist, title = (track.get("artist") or "").strip(), (track.get("title") or "").strip()
            mbid = csv_to_plan.clean_mbid(track.get("mbid"))
            if not title and not mbid:
                continue
            self.count += 1
            label = (artist or "?") + " — " + (title or "?")
            if mbid:
                self.ids[mbid] = label
            key = title_key(title)
            if key:
                self.by_title.setdefault(key, []).append((artist, label))
        self.with_ids = len(self.ids)

    def check(self, artist, title, mbid=None, names=True):
        """Return ("owned" | "near", reason) or None.

        names=False checks the recording ID only (used when you picked the ID by hand).
        """
        mbid = csv_to_plan.clean_mbid(mbid)
        if mbid and mbid in self.ids:
            return "owned", "same recording ID as " + self.ids[mbid]
        if not names:
            return None
        found = self.by_title.get(title_key(title), [])
        for found_artist, label in found:
            if csv_to_plan.artist_matches(artist, found_artist):
                return "owned", "same artist and title as " + label
        if found:
            return "near", ("title already in your library as " + found[0][1]
                            + "; if this is a different song, use the guess")
        return None

    def summary(self):
        return (str(self.count) + " tracks from " + self.source + " ("
                + str(self.with_ids) + " with a recording ID)")


# ---------------------------------------------------------------- sources

def fetch_droppedneedle(session, say=None):
    """Read every track in DroppedNeedle's library (GET only). Returns a list of dicts.

    v1 pages with offset; v3 pages with a cursor (after / next).
    """
    tracks, seen, offset, cursor = [], set(), 0, None
    v3 = session.api == "v3"
    for _ in range(MAX_PAGES):
        query = "?limit=" + str(PAGE_SIZE)
        if v3:
            query += ("&after=" + urllib.parse.quote(cursor, safe="")) if cursor else ""
        else:
            query += "&offset=" + str(offset)
        data = session.get(session.path("library") + query)
        items, total = data.get("items"), data.get("total")
        if not isinstance(items, list) or type(total) is not int:
            raise RuntimeError("Unexpected library format from DroppedNeedle")
        for item in items:
            if not isinstance(item, dict) or item.get("id") in seen:
                continue
            seen.add(item.get("id"))
            seconds = item.get("duration_seconds")
            tracks.append({
                "artist": item.get("artist_name") or "",
                "title": item.get("title") or "",
                "album": item.get("album_title") or "",
                "length": csv_to_plan.format_length(round(seconds)) if isinstance(seconds, (int, float)) and seconds > 0 else "",
                "mbid": item.get("recording_mbid") or item.get("musicbrainz_recording_id") or "",
            })
        offset += len(items)
        if v3:
            cursor = data.get("next")
            if not items or not cursor:
                break
        elif not items or offset >= total:
            break
    else:
        raise RuntimeError("DroppedNeedle's library is longer than expected")
    if say:
        say("Read " + str(len(tracks)) + " tracks from DroppedNeedle's library.")
    return tracks


def read_csv(path):
    path = Path(path)
    if not path.is_file():
        raise ValueError("No library list at " + str(path) + ". Export one from DroppedNeedle or upload a CSV first.")
    return csv_to_plan.read_rows(path)


def write_csv(path, tracks):
    csv_to_plan.write_csv(path, EXPORT_FIELDS, tracks)


def loader(settings, csv_path=None):
    """Return a function (session, say) -> Library, or None when the check is off.

    The session is only used for the droppedneedle source.
    """
    mode = settings["library_check"]
    if mode == "off":
        return None
    if mode == "csv":
        path = Path(csv_path or settings.library_csv_path)
        return lambda session, say: _from_csv(path, say)
    return lambda session, say: Library(fetch_droppedneedle(session, say), "DroppedNeedle")


def _from_csv(path, say):
    library = Library(read_csv(path), path.name)
    if say:
        say("Library list: " + library.summary())
    return library


# ---------------------------------------------------------------- command line

def main():
    parser = argparse.ArgumentParser(description="Export DroppedNeedle's library to a CSV (read-only).")
    parser.add_argument("command", choices=["export"])
    parser.add_argument("csv", type=Path, help="where to write the library list")
    parser.add_argument("--settings", type=Path, default=HERE / "settings.ini")
    parser.add_argument("--overwrite", action="store_true", help="replace an existing file")
    args = parser.parse_args()

    settings = dn_config.load(args.settings)
    settings.require_droppedneedle()
    if args.csv.exists() and not args.overwrite:
        sys.exit("Output already exists: " + str(args.csv) + " (use --overwrite to replace it)")
    password = settings.password_from_env or getpass.getpass(
        "DroppedNeedle password for " + settings["dn_username"] + ": ")
    session = dn_request.Session(settings["dn_url"], settings["dn_username"], password,
                                 api_version=settings["dn_api"])
    tracks = fetch_droppedneedle(session, dn_request.console)
    write_csv(args.csv, tracks)
    with_ids = sum(1 for t in tracks if t["mbid"])
    print("Wrote", len(tracks), "tracks to", args.csv, "(" + str(with_ids) + " with a recording ID)",
          datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC"))
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except (RuntimeError, ValueError) as error:
        sys.exit("STOP: " + str(error))
