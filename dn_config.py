"""Settings for the DroppedNeedle requester.

Every setting can come from three places. Later ones win:
  1. the built-in default;
  2. settings.ini (optional);
  3. an environment variable (for example in docker-compose.yml).

The DroppedNeedle password is never read from or written to settings.ini.
It can come from the DN_PASSWORD environment variable (optional), or it is
typed in when sending starts.
"""

import configparser
import os
from pathlib import Path

DEFAULT_USER_AGENT = "DroppedNeedleRequester/1.0"

# key, ini section, ini name, environment variable, type, default, minimum, label
FIELDS = [
    ("dn_url", "droppedneedle", "url", "DN_URL", str, "", None,
     "DroppedNeedle address (with port)"),
    ("dn_username", "droppedneedle", "username", "DN_USERNAME", str, "", None,
     "DroppedNeedle username"),
    ("dn_api", "droppedneedle", "api", "DN_API", str, "auto", None,
     "DroppedNeedle API: auto, v1 (DroppedNeedle 2) or v3 (DroppedNeedle 3)"),
    ("mb_url", "musicbrainz", "url", "MB_URL", str, "https://musicbrainz.org/ws/2", None,
     "MusicBrainz address"),
    ("mb_delay", "musicbrainz", "delay_seconds", "MB_DELAY_SECONDS", float, 1.1, 0.0,
     "Seconds between MusicBrainz lookups"),
    ("mb_user_agent", "musicbrainz", "user_agent", "MB_USER_AGENT", str, "", None,
     "Contact for MusicBrainz (email or website)"),
    ("batch_size", "requester", "batch_size", "BATCH_SIZE", int, 3, 1,
     "Songs per batch"),
    ("active_limit", "requester", "active_limit", "ACTIVE_LIMIT", int, 0, 0,
     "Start the next batch when active requests are at or below"),
    ("cooldown", "requester", "cooldown_seconds", "COOLDOWN_SECONDS", int, 240, 0,
     "Seconds to wait before the next batch"),
    ("max_wait_minutes", "requester", "max_wait_minutes", "MAX_WAIT_MINUTES", int, 240, 1,
     "Stop if downloads are still busy after (minutes)"),
    ("stuck_after_minutes", "requester", "stuck_after_minutes", "STUCK_AFTER_MINUTES", int, 60, 0,
     "Stop waiting for a download with no change after (minutes, 0 = never)"),
    ("request_timeout", "requester", "request_timeout_seconds", "REQUEST_TIMEOUT_SECONDS", int, 300, 10,
     "Seconds to wait for DroppedNeedle to answer one request"),
    ("pause_between_songs", "requester", "pause_between_songs", "PAUSE_BETWEEN_SONGS", float, 3.0, 0.0,
     "Seconds between songs inside a batch"),
    ("library_check", "library", "check", "LIBRARY_CHECK", str, "off", None,
     "Skip songs already in your library: off, droppedneedle or csv"),
    ("library_csv", "library", "csv", "LIBRARY_CSV", str, "", None,
     "Library list CSV (empty: library.csv next to settings.ini)"),
]
MAX_BATCH_SIZE = 100
LIBRARY_MODES = ("off", "droppedneedle", "csv")
API_CHOICES = ("auto", "v1", "v3")


class Settings:
    def __init__(self, path):
        self.path = Path(path) if path else None
        self.values = {}
        self.sources = {}
        self.load()

    def load(self):
        config = configparser.ConfigParser()
        file_ok = self.path is not None and self.path.is_file()
        if file_ok:
            config.read(self.path, encoding="utf-8")
        for key, section, name, env, kind, default, minimum, _label in FIELDS:
            value, source = default, "default"
            if file_ok and config.has_option(section, name):
                raw = config.get(section, name).strip()
                if raw != "":
                    value, source = self._convert(kind, raw, "settings.ini [" + section + "] " + name), "file"
            raw_env = os.environ.get(env)
            if raw_env is not None and raw_env.strip() != "":
                value, source = self._convert(kind, raw_env.strip(), "environment variable " + env), "env"
            if minimum is not None and value < minimum:
                raise ValueError(env + " / " + name + " must be at least " + str(minimum))
            if kind is str:
                value = value.strip()
                if key.endswith("_url"):
                    value = value.rstrip("/")
            self.values[key] = value
            self.sources[key] = source
        self.values["dn_api"] = self.values["dn_api"].lower() or "auto"
        if self.values["dn_api"] not in API_CHOICES:
            raise ValueError("DN_API / droppedneedle api must be one of: " + ", ".join(API_CHOICES))
        self.values["library_check"] = self.values["library_check"].lower()
        if self.values["library_check"] not in LIBRARY_MODES:
            raise ValueError("LIBRARY_CHECK / library check must be one of: " + ", ".join(LIBRARY_MODES))
        if self.values["batch_size"] > MAX_BATCH_SIZE:
            raise ValueError("BATCH_SIZE / batch_size must be at most " + str(MAX_BATCH_SIZE))
        if "musicbrainz.org" in self.values["mb_url"] and self.values["mb_delay"] < 1.0:
            self.values["mb_delay"] = 1.1  # musicbrainz.org allows about 1 request per second

    @staticmethod
    def _convert(kind, raw, where):
        try:
            return kind(raw)
        except ValueError:
            raise ValueError(where + " is not a valid " + kind.__name__ + ": " + raw)

    def __getitem__(self, key):
        return self.values[key]

    @property
    def library_csv_path(self):
        value = self.values["library_csv"]
        base = self.path.parent if self.path else Path.cwd()
        return (base / value) if value else (base / "library.csv")

    @property
    def password_from_env(self):
        return os.environ.get("DN_PASSWORD") or None

    @property
    def user_agent(self):
        agent = self.values["mb_user_agent"]
        if not agent:
            return DEFAULT_USER_AGENT
        if agent.startswith(DEFAULT_USER_AGENT) or "(" in agent:
            return agent
        return DEFAULT_USER_AGENT + " ( " + agent + " )"

    def _placeholder(self, key):
        value = self.values[key]
        return not value or "YOUR" in value.upper() or "example.com" in value

    def _where(self, key):
        for k, section, name, env, *_rest in FIELDS:
            if k == key:
                return env + " (or " + name + " in the [" + section + "] section of settings.ini)"
        return key

    def require_droppedneedle(self):
        for key in ("dn_url", "dn_username"):
            if self._placeholder(key):
                raise ValueError("Please set " + self._where(key) + ".")
        if not self.values["dn_url"].startswith(("http://", "https://")):
            raise ValueError("The DroppedNeedle address must start with http:// or https://")

    def require_musicbrainz(self):
        if self._placeholder("mb_url"):
            raise ValueError("Please set " + self._where("mb_url") + ".")
        if "musicbrainz.org" in self.values["mb_url"] and self._placeholder("mb_user_agent"):
            raise ValueError(
                "musicbrainz.org asks for a contact address. Please set "
                + self._where("mb_user_agent") + " to your email or website."
            )

    def describe(self):
        """For the web page: every field with its value, source and env name."""
        rows = []
        for key, section, name, env, kind, default, minimum, label in FIELDS:
            rows.append({
                "key": key, "label": label, "env": env, "ini": section + "." + name,
                "value": self.values[key], "source": self.sources[key],
                "type": kind.__name__, "default": default, "minimum": minimum,
            })
        return rows

    def save(self, updates):
        """Write the given fields to settings.ini. Fields set by the environment are skipped."""
        if self.path is None:
            raise ValueError("No settings file path is set")
        config = configparser.ConfigParser()
        if self.path.is_file():
            config.read(self.path, encoding="utf-8")
        for key, section, name, env, kind, default, minimum, _label in FIELDS:
            if key not in updates or self.sources.get(key) == "env":
                continue
            raw = str(updates[key]).strip()
            if raw == "":
                if config.has_option(section, name):
                    config.remove_option(section, name)
                continue
            value = self._convert(kind, raw, name)
            if minimum is not None and value < minimum:
                raise ValueError(name + " must be at least " + str(minimum))
            if key == "library_check" and raw.lower() not in LIBRARY_MODES:
                raise ValueError("Library check must be one of: " + ", ".join(LIBRARY_MODES))
            if key == "dn_api" and raw.lower() not in API_CHOICES:
                raise ValueError("DroppedNeedle API must be one of: " + ", ".join(API_CHOICES))
            if not config.has_section(section):
                config.add_section(section)
            config.set(section, name, raw)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        temporary = self.path.with_name(self.path.name + ".tmp")
        with temporary.open("w", encoding="utf-8") as handle:
            handle.write("# Saved by the Unofficial DroppedNeedle Requester web page.\n"
                         "# Environment variables (docker-compose.yml) override these values.\n"
                         "# The password is never stored here.\n\n")
            config.write(handle)
        os.replace(temporary, self.path)
        self.load()


def load(path):
    return Settings(path)
