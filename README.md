# Unofficial DroppedNeedle Requester

Bulk-request songs in DroppedNeedle from a song list or a Spotify playlist, a few at a time, so your server isn't swamped.

1. **Add songs:** upload a CSV (artist and title), an Exportify playlist CSV, or Spotify's own data export.
2. **Match:** every song is looked up in MusicBrainz. Confident matches become a plan. Unsure ones go to a review list you can fix on the page.
3. **Send:** the plan goes to DroppedNeedle in small batches. Each batch waits until the downloads have finished, plus a cooldown, before the next one starts. You can stop and start at any time without sending a song twice.

It runs as a **web page**, either in a Docker container or straight from Python. Each step also has a command-line script.

> [!NOTE]
> This is an unofficial helper and isn't part of DroppedNeedle. It uses DroppedNeedle's web API: `/api/v1/...` on DroppedNeedle 2 and `/api/v3/...` on DroppedNeedle 3, detected automatically. v1 was tested against one home server; v3 so far only against a test copy built from DroppedNeedle 3's published API description. Try a small list first.

## Contents

- [Run it with Docker](#run-it-with-docker)
- [Run it without Docker](#run-it-without-docker)
- [Settings](#settings)
- [Using the page](#using-the-page)
- [Song list format](#song-list-format)
- [Getting a Spotify export](#getting-a-spotify-export)
- [Library check](#library-check)
- [How it stays safe](#how-it-stays-safe)
- [Command-line scripts](#command-line-scripts)
- [Problems](#problems)

## Run it with Docker

This works on a home server (Unraid, TrueNAS, Synology, a Proxmox VM, any Linux box) or on a personal computer with Docker Desktop. A server is better for long lists, because sending 500 songs gently can take a day or more and a computer has to stay awake for all of it.

1. Make a folder and download `docker-compose.yml` from this repository into it.
2. Open `docker-compose.yml` and change the three lines marked `CHANGE`:
   - `DN_URL`: your server's IP and DroppedNeedle's port, e.g. `http://192.168.1.50:8688`. **Don't use `localhost`.** Inside a container, localhost is the container itself.
   - `DN_USERNAME`: your DroppedNeedle username.
   - `MB_USER_AGENT`: your email or website. MusicBrainz asks every program for a contact.
3. Start it:
   ```sh
   docker compose up -d
   ```
4. Open `http://<server-ip>:8690` in a browser. Go to **Settings** and press **Test MusicBrainz** and **Test DroppedNeedle**.

Your lists, plans, progress and logs are kept in the `./dn-requester` folder next to the compose file. Updating the container keeps them:

```sh
docker compose pull && docker compose up -d
```

To build the image yourself instead of pulling it, replace the `image:` line with `build: .` and run `docker compose up -d --build` in a copy of this repository.

> [!WARNING]
> The page can start downloads on your server, so don't expose it to the internet. If other people use your network, set `APP_PASSWORD` in the compose file to protect the page.

## Run it without Docker

You need Python 3.8 or newer. No extra packages are needed. Check with `python3 --version`.

```sh
python3 app.py
```

Then open `http://127.0.0.1:8690`. To reach it from other devices on your network, use `python3 app.py --host 0.0.0.0` and open `http://<this-machine's-IP>:8690`. Fill in the **Settings** page, or set the same environment variables as in the compose file. Data is kept in a `data` folder next to `app.py`, and `--data /some/folder` changes it.

For long runs on a server, keep it going after you log out with `tmux`, `screen` or a systemd service.

## Settings

Every setting can be set in three places. Later ones win:

1. the built-in default;
2. the **Settings** page (saved to `settings.ini` in the data folder);
3. **environment variables**, e.g. in `docker-compose.yml`. These show as read-only on the Settings page.

| Environment variable | Default | Meaning |
| --- | --- | --- |
| `DN_URL` | — | DroppedNeedle address with port, e.g. `http://192.168.1.50:8688` |
| `DN_USERNAME` | — | DroppedNeedle username |
| `DN_API` | `auto` | Which DroppedNeedle API to use: `auto` (detect), `v1` (DroppedNeedle 2) or `v3` (DroppedNeedle 3). Leave it on `auto` |
| `DN_PASSWORD` | — | Optional. Without it, you type the password when you press Start. It's never saved to a file |
| `MB_URL` | `https://musicbrainz.org/ws/2` | MusicBrainz server, or your own mirror, e.g. `http://192.168.1.60:5000/ws/2` |
| `MB_DELAY_SECONDS` | `1.1` | Pause between lookups. Minimum 1.0 for musicbrainz.org |
| `MB_USER_AGENT` | — | Your email or website (required for musicbrainz.org) |
| `BATCH_SIZE` | `3` | Songs per batch |
| `ACTIVE_LIMIT` | `0` | The next batch starts when DroppedNeedle has this many active requests or fewer. `0` = wait until every download has finished |
| `COOLDOWN_SECONDS` | `240` | Then wait this long before the next batch |
| `MAX_WAIT_MINUTES` | `240` | Stop if downloads are still busy after this long |
| `STUCK_AFTER_MINUTES` | `60` | Stop waiting for a download that hasn't changed for this long (`0` = never). See [How it stays safe](#how-it-stays-safe) |
| `PAUSE_BETWEEN_SONGS` | `3` | Seconds between songs inside one batch |
| `REQUEST_TIMEOUT_SECONDS` | `300` | How long to wait for DroppedNeedle to answer one request |
| `LIBRARY_CHECK` | `off` | Leave out songs already in your library: `off`, `droppedneedle` or `csv`. See [Library check](#library-check) |
| `LIBRARY_CSV` | `library.csv` in the data folder | The library list file for `csv` mode |
| `APP_PASSWORD` | — | Optional password for the web page (any username) |
| `AUTO_RESUME` | `true` | If the app restarts while sending, carry on. Needs `DN_PASSWORD` |
| `APP_PORT` | `8690` | Port for the web page |
| `DATA_DIR` | `/data` (Docker), `./data` | Where lists, plans and logs are kept |

**How fast should it go?** The defaults are gentle, for a small or busy server: 3 songs, wait until all downloads finish, then 4 minutes. Some starting points:

| Server | `BATCH_SIZE` | `ACTIVE_LIMIT` | `COOLDOWN_SECONDS` |
| --- | --- | --- | --- |
| Small or busy (default) | 3 | 0 | 240 |
| Average | 5 | 2 | 120 |
| Strong, fast connection | 10 | 5 | 30 |

## Using the page

**1. Add songs.** Choose a file. A CSV with artist and title columns becomes a song list straight away. For a Spotify data export, tick the playlists you want, name the list, and press **Make song list**.

**2. Match.** Press **Match** next to a list. You'll see a progress bar and a log. Expect about 1 to 2 seconds per song on musicbrainz.org, so 500 songs take roughly 10 to 20 minutes. When it finishes, the list shows its plan, and unsure songs get a `_review` list:

- Press **Review unsure**. Each row shows the best guess with a link to musicbrainz.org.
- Press **use guess** when it's right, or paste the correct MusicBrainz recording ID or link. Leave a row empty to search again, or tick **Drop**.
- Press **Save and match**. This makes a second plan from the songs you fixed.

**3. Send.** Click a plan to see its counts. Enter the password (unless `DN_PASSWORD` is set), leave **Keep going** ticked, and press **Start**.
- **Stop** finishes the song being sent, then stops.
- **Start** later carries on where it left off.
- **Check pending songs** sorts out any song whose answer was lost (see below).
- **Download log** gives the full record.
- **Remove plan** takes a plan off the page. A plan that never sent anything is deleted. One that has sent songs is moved, with its progress and log, to `plans/removed/` in the data folder, so the record is kept. You can't remove a plan while it's sending.

**Removing a song list.** Press **Remove** next to it on the Match page. Its plan, if it has one, stays on the Send page until you remove that too.

## Song list format

A CSV with a header row. Commas, semicolons or tabs all work. Header names aren't case-sensitive.

| Column | Needed? | Example | Notes |
| --- | --- | --- | --- |
| `artist` | yes | `Blur` | Also accepted: `Artist Name` |
| `title` | yes | `Song 2` | Also accepted: `Song`, `Song Name`, `Track` |
| `length` | no | `2:02` or `122` | Helps pick the right version (not a live or extended cut) |
| `album` | no | `Blur` | Only shown in the review list as a hint |
| `mbid` | no | `a1b2…` | A MusicBrainz recording ID. That exact recording is used, with no search |

See `example_songs.csv`.

## Getting a Spotify export

**Spotify's data export** covers every playlist plus Liked Songs:

1. On spotify.com, open **Account**, then **Privacy** (sometimes "Security and privacy"), then **Download your data**.
2. Tick **Account data** and request it. Spotify emails you a link, usually within a few days.
3. Unzip it and upload `Playlist1.json` (more playlists continue in `Playlist2.json` and so on) or `YourLibrary.json` (Liked Songs).

This export has no song lengths, so expect a few more songs in the review list.

**Exportify** covers one playlist at a time and includes song lengths. It's a free, open-source web tool: log in with Spotify, click **Export** next to a playlist, and upload the CSV.

For both, podcast episodes and local files are left out, and a song that appears more than once is added once. When a song has several artists, only the first (main) artist is kept, because that gives the best MusicBrainz matches.

## Library check

DroppedNeedle's request history only knows songs that were requested through DroppedNeedle. Songs you already had in your music folder aren't in it. Turn on the library check to leave those out too.

| `LIBRARY_CHECK` | What it does |
| --- | --- |
| `off` (default) | No library check |
| `droppedneedle` | Reads DroppedNeedle's library (its scan of your music folder) when you match and again when you send. Matching then needs the DroppedNeedle password |
| `csv` | Uses a library list CSV. Make it with **Export from DroppedNeedle** on the Match page, or upload your own |

The library is read once per match or send run, not once per song, so it stays light even for a big library.

A song counts as **already in your library** when its MusicBrainz recording ID is in the library, or the library has a track with the same artist and title. "feat." credits and labels like "Remastered", "Radio Edit" or "Single Version" are ignored. Live, remix and acoustic versions count as different songs.

A song whose title is in the library **by a different artist** may be a cover or a different song with the same name. It goes to the review list. If you want it, press **Use guess** and match again: an ID you choose yourself is only checked against the library's IDs.

A library list CSV needs `artist` and `title` columns; `length`, `album` and a recording ID column (`mbid` or `musicbrainz_recording_id`) are optional. An exiftool export of your music folder (`SourceFile`, `Artist`, `Title`) works too.

Many files in a library have no MusicBrainz recording ID in their tags, so artist and title matching does most of the work.

## How it stays safe

- Before each batch it reads DroppedNeedle's request history and **skips songs already requested**, by you or anyone else.
- With the [library check](#library-check) on, it also **skips songs already in your library**.
- While waiting for downloads, it **doesn't wait for requests that need a person**: a request whose status mentions approval, review or held, or one that hasn't changed for `STUCK_AFTER_MINUTES`. Otherwise one song held for review in DroppedNeedle would stop every later batch. The log names each one (`NOT WAITING for …`) so you can approve or reject it in DroppedNeedle. Set `STUCK_AFTER_MINUTES` to `0` to always wait.
- It marks each song **pending** before sending it, and clears the mark when DroppedNeedle answers. If the answer gets lost (a timeout or server error), it stops. The next start (or **Check pending songs**) checks those songs against the server: if the server has the song it's marked done, otherwise it's sent again.
- If DroppedNeedle **refuses** a song (an HTTP 4xx answer), the song is recorded as rejected and sending moves on. Three refusals in a row stop it, because that usually means a setting is wrong.
- The password is kept in memory only, so it can log in again if the session expires during a long run. It's never written to a file or a log.
- MusicBrainz lookups are paced to their rules (about 1 per second on musicbrainz.org).
- Don't edit a plan after you've started sending it. The app notices and refuses. To add songs, make a new list.

## Command-line scripts

Everything the page does is also available as scripts, which use the same settings and files.

```sh
cp settings.example.ini settings.ini        # then edit it (or set the environment variables)

# Spotify export -> song list
python3 playlist_to_csv.py Playlist1.json --list
python3 playlist_to_csv.py Playlist1.json --playlist "Workout Mix" -o workout.csv
python3 playlist_to_csv.py YourLibrary.json -o liked_songs.csv
python3 playlist_to_csv.py "Workout Mix.csv" -o workout.csv           # Exportify

# song list -> plan (+ workout_review.csv and workout_matches.csv)
python3 csv_to_plan.py workout.csv
python3 csv_to_plan.py workout_review.csv                            # after filling in mbid

# library check: export DroppedNeedle's library, then leave out what you have
python3 library.py export library.csv                                # read-only on the server
python3 csv_to_plan.py workout.csv --library-csv library.csv

# plan -> DroppedNeedle
python3 dn_request.py workout_plan.json                              # preview, sends nothing
python3 dn_request.py workout_plan.json --start                      # one batch
python3 dn_request.py workout_plan.json --start --loop               # until done
python3 dn_request.py workout_plan.json --start --loop --batch-size 10 --active-limit 5 --cooldown 30
python3 dn_request.py workout_plan.json --status                     # progress, no login
python3 dn_request.py workout_plan.json --resolve-pending
```

`dn_request.py` keeps `workout_plan_state.json`, `workout_plan_log.jsonl` and `workout_plan_backups/` next to the plan. Press Ctrl+C to stop, ideally while it says "Waiting".

| File | What it does |
| --- | --- |
| `app.py` | The web page |
| `playlist_to_csv.py` | Spotify export → song list |
| `csv_to_plan.py` | Song list → MusicBrainz → plan and review list |
| `dn_request.py` | Plan → DroppedNeedle, in batches |
| `library.py` | Library check, and export of DroppedNeedle's library to a CSV |
| `dn_config.py` | Shared settings (defaults, settings.ini, environment variables) |
| `web/index.html` | The page's interface |
| `Dockerfile`, `docker-compose.yml` | Container |

## Problems

| Message | What to do |
| --- | --- |
| `Please set DN_URL …` (or another setting) | Set it in `docker-compose.yml` or on the Settings page |
| `Cannot reach DroppedNeedle` | Check the address. In Docker, use the server's IP, not localhost. Check the address opens in a browser |
| `Login failed (HTTP 401)` | Wrong username or password |
| `musicbrainz.org asks for a contact address` | Set `MB_USER_AGENT` to your email or website |
| `DroppedNeedle has N active request(s)` | Downloads are still running. Wait, or tick **Keep going** (`--loop`), which waits automatically |
| `no clear answer from the server` | Check DroppedNeedle is running, then press Start again. Pending songs are checked first |
| `the server rejected 3 songs in a row` | Look at `error_detail` in the log, and at DroppedNeedle's own settings and logs |
| `Active requests did not drop … within … minutes` | A download is stuck. Check DroppedNeedle, then start again |
| `The plan file changed after this plan was started` | Make a new list or plan instead of editing a started one |
| Permission errors in the container log | The data folder belongs to another user. Set `user: "UID:GID"` in the compose file (run `id` to see yours) |

## License

MIT. See the LICENSE file.
