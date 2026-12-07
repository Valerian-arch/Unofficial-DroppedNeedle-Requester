#!/usr/bin/env python3
"""Turn a Spotify playlist export into a song CSV for csv_to_plan.py.

Reads:
  * Spotify's own data export (Spotify account page > Privacy >
    "Download your data"). Inside the zip: Playlist1.json, Playlist2.json, ...
    (your playlists) and YourLibrary.json (Liked Songs).
  * Exportify CSV files (one file per playlist; these include song lengths).

Writes one CSV with the columns: artist, title, length, album, playlist,
spotify_uri. csv_to_plan.py reads it as it is.

Podcast episodes and local files are left out. The same song appearing twice
(in one playlist or across several) is written once, unless you add
--keep-duplicates.

Reads local files only. Sends nothing anywhere.

Usage:
  python3 playlist_to_csv.py Playlist1.json --list
  python3 playlist_to_csv.py Playlist1.json --playlist "Workout" -o workout.csv
  python3 playlist_to_csv.py Playlist1.json Playlist2.json -o all_playlists.csv
  python3 playlist_to_csv.py YourLibrary.json -o liked_songs.csv
  python3 playlist_to_csv.py "My Playlist.csv" -o my_playlist_songs.csv   (Exportify)
"""

import argparse
import csv
import json
import re
import sys
import unicodedata
from pathlib import Path

OUTPUT_FIELDS = ["artist", "title", "length", "album", "playlist", "spotify_uri"]


def norm(text):
    text = unicodedata.normalize("NFKD", text or "")
    text = "".join(ch for ch in text if not unicodedata.combining(ch))
    return re.sub(r"[^a-z0-9]+", " ", text.lower()).strip()


def ms_to_length(value):
    try:
        ms = int(float(value))
    except (TypeError, ValueError):
        return ""
    if ms <= 0:
        return ""
    seconds = round(ms / 1000)
    return str(seconds // 60) + ":" + str(seconds % 60).zfill(2)


def first_artist(text):
    """Exportify lists every artist in one field; keep the main (first) one."""
    text = (text or "").strip()
    separator = ";" if ";" in text else ","
    return text.split(separator)[0].strip()


def song(artist, title, album="", length="", playlist="", uri=""):
    return {
        "artist": (artist or "").strip(),
        "title": (title or "").strip(),
        "length": length,
        "album": (album or "").strip(),
        "playlist": playlist,
        "spotify_uri": uri or "",
    }


# ---------------------------------------------------------------- readers
# Each reader returns a list of (playlist_name, songs, skipped_count) and
# raises ValueError if the file is not a format it knows.

def read_spotify_json(path):
    path = Path(path)
    try:
        data = json.loads(path.read_text(encoding="utf-8-sig"))
    except (ValueError, UnicodeDecodeError) as error:
        raise ValueError("Could not read " + path.name + " as JSON: " + str(error))
    if not isinstance(data, dict):
        raise ValueError(path.name + " is not a Spotify playlist or library export.")

    playlists = []
    if isinstance(data.get("playlists"), list):
        # Playlist1.json, Playlist2.json, ...
        for entry in data["playlists"]:
            if not isinstance(entry, dict):
                continue
            name = (entry.get("name") or "Untitled playlist").strip()
            songs, skipped = [], 0
            for item in entry.get("items") or []:
                track = item.get("track") if isinstance(item, dict) else None
                if not isinstance(track, dict) or not track.get("trackName"):
                    skipped += 1  # podcast episode, local file or removed track
                    continue
                songs.append(song(
                    track.get("artistName"), track.get("trackName"),
                    track.get("albumName"), "", name, track.get("trackUri"),
                ))
            playlists.append((name, songs, skipped))
    if isinstance(data.get("tracks"), list):
        # YourLibrary.json (Liked Songs)
        songs, skipped = [], 0
        for track in data["tracks"]:
            if not isinstance(track, dict) or not track.get("track"):
                skipped += 1
                continue
            songs.append(song(
                track.get("artist"), track.get("track"), track.get("album"),
                "", "Liked Songs", track.get("uri"),
            ))
        playlists.append(("Liked Songs", songs, skipped))
    if not playlists:
        raise ValueError(
            path.name + " has no 'playlists' or 'tracks' list. Use Playlist1.json "
            "(and Playlist2.json, ...) or YourLibrary.json from Spotify's data export."
        )
    return playlists


def read_exportify_csv(path, name=None):
    path = Path(path)
    with path.open(newline="", encoding="utf-8-sig") as handle:
        reader = csv.DictReader(handle)
        header = {(field or "").strip().lower(): field for field in (reader.fieldnames or [])}

        def column(*names):
            for candidate in names:
                if candidate in header:
                    return header[candidate]
            return None

        title_col = column("track name", "title", "song", "song name", "track")
        artist_col = column("artist name(s)", "artist name", "artist", "artists")
        if not title_col or not artist_col:
            raise ValueError(
                path.name + " doesn't look like an Exportify playlist CSV (no 'Track Name' "
                "and 'Artist Name(s)' columns). Found: " + ", ".join(reader.fieldnames or [])
            )
        album_col = column("album name", "album")
        length_col = column("duration (ms)", "track duration (ms)", "duration_ms")
        uri_col = column("track uri", "spotify uri", "uri")
        name = name or path.stem
        songs, skipped = [], 0
        for row in reader:
            title = (row.get(title_col) or "").strip()
            artist = first_artist(row.get(artist_col))
            if not title or not artist:
                skipped += 1
                continue
            uri = (row.get(uri_col) or "") if uri_col else ""
            if uri.startswith("spotify:local:"):
                skipped += 1
                continue
            songs.append(song(
                artist, title,
                row.get(album_col) if album_col else "",
                ms_to_length(row.get(length_col)) if length_col else "",
                name, uri,
            ))
    return [(name, songs, skipped)]


def read_any(path, name=None):
    path = Path(path)
    if not path.is_file():
        raise ValueError("File not found: " + str(path))
    if path.suffix.lower() == ".json":
        return read_spotify_json(path)
    if path.suffix.lower() in (".csv", ".tsv", ".txt"):
        return read_exportify_csv(path, name)
    raise ValueError(path.name + ": expected a .json (Spotify data export) or .csv (Exportify) file.")


def read_many(paths):
    playlists = []
    for path in paths:
        playlists.extend(read_any(path))
    return playlists


def select(playlists, wanted_names):
    if not wanted_names:
        return playlists
    wanted = {name.strip().lower() for name in wanted_names}
    chosen = [p for p in playlists if p[0].strip().lower() in wanted]
    found = {p[0].strip().lower() for p in chosen}
    missing = [name for name in wanted_names if name.strip().lower() not in found]
    if missing:
        raise ValueError("Playlist not found: " + ", ".join(missing) + ". Use --list to see the exact names.")
    return chosen


def combine(playlists, keep_duplicates=False):
    """Returns (rows, stats)."""
    rows, seen = [], set()
    total = skipped_total = duplicates = 0
    for _name, songs, skipped in playlists:
        skipped_total += skipped
        for item in songs:
            total += 1
            key = (norm(item["artist"]), norm(item["title"]))
            if not keep_duplicates and key in seen:
                duplicates += 1
                continue
            seen.add(key)
            rows.append(item)
    stats = {"playlists": len(playlists), "found": total, "duplicates": duplicates,
             "left_out": skipped_total, "written": len(rows)}
    return rows, stats


def write_rows(path, rows):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", newline="", encoding="utf-8") as handle:
        writer = csv.DictWriter(handle, fieldnames=OUTPUT_FIELDS)
        writer.writeheader()
        writer.writerows(rows)


# ---------------------------------------------------------------- command line

def main():
    parser = argparse.ArgumentParser(
        description="Turn a Spotify playlist export into a song CSV for csv_to_plan.py.",
        epilog="See README.md for how to get the export from Spotify.",
    )
    parser.add_argument("files", type=Path, nargs="+",
                        help="Playlist1.json, YourLibrary.json or Exportify .csv files")
    parser.add_argument("--list", action="store_true", help="only list the playlists and song counts")
    parser.add_argument("--playlist", action="append", default=[],
                        help="only this playlist (exact name, not case-sensitive); repeat for more")
    parser.add_argument("-o", "--output", type=Path, help="CSV to write (default: <first file>_songs.csv)")
    parser.add_argument("--keep-duplicates", action="store_true", help="write repeated songs every time")
    parser.add_argument("--overwrite", action="store_true", help="replace the output file if it exists")
    args = parser.parse_args()

    try:
        playlists = read_many(args.files)
        if args.list:
            print("Playlists found:")
            for name, songs, skipped in playlists:
                extra = " (+" + str(skipped) + " episodes/local files left out)" if skipped else ""
                print("  " + str(len(songs)).rjust(5) + " songs  " + name + extra)
            return 0
        playlists = select(playlists, args.playlist)
    except ValueError as error:
        sys.exit("STOP: " + str(error))

    output = args.output or args.files[0].with_name(args.files[0].stem + "_songs.csv")
    if output.exists() and not args.overwrite:
        sys.exit("Output already exists: " + str(output) + " (use --overwrite or -o another name)")

    rows, stats = combine(playlists, args.keep_duplicates)
    if not rows:
        sys.exit("No songs to write.")
    write_rows(output, rows)

    print("Playlists:", stats["playlists"], "| songs found:", stats["found"],
          "| duplicates left out:", stats["duplicates"],
          "| episodes/local files left out:", stats["left_out"])
    print("Wrote", len(rows), "songs to", output)
    print("Next: python3 csv_to_plan.py " + ('"' + str(output) + '"' if " " in str(output) else str(output)))
    return 0


if __name__ == "__main__":
    sys.exit(main())
