#!/usr/bin/env python3
"""Kids' bedroom TVs show the morning board.

On a board day, at the board's alarm time, turn on the two bedroom Vizio TVs
and cast the morning board. At on-the-road time, power each one off once.

Times come from schedule.json, then from ~/.config/kids-tv/times.json when that
file exists. Both are read fresh on every run. Nothing is hard-coded.
resolved_day_times() is the only place that turns a date into an alarm and a
leaveBy. is_run_day() decides whether today is a run day: schedule.json has the
weekday on, the calendar run-days file says run for that date, and the date is
not in kids-tv-skip.json. Monday through Friday are on in schedule.json, so the
calendar can add or cancel any of those. Saturday and Sunday stay off there.
The run-days file sets run = kids_home AND not no_school, from the private
calendar (see the run-days routine). No run day means nothing runs. If the
run-days file is missing, unreadable, stale or lacks the date, nothing runs
and one ERROR is logged for the day. A times file that exists but will not
parse or fails validation does not start the morning: no TV comes on, tomorrow's
Sonos alarms are turned off, and one alert is logged. A TV that already came on
still powers off at the leaveBy saved then, or at schedule.json's leaveBy.
A missing times file uses schedule.json. See README,
"Calendar run days" and "Local times".

    kids-tv.py plan [--date YYYY-MM-DD] [--json]   print the times, touch no TV
    kids-tv.py tick                                what launchd runs every minute
    kids-tv.py on|cast|off|status [--tv NAME]      one manual action, [--dry-run]
    kids-tv.py info|stop|castcheck [--tv NAME]     read, stop, or cast-then-check-then-stop the cast
    kids-tv.py netcheck [--settle SECONDS]         open each TV and Sonos port once; alert on a block
    kids-tv.py alerts [--json] [--all] [--ack ID ... | --ack-all]   the alerts not yet acknowledged
    kids-tv.py times show                          print resolved times for the next 7 days
    kids-tv.py times set friday --alarm 06:30 --leave 07:40
    kids-tv.py times set 2026-11-13 --alarm 07:00 --leave 08:10
    kids-tv.py healthcheck [--slot SLOT]           read-only check; sends nothing to a TV or speaker

healthcheck decides the morning from resolved_day_times(schedule, day): the on
check is due a few minutes after alarm, the off check at leaveBy plus
OFF_GRACE, each once a day. A times file that exists but will not parse is not
a run day (the alert is already sent); it is not a failure on later runs. The
evening check is the 8:45 PM run (--slot evening). It reads logs and state
only. It never sends a command to a TV or a speaker. Every run also GETs
http://127.0.0.1:8780/schedule.json. A miss is a failure on the same status
file and webhook, including a 5-minute tick when no TV slot is due.

tick sends nothing to a TV outside the window: one power-on and cast per TV
after alarm, one power-off per TV after on-the-road. Each is recorded in a
state file, so a reboot or a second tick never repeats it. It reads a TV's
power state only for the 90 s after a power-off, to check the off stuck, so a
kid who switches away is left alone. A first failed power-on, or an off that
does not stick, is written to the alert file at once (see write_alert).

Only one kids-tv.py command acts on a TV at a time (a lock file per TV,
kids-tv-<key>.lock beside the state file): tick skips a locked TV for that
tick, and a manual command waits up to 120 s, then gives up with exit 1.

With a "sonos" block in the local config, tick also keeps the two kids' rooms'
Sonos alarms in step with the next run day (each evening from 20:30) and, on a
run day, watches each room from 1 minute before alarm to 2 minutes after it
and, if it never played, sends Play once and alerts. See the Sonos section below.

Which env file belongs to which TV is local to the mini, in
~/.config/kids-tv/config.json ("tvs", and optionally "run_days_path" and
"sonos"; each TV may also have an "mdns_name"); the repo only knows the
neutral keys boys-room and girls-room. Alarm and leaveBy overrides live in
~/.config/kids-tv/times.json, created only by `times set`, never by tick.
Tokens come from
~/.config/vizio/<env file> and are used only inside this script. They are
never printed, logged, or put on a command line.
Python 3.9 standard library only. Casting speaks the Cast protocol itself (see the
Cast section), inside this process; the catt binary is used only when asked for
with KIDS_TV_CATT or --catt.
"""

from __future__ import annotations

import argparse
import contextlib
import datetime as dt
import errno
import fcntl
import hashlib
import http.client
import ipaddress
import json
import os
import plistlib
import re
import select
import socket
import ssl
import stat
import struct
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from pathlib import Path
from typing import Callable, Dict, List, Optional
from xml.sax.saxutils import escape
from zoneinfo import ZoneInfo

ROOT = Path(__file__).resolve().parents[1]
HOME = Path.home()

BOARD_URL = "https://davidcasas82.github.io/morning-board/"
# The address _cast_once sends. tick and a manual cast set this to board_url()
# for the day, then put the previous value back.
cast_board_url = BOARD_URL
# times set refuses an alarm or leaveBy outside these, inclusive.
ALARM_WINDOW = (dt.time(5, 0), dt.time(9, 0))
LEAVE_WINDOW = (dt.time(6, 0), dt.time(10, 0))
DAY_KEYS = ("monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday")
# name -> (env file, key prefix). The files hold <PREFIX>IP and <PREFIX>TOKEN.
# These are the defaults; the mini's local config (default_config_path) can map a
# key to a different env file and prefix, so no real name is committed.
TVS = {
    "boys-room": ("boys-room.env", "VIZIO_BOYS_ROOM_"),
    "girls-room": ("girls-room.env", "VIZIO_GIRLS_ROOM_"),
}
DEFAULT_TZ = "America/Los_Angeles"
VIZIO_PORT = 7345
# SmartCast power keys: codeset 11, code 1 = power on, code 0 = power off.
POWER_CODES = {"on": 1, "off": 0}

RUN_DAYS_MAX_AGE = dt.timedelta(days=5)  # an older run-days file is stale: nothing runs
RUN_DAYS_MAX_FUTURE = dt.timedelta(days=1)  # a generated_at further ahead than this is not believed
RUN_DAYS_DEFAULT = HOME / ".config" / "kids-tv" / "run-days.json"
run_days_path_from_config: Optional[str] = None  # set from the local config by apply_local_config

MAX_ATTEMPTS = 4  # per TV, per step, per day
ON_GRACE = dt.timedelta(minutes=15)  # a power-on this long or longer after alarm is skipped
OFF_GRACE = dt.timedelta(minutes=20)  # a power-off this long or longer after on-the-road is skipped
# The on check is due this long after alarm. Power-on retries run for about
# four minutes and cast retries until about seven, so the check waits until
# both have finished. Not a clock time; the day's alarm comes from resolved_day_times.
ON_CHECK_AFTER = dt.timedelta(minutes=10)
CAST_SETTLE_SECONDS = 4
CAST_TRIES = 6
CAST_RETRY_SECONDS = 3
STOP_WAIT_SECONDS = 15  # after quitting the cast app, wait this long at most for the receiver to go idle
OFF_CHECKS = (5, 30, 60, 90)  # seconds after a power-off at which the power state is read
OFF_SENDS = 3  # power-offs per off step, at most
BACKDROP_APP_ID = "E8C28D3C"  # the Chromecast's idle (ambient) screen
ALERT_KEEP = 60  # newest alert entries kept in the alert file
ON_RESTART_WINDOW = dt.timedelta(minutes=4)  # an unreachable TV may be restarting: keep retrying the on this long
MDNS_SERVICE = "_viziocast._tcp"
MDNS_SECONDS = 4
CAST_INFO_PORT = 8008
TV_MDNS: Dict[str, str] = {}  # TV key -> advertised mDNS name, from the local config only

IPV4 = re.compile(r"\b(?:\d{1,3}\.){3}\d{1,3}\b")
MAC = re.compile(r"(?<![0-9A-Fa-f:-])(?:[0-9A-Fa-f]{2}([:-]))(?:[0-9A-Fa-f]{2}\1){4}[0-9A-Fa-f]{2}(?![0-9A-Fa-f:-])")
SONOS_UID = re.compile(r"\bRINCON_[0-9A-Fa-f]{12}")  # a Sonos player ID carries its MAC
IPV6_CANDIDATE = re.compile(r"(?<![\w:.])[0-9A-Fa-f:.]*:[0-9A-Fa-f:.]*:[0-9A-Fa-f:.]*(?:%\w+)?(?![\w:])")


def redact_ips(text: str) -> str:
    """Addresses out of logged text: IPv4, IPv6, and MAC addresses (also inside a Sonos RINCON_ ID)."""
    text = SONOS_UID.sub("RINCON_<mac>", MAC.sub("<mac>", text))
    return IPV4.sub("<ip>", IPV6_CANDIDATE.sub(_ipv6_or_same, text))


def _ipv6_or_same(match) -> str:
    """Redact a real IPv6 address, short forms like fe80::1 included; leave times like 06:00:00."""
    text = match.group(0)
    core = text.rstrip(".")  # a full stop after an address is not part of it
    try:
        ipaddress.IPv6Address(core.split("%")[0])
    except ValueError:
        return text
    return "<ip>" + text[len(core):]


def describe_error(exc: BaseException) -> str:
    """Name an error with its reason, for example "URLError(OSError): [Errno 65] No route to host".

    A URLError is named with the error it wraps. errno and strerror are shown
    when present. Callers scrub the result before logging it.
    """
    if isinstance(exc, subprocess.TimeoutExpired):
        return "TimeoutExpired: no answer in %g s" % exc.timeout
    name = exc.__class__.__name__
    if isinstance(exc, urllib.error.HTTPError):
        return "%s: HTTP %s %s" % (name, exc.code, exc.reason)
    reason = exc
    if isinstance(exc, urllib.error.URLError):
        if not isinstance(exc.reason, BaseException):
            return "%s: %s" % (name, exc.reason)
        reason = exc.reason
        name = "%s(%s)" % (name, reason.__class__.__name__)
    if isinstance(reason, OSError) and reason.errno is not None:
        detail = "[Errno %s] %s" % (reason.errno, reason.strerror or os.strerror(reason.errno))
    else:
        detail = str(reason)
    return ("%s: %s" % (name, detail[:200])) if detail else name


def is_unreachable(exc: BaseException) -> bool:
    """Refused, timed out or no route, as opposed to an answer the TV gave."""
    if isinstance(exc, urllib.error.HTTPError):
        return False
    if isinstance(exc, urllib.error.URLError):
        exc = exc.reason if isinstance(exc.reason, BaseException) else ConnectionError()
    return isinstance(exc, OSError) and not isinstance(exc, ssl.SSLError)


def output_tail(done) -> str:
    """The last line catt printed, stderr first, with any IP redacted."""
    lines = (done.stderr or done.stdout or "").strip().splitlines()
    return redact_ips(lines[-1][:200]) if lines else ""


class ScheduleError(Exception):
    pass


class TvError(Exception):
    pass


class TvUnreachable(TvError):
    """No answer at all (refused, timed out, no route): the TV may be restarting."""


class StateError(Exception):
    pass


class RunDaysError(ScheduleError):
    """The calendar run-days file cannot be trusted. Nothing runs that day."""


class TimesError(ScheduleError):
    """The times file exists but cannot be trusted. Nothing runs that day."""


# ---------------------------------------------------------------- schedule


def default_schedule_path() -> Path:
    return Path(os.environ.get("KIDS_TV_SCHEDULE", ROOT / "schedule.json"))


def load_schedule(path) -> dict:
    path = Path(path)
    try:
        text = path.read_text(encoding="utf-8")
    except OSError as exc:
        raise ScheduleError("cannot read schedule file: " + exc.__class__.__name__)
    try:
        data = json.loads(text)
    except ValueError:
        raise ScheduleError("schedule file is not valid JSON")
    if not isinstance(data, dict) or not isinstance(data.get("days"), dict):
        raise ScheduleError("schedule file has no days object")
    return data


def parse_hm(value, what: str) -> dt.time:
    if not isinstance(value, str) or not re.fullmatch(r"([01]\d|2[0-3]):[0-5]\d", value):
        raise ScheduleError(what + " is not HH:MM")
    return dt.time(int(value[:2]), int(value[3:]))


def default_config_path() -> Path:
    return Path(os.environ.get("KIDS_TV_CONFIG", HOME / ".config" / "kids-tv" / "config.json"))


def load_local_config(path) -> dict:
    """The mini-local config: {"tvs": {"<key>": {"env_file": ..., "prefix": ...}}}.

    Missing means defaults. It holds no tokens, only which env file is which TV.
    """
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}
    except (OSError, ValueError):
        raise ScheduleError("local config is unreadable or not valid JSON")
    if not isinstance(data, dict):
        raise ScheduleError("local config is not an object")
    return data


def apply_local_config(config: dict) -> None:
    global run_days_path_from_config
    path = config.get("run_days_path")
    if path is not None and (not isinstance(path, str) or not path.strip()):
        raise ScheduleError("local config run_days_path is not a path")
    run_days_path_from_config = path
    apply_sonos_config(config.get("sonos"))
    tvs = config.get("tvs", {})
    if not isinstance(tvs, dict):
        raise ScheduleError("local config tvs is not an object")
    TV_MDNS.clear()
    for key, spec in tvs.items():
        if key not in TVS:
            raise ScheduleError("local config names an unknown TV key")
        mdns_name = spec.get("mdns_name") if isinstance(spec, dict) else None
        if mdns_name is not None:
            if not isinstance(mdns_name, str) or not mdns_name.strip():
                raise ScheduleError("local config has a bad mdns_name for " + key)
            TV_MDNS[key] = mdns_name
        if (not isinstance(spec, dict) or not isinstance(spec.get("env_file"), str)
                or not isinstance(spec.get("prefix"), str)
                or not re.fullmatch(r"[A-Za-z0-9._-]+", spec["env_file"])
                or not re.fullmatch(r"[A-Z0-9_]+", spec["prefix"])):
            raise ScheduleError("local config has a bad TV entry for " + key)
        TVS[key] = (spec["env_file"], spec["prefix"])


def default_skip_path() -> Path:
    return Path(os.environ.get("KIDS_TV_SKIP", ROOT / "kids-tv-skip.json"))


def load_skip_dates(path) -> set:
    """Dates the TVs stay off, from {"skipDates": ["YYYY-MM-DD", ...]}.

    A missing file means no skips. A file that is unreadable or malformed
    raises ScheduleError: the run is logged as an error and nothing runs that
    day, because the TVs staying off is the safe direction.
    """
    path = Path(path)
    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return set()
    except OSError:
        raise ScheduleError("cannot read skip file")
    try:
        data = json.loads(text)
    except ValueError:
        raise ScheduleError("skip file is not valid JSON, so nothing runs")
    dates = data.get("skipDates") if isinstance(data, dict) else None
    if not isinstance(dates, list):
        raise ScheduleError("skip file has no skipDates list, so nothing runs")
    out = set()
    for item in dates:
        try:
            if not isinstance(item, str) or not re.fullmatch(r"\d{4}-\d{2}-\d{2}", item):
                raise ValueError
            out.add(dt.date.fromisoformat(item))
        except ValueError:
            raise ScheduleError("skip file has a date that is not YYYY-MM-DD, so nothing runs")
    return out


def default_run_days_path() -> Path:
    """KIDS_TV_RUN_DAYS, else run_days_path in the local config, else the default."""
    chosen = os.environ.get("KIDS_TV_RUN_DAYS") or run_days_path_from_config or RUN_DAYS_DEFAULT
    return Path(chosen).expanduser()


def default_times_path() -> Path:
    """KIDS_TV_TIMES, else ~/.config/kids-tv/times.json. Missing means no overrides."""
    chosen = os.environ.get("KIDS_TV_TIMES") or (HOME / ".config" / "kids-tv" / "times.json")
    return Path(chosen).expanduser()


def clock() -> dt.datetime:
    return dt.datetime.now(dt.timezone.utc)


def parse_generated_at(value, now: dt.datetime) -> dt.datetime:
    if not isinstance(value, str):
        raise RunDaysError("run-days file has no generated_at timestamp, so nothing runs")
    text = value.strip()
    if text.endswith(("Z", "z")):
        text = text[:-1] + "+00:00"
    # Python 3.9's fromisoformat only takes 3 or 6 fractional digits.
    text = re.sub(r"\.(\d+)", lambda m: "." + (m.group(1) + "000000")[:6], text, count=1)
    try:
        stamp = dt.datetime.fromisoformat(text)
    except ValueError:
        raise RunDaysError("run-days generated_at is not an ISO 8601 time, so nothing runs")
    if stamp.tzinfo is None:  # no zone given: read it in the schedule's zone
        stamp = stamp.replace(tzinfo=now.tzinfo or dt.timezone.utc)
    return stamp


def run_day_says_run(path, day: dt.date, now: dt.datetime) -> bool:
    """What the calendar run-days file says about one date.

    Returns True only for a literal true. A literal false is a normal "no" and
    is not an error. Anything that cannot be trusted raises RunDaysError, so
    the caller does nothing that day and logs one error: the file is missing or
    unreadable, is not the expected JSON, has no entry for the date, has a
    non-boolean run, or was generated more than 5 days ago (or more than a day
    in the future, or at an unreadable time). The free-text "why" is never read.
    """
    path = Path(path)
    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        raise RunDaysError("run-days file is missing, so nothing runs")
    except OSError:
        raise RunDaysError("run-days file is unreadable, so nothing runs")
    try:
        data = json.loads(text)
    except ValueError:
        raise RunDaysError("run-days file is not valid JSON, so nothing runs")
    if not isinstance(data, dict) or not isinstance(data.get("days"), dict):
        raise RunDaysError("run-days file has no days object, so nothing runs")
    age = now - parse_generated_at(data.get("generated_at"), now)
    if age > RUN_DAYS_MAX_AGE:
        raise RunDaysError("run-days file is stale (generated %d days ago), so nothing runs" % age.days)
    if age < -RUN_DAYS_MAX_FUTURE:
        raise RunDaysError("run-days generated_at is in the future, so nothing runs")
    entry = data["days"].get(day.isoformat())
    if entry is None:
        raise RunDaysError("run-days file has no entry for %s, so nothing runs" % day.isoformat())
    if not isinstance(entry, dict) or not isinstance(entry.get("run"), bool):
        raise RunDaysError("run-days entry for %s has no true/false run, so nothing runs" % day.isoformat())
    return entry["run"]


def _times_table(raw, label: str, kind: str) -> dict:
    """Validate one map from the times file. Raises ScheduleError on the first bad entry."""
    if not isinstance(raw, dict):
        raise ScheduleError(label + " is not an object")
    out = {}
    for key, entry in raw.items():
        if kind == "weekday":
            if not isinstance(key, str) or key not in DAY_KEYS:
                raise ScheduleError("%s is not a weekday name" % key)
            name = key
        else:
            if not isinstance(key, str) or not re.fullmatch(r"\d{4}-\d{2}-\d{2}", key):
                raise ScheduleError("%s is not YYYY-MM-DD" % key)
            try:
                dt.date.fromisoformat(key)
            except ValueError:
                raise ScheduleError("%s is not a real date" % key)
            name = key
        if not isinstance(entry, dict):
            raise ScheduleError(name + " is not an object")
        on = parse_hm(entry.get("alarm"), name + " alarm")
        off = parse_hm(entry.get("leaveBy"), name + " leaveBy")
        if off <= on:
            raise ScheduleError(name + " leaveBy is not after alarm")
        out[name] = {"alarm": "%02d:%02d" % (on.hour, on.minute), "leaveBy": "%02d:%02d" % (off.hour, off.minute)}
    return out


def load_times_override(path) -> tuple:
    """Return ({"weekdays", "dates"}, None), or ({}, reason) when the file cannot be trusted.

    A missing file is no override, not an error. reason is one sentence ending
    "so nothing runs". The caller alerts once and does not run that day.
    Nothing here raises.
    """
    empty = {"weekdays": {}, "dates": {}}
    path = Path(path)
    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return empty, None
    except OSError:
        return empty, "times override file is unreadable, so nothing runs"
    try:
        data = json.loads(text)
    except ValueError:
        return empty, "times override file is not valid JSON, so nothing runs"
    if not isinstance(data, dict):
        return empty, "times override file is not an object, so nothing runs"
    try:
        weekdays = _times_table(data["weekdays"], "weekdays", "weekday") if "weekdays" in data else {}
        dates = _times_table(data["dates"], "dates", "date") if "dates" in data else {}
    except ScheduleError as exc:
        return empty, "times override file: %s, so nothing runs" % exc
    return {"weekdays": weekdays, "dates": dates}, None


def save_times_override(path, data: dict) -> None:
    """Replace the times file atomically. Creates the parent directory."""
    path = Path(path)
    body = {
        "weekdays": {k: data["weekdays"][k] for k in DAY_KEYS if k in data["weekdays"]},
        "dates": {k: data["dates"][k] for k in sorted(data["dates"])},
    }
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps(body, indent=1) + "\n", encoding="utf-8")
        os.replace(tmp, path)
    except OSError as exc:
        raise ScheduleError("cannot write times override file (%s)" % exc.__class__.__name__)


def parse_times_target(which: str) -> tuple:
    """("weekday", "friday") or ("date", "YYYY-MM-DD")."""
    if not isinstance(which, str) or not which.strip():
        raise ScheduleError("times set needs a weekday name or YYYY-MM-DD")
    text = which.strip()
    low = text.lower()
    if low in DAY_KEYS:
        return "weekday", low
    if re.fullmatch(r"\d{4}-\d{2}-\d{2}", text):
        try:
            dt.date.fromisoformat(text)
        except ValueError:
            raise ScheduleError("times set date is not a real YYYY-MM-DD")
        return "date", text
    raise ScheduleError("times set needs a weekday name or YYYY-MM-DD")


def _refuse_weekend(kind: str, key: str) -> None:
    """Weekends never run, so times set does not record them."""
    if kind == "weekday" and key in ("saturday", "sunday"):
        raise ScheduleError(key + " is a weekend, and weekends never run")
    if kind == "date" and dt.date.fromisoformat(key).weekday() >= 5:
        raise ScheduleError(key + " is a weekend, and weekends never run")


def _in_window(value: dt.time, window, what: str) -> None:
    start, end = window
    if not (start <= value <= end):
        raise ScheduleError("%s must be from %s to %s" % (what, hm(start), hm(end)))


def set_times_override(path, which: str, alarm: str, leave: str) -> None:
    """Merge one weekday or one date into the times file. A bad existing file is left untouched."""
    kind, key = parse_times_target(which)
    _refuse_weekend(kind, key)
    on = parse_hm(alarm, "alarm")
    off = parse_hm(leave, "leaveBy")
    if off <= on:
        raise ScheduleError("leaveBy is not after alarm")
    _in_window(on, ALARM_WINDOW, "alarm")
    _in_window(off, LEAVE_WINDOW, "leaveBy")
    current, problem = load_times_override(path)
    if problem:
        raise ScheduleError(problem.replace(", so nothing runs", "; not written"))
    slot = {"alarm": "%02d:%02d" % (on.hour, on.minute), "leaveBy": "%02d:%02d" % (off.hour, off.minute)}
    current["weekdays" if kind == "weekday" else "dates"][key] = slot
    save_times_override(path, current)


def _times_stderr(message: str, stamp: Optional[dt.datetime] = None) -> None:
    sys.stderr.write(message + "\n")


def note_bad_times(problem: str, day: dt.date, now: Optional[dt.datetime], log: Optional[Callable],
                   alert_path) -> None:
    """One alert for the morning that will not run. write_alert writes nothing the second time.

    `day` is that morning, not the clock's date. The evening sync passes tomorrow,
    so the alert is written at 20:30 and the 6 AM tick finds it already there.
    """
    when = now or clock()
    if when.tzinfo is None:
        when = when.replace(tzinfo=dt.timezone.utc)
    write_alert(default_alert_path() if alert_path is None else alert_path, day, "schedule", "times",
                problem, when, log or _times_stderr)


def schedule_day_times(schedule: dict, day: dt.date) -> Optional[dict]:
    """schedule.json's alarm and leaveBy for this weekday, or None when it has neither.

    A present time that is not HH:MM, or a leaveBy that is not after the alarm,
    raises ScheduleError. That is the schedule itself, not the override file.
    """
    key = DAY_KEYS[day.weekday()]
    entry = schedule["days"].get(key)
    if not isinstance(entry, dict) or not entry.get("alarm") or not entry.get("leaveBy"):
        return None
    on = parse_hm(entry["alarm"], key + " alarm")
    off = parse_hm(entry["leaveBy"], key + " leaveBy")
    if off <= on:
        raise ScheduleError(key + " leaveBy is not after alarm")
    return {"alarm": on, "leaveBy": off}


def resolved_day_times(schedule: dict, day: dt.date, times_path=None, now: Optional[dt.datetime] = None,
                       log: Optional[Callable] = None, alert_path=None) -> Optional[dict]:
    """Alarm and leaveBy for one date. The only place those times are chosen.

    A date entry in the times file wins over that weekday's entry, which wins
    over schedule.json. A missing file means the schedule. A file that exists
    but will not parse or fails validation raises TimesError after one alert
    (note_bad_times): nothing runs that day. Returns {"alarm", "leaveBy"} as
    datetime.time, or None when that weekday has no schedule times and no
    usable override.
    """
    path = Path(times_path) if times_path is not None else default_times_path()
    override, problem = load_times_override(path)
    if problem:
        note_bad_times(problem, day, now, log, alert_path)
        raise TimesError(problem)
    picked = override["dates"].get(day.isoformat()) or override["weekdays"].get(DAY_KEYS[day.weekday()])
    if picked:
        return {"alarm": parse_hm(picked["alarm"], "times alarm"),
                "leaveBy": parse_hm(picked["leaveBy"], "times leaveBy")}
    return schedule_day_times(schedule, day)


def board_url(alarm: Optional[dt.time] = None, leave: Optional[dt.time] = None) -> str:
    """The kiosk address. With both times, the query is that day's alarm and leaveBy.

    The page uses those when they are present and schedule.json when they are not.
    """
    if alarm is None or leave is None:
        return BOARD_URL
    query = urllib.parse.urlencode({"alarm": hm(alarm), "leaveBy": hm(leave)}, safe=":")
    return BOARD_URL + "?" + query


def render_times(schedule: dict, start: dt.date, times_path=None, now: Optional[dt.datetime] = None,
                 log: Optional[Callable] = None, alert_path=None) -> str:
    """The next 7 days, then every saved date override."""
    path = Path(times_path) if times_path is not None else default_times_path()
    data, problem = load_times_override(path)
    if problem:
        note_bad_times(problem, start, now, log, alert_path)
        return problem
    lines = []
    for offset in range(7):
        day = start + dt.timedelta(days=offset)
        times = resolved_day_times(schedule, day, path, now, log, alert_path)
        key = DAY_KEYS[day.weekday()]
        if times is None:
            lines.append("%s %s: no times" % (day.isoformat(), key))
            continue
        source = "schedule"
        if problem is None and day.isoformat() in data["dates"]:
            source = "date"
        elif problem is None and key in data["weekdays"]:
            source = "weekday"
        lines.append("%s %s: alarm %s, leaveBy %s (%s)" % (
            day.isoformat(), key, hm(times["alarm"]), hm(times["leaveBy"]), source))
    if problem is None:
        for key in sorted(data["dates"]):
            entry = data["dates"][key]
            lines.append("%s: alarm %s, leaveBy %s (date)" % (key, entry["alarm"], entry["leaveBy"]))
    return "\n".join(lines)


def schedule_zone(schedule: dict) -> ZoneInfo:
    name = schedule.get("timezone") or DEFAULT_TZ
    try:
        return ZoneInfo(name)
    except (KeyError, ValueError, TypeError, OSError):
        raise ScheduleError("schedule timezone is not a known zone")


def is_run_day(schedule: dict, day: dt.date, skip_path=None, run_days_path=None,
               now: Optional[dt.datetime] = None) -> bool:
    """Is this a day the TVs should run? The only place that decides.

    All three must hold:
      1. schedule.json has the weekday enabled (a real true, as the board
         decides) with both alarm and leaveBy.
      2. The date is not in the skip file (kids-tv-skip.json, read fresh each
         call). A missing file means no skips; a malformed one raises
         ScheduleError, so nothing runs that day.
      3. The calendar run-days file (see run_day_says_run) says run is true for
         the date. Its errors raise RunDaysError: nothing runs, one error is logged.
    The skip list wins over a run of true. The run-days file is only read for a
    weekday the schedule has on, so a weekend (or any weekday left off) raises
    nothing. Saturday and Sunday stay off in schedule.json. The run-days file
    sets run = kids_home AND not no_school, from the private calendar (see the
    run-days routine); a weekend stays off here even when that flag is true. On and off
    times come from resolved_day_times, so plan_for calls this and that, and
    nothing else decides a run day.
    """
    skipped = day in load_skip_dates(skip_path or default_skip_path())
    entry = schedule["days"].get(DAY_KEYS[day.weekday()])
    if not (isinstance(entry, dict) and entry.get("enabled") is True
            and entry.get("alarm") and entry.get("leaveBy")):
        return False
    if skipped:
        return False
    return run_day_says_run(run_days_path or default_run_days_path(), day, now or clock())


def plan_for(schedule: dict, day: dt.date, now: Optional[dt.datetime] = None, *,
             log: Optional[Callable] = None, alert_path=None, times_path=None) -> Optional[dict]:
    """Return {"label", "on", "off"} for a run day, None when nothing runs.

    The times are alarm and leaveBy from resolved_day_times: on-the-road time,
    not downstairs time. Tick, the evening Sonos sync, and `plan` all use this.
    """
    if not is_run_day(schedule, day, now=now):
        return None
    key = DAY_KEYS[day.weekday()]
    entry = schedule["days"].get(key)
    times = resolved_day_times(schedule, day, times_path, now, log, alert_path)
    if times is None:
        raise ScheduleError(key + " is a run day but has no alarm and leaveBy")
    label = entry.get("label") if isinstance(entry, dict) else ""
    return {"label": label or "", "on": times["alarm"], "off": times["leaveBy"]}


def hm(t: dt.time) -> str:
    return t.strftime("%H:%M")


def render_plan(day: dt.date, plan: Optional[dict]) -> str:
    name = DAY_KEYS[day.weekday()].capitalize()
    if plan is None:
        return "%s %s: no board day, nothing runs" % (day.isoformat(), name)
    head = "%s %s" % (day.isoformat(), name)
    if plan["label"]:
        head += " (" + plan["label"] + ")"
    lines = [head]
    for tv in TVS:
        lines.append("%s: on %s, off %s" % (tv, hm(plan["on"]), hm(plan["off"])))
    return "\n".join(lines)


# ------------------------------------------------------------------- logging


class Log:
    def __init__(self, path):
        self.path = Path(path)

    def __call__(self, message: str, stamp: Optional[dt.datetime] = None) -> None:
        stamp = stamp or dt.datetime.now()
        line = "%s %s\n" % (stamp.strftime("%Y-%m-%d %H:%M:%S"), message)
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            with open(self.path, "a", encoding="utf-8") as fh:
                fh.write(line)
        except OSError:
            sys.stderr.write(line)


# ----------------------------------------------------------------------- TVs


def parse_env(path) -> Dict[str, str]:
    values = {}
    for raw in Path(path).read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        key = key.strip()
        if key.startswith("export "):
            key = key[7:].strip()
        values[key] = value.strip().strip("'\"")
    return values


class OffDidNotStick(TvError):
    """The power-off went out, but the TV read on after every send, or its state stayed unknown.
    Never retried on a later tick."""


def mdns_lookup(name: str) -> Optional[str]:
    """The address of the TV advertising `name` on _viziocast._tcp, or None. Uses macOS dns-sd."""
    out = run_for_output(["dns-sd", "-L", name, MDNS_SERVICE, "local"])
    match = re.search(r"can be reached at (\S+?)\.?:\d+", out or "")
    if not match:
        return None
    return resolve_host(match.group(1))


def resolve_host(host: str) -> Optional[str]:
    """IPv4 address of an mDNS host name, or None, within MDNS_SECONDS (dns-sd -G; never an
    unbounded getaddrinfo)."""
    if IPV4.fullmatch(host):
        return host
    out = run_for_output(["dns-sd", "-G", "v4", host])
    for line in (out or "").splitlines():
        if " Add " in line:
            found = IPV4.search(line.split(host, 1)[-1])
            if found:
                return found.group(0)
    return None


def run_for_output(cmd: List[str]) -> Optional[str]:
    """What a never-exiting dns-sd printed in MDNS_SECONDS (it is stopped then), or None."""
    try:
        done = subprocess.run(cmd, stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=MDNS_SECONDS)
        out = done.stdout
    except subprocess.TimeoutExpired as exc:
        out = exc.stdout
    except OSError:
        return None
    if isinstance(out, bytes):
        out = out.decode("utf-8", "replace")
    return out


# ---------------------------------------------------------------------- Cast
#
# Cast v2, standard library only: a TLS connection to the receiver's port 8009
# carrying CastMessage protobufs, each after its 4-byte big-endian length, with
# JSON payloads. It runs inside this process, so under launchd it has the job's
# own Local Network permission; a catt child process (another Python) was
# blocked there. cast_site does what `catt cast_site` does: launch the DashCast
# receiver app, always (catt forces it, since DashCast stops answering once a
# page is loaded), and send it the URL with force on.

CAST_PORT = 8009
CAST_TIMEOUT = 10  # seconds for one Cast operation in total: connect, TLS handshake, reads and writes
CAST_MAX_MESSAGE = 1 << 20
SENDER_ID = "sender-0"
RECEIVER_ID = "receiver-0"
NS_CONNECTION = "urn:x-cast:com.google.cast.tp.connection"
NS_HEARTBEAT = "urn:x-cast:com.google.cast.tp.heartbeat"
NS_RECEIVER = "urn:x-cast:com.google.cast.receiver"
NS_DASHCAST = "urn:x-cast:com.madmod.dashcast"
DASHCAST_APP_ID = "84912283"


class CastError(TvError):
    """The receiver answered, but not as expected."""


def _varint(value: int) -> bytes:
    out = bytearray()
    while True:
        byte, value = value & 0x7F, value >> 7
        out.append(byte | (0x80 if value else 0))
        if not value:
            return bytes(out)


def _read_varint(data: bytes, pos: int):
    result = shift = 0
    while True:
        if pos >= len(data) or shift > 63:
            raise CastError("bad Cast message: truncated number")
        byte = data[pos]
        pos += 1
        result |= (byte & 0x7F) << shift
        if not byte & 0x80:
            return result, pos
        shift += 7


def encode_cast_message(source: str, dest: str, namespace: str, payload: str) -> bytes:
    """One framed CastMessage: protocol CASTV2_1_0, a text payload, the length first."""
    def text(field: int, value: str) -> bytes:
        raw = value.encode("utf-8")
        return _varint(field << 3 | 2) + _varint(len(raw)) + raw

    body = (_varint(1 << 3) + _varint(0) + text(2, source) + text(3, dest) + text(4, namespace)
            + _varint(5 << 3) + _varint(0) + text(6, payload))
    return struct.pack(">I", len(body)) + body


def decode_cast_message(body: bytes) -> Dict[str, str]:
    """source, dest, namespace and payload of one CastMessage (without its length). Other fields are skipped."""
    names = {2: "source", 3: "dest", 4: "namespace", 6: "payload", 7: "payload"}
    out = {"source": "", "dest": "", "namespace": "", "payload": ""}
    pos = 0
    while pos < len(body):
        key, pos = _read_varint(body, pos)
        field, wire = key >> 3, key & 7
        if wire == 0:
            _, pos = _read_varint(body, pos)
        elif wire == 2:
            size, pos = _read_varint(body, pos)
            if pos + size > len(body):
                raise CastError("bad Cast message: a field runs past the end")
            if field in names:
                out[names[field]] = body[pos:pos + size].decode("utf-8", "replace")
            pos += size
        else:
            raise CastError("bad Cast message: wire type %d" % wire)
    return out


class CastChannel:
    """One TLS connection to a Cast receiver. Connect, TLS handshake, reads and writes share one deadline.

    Opening it connects to the platform receiver. A PING from the receiver is
    answered with a PONG while reading. Socket errors are raised as they are
    (OSError); answers that make no sense raise CastError.
    """

    def __init__(self, host: str, port: Optional[int] = None, timeout: float = CAST_TIMEOUT):
        self._deadline = time.monotonic() + timeout
        self._request_id = 0
        self._buffer = b""
        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        ctx.check_hostname = False
        ctx.verify_mode = ssl.CERT_NONE  # a Cast receiver's certificate is self-signed
        raw = socket.create_connection((host, port or CAST_PORT), timeout=timeout)
        try:
            self._sock = ctx.wrap_socket(raw, do_handshake_on_connect=False)
            # 3.10–3.12 turn a TCP reset into an SSLEOFError, and the default
            # suppress_ragged_eofs then makes recv return b"" — the same as a
            # close. _read tells them apart only if that error is raised.
            # 3.9 and 3.13 already raise ConnectionResetError for a reset, so
            # the socket flag stays at its default and their reads do not change.
            if (3, 10) <= sys.version_info[:2] < (3, 13):
                self._sock.suppress_ragged_eofs = False
        except BaseException:
            raw.close()
            raise
        try:
            self._handshake()
            self.connect(RECEIVER_ID)
        except BaseException:
            self._sock.close()
            raise

    def _handshake(self) -> None:
        """A blocking handshake times out per socket wait, not in total, so step it by hand against the deadline."""
        self._sock.setblocking(False)
        try:
            while True:
                try:
                    self._sock.do_handshake()
                    return
                except ssl.SSLWantReadError:
                    wait = ([self._sock], [])
                except ssl.SSLWantWriteError:
                    wait = ([], [self._sock])
                left = self._deadline - time.monotonic()
                if left <= 0 or not any(select.select(wait[0], wait[1], [], left)[:2]):
                    raise socket.timeout("TLS handshake timed out")
        finally:
            self._sock.setblocking(True)

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self._sock.close()
        return False

    def connect(self, dest: str) -> None:
        self.send(NS_CONNECTION, {"type": "CONNECT", "origin": {}}, dest)

    def send(self, namespace: str, payload: dict, dest: str = RECEIVER_ID) -> int:
        """Send one message. Receiver and app messages get a new requestId, which is returned (else 0)."""
        payload = dict(payload)
        request_id = 0
        if namespace not in (NS_CONNECTION, NS_HEARTBEAT):
            self._request_id += 1
            request_id = payload["requestId"] = self._request_id
        self._sock.settimeout(max(0.01, self._deadline - time.monotonic()))
        self._sock.sendall(encode_cast_message(SENDER_ID, dest, namespace, json.dumps(payload)))
        return request_id

    def _read(self, size: int) -> bytes:
        while len(self._buffer) < size:
            left = self._deadline - time.monotonic()
            if left <= 0:
                raise socket.timeout("timed out")
            self._sock.settimeout(left)
            try:
                chunk = self._sock.recv(65536)
            except ssl.SSLEOFError as exc:
                # Reached on 3.10–3.12, where ragged EOFs are not suppressed.
                # A close that skips close_notify is UNEXPECTED_EOF_WHILE_READING
                # and stays "the receiver closed the connection", as before.
                # A reset has no OpenSSL reason; raise the ConnectionResetError
                # that 3.9 and 3.13 already raise from recv itself.
                if getattr(exc, "reason", None) == "UNEXPECTED_EOF_WHILE_READING":
                    chunk = b""
                else:
                    raise ConnectionResetError(errno.ECONNRESET, os.strerror(errno.ECONNRESET))
            if not chunk:
                raise ConnectionError("the receiver closed the connection")
            self._buffer += chunk
        data, self._buffer = self._buffer[:size], self._buffer[size:]
        return data

    def recv(self) -> dict:
        """The next message, as decode_cast_message gives it plus "data": its JSON object ({} if none)."""
        size = struct.unpack(">I", self._read(4))[0]
        if size > CAST_MAX_MESSAGE:
            raise CastError("Cast message too large")
        msg = decode_cast_message(self._read(size))
        try:
            data = json.loads(msg["payload"])
        except ValueError:
            data = None
        msg["data"] = data if isinstance(data, dict) else {}
        if msg["namespace"] == NS_HEARTBEAT and msg["data"].get("type") == "PING":
            self.send(NS_HEARTBEAT, {"type": "PONG"}, msg["source"] or RECEIVER_ID)
        return msg

    def request(self, namespace: str, payload: dict, dest: str = RECEIVER_ID) -> dict:
        """Send, then read until the answer with the same requestId; returns its JSON."""
        request_id = self.send(namespace, payload, dest)
        while True:
            data = self.recv()["data"]
            if data.get("requestId") == request_id:
                return data


def running_app(status) -> Optional[dict]:
    """The app casting, from a RECEIVER_STATUS "status": None when idle (no app, or only the idle screen).

    A missing or empty status, or an app list that is not a list, is unknown and
    raises CastError: unknown is never taken for idle.
    """
    if not isinstance(status, dict) or not status:
        raise CastError("receiver status is empty, so the cast state is unknown")
    apps = status.get("applications", [])
    if not isinstance(apps, list):
        raise CastError("receiver status has no readable app list, so the cast state is unknown")
    for app in apps:
        if not isinstance(app, dict):
            raise CastError("receiver status has an unreadable app, so the cast state is unknown")
        if app.get("isIdleScreen") is True or app.get("appId") == BACKDROP_APP_ID:
            continue
        if not app.get("appId"):
            raise CastError("receiver status has an app with no ID, so the cast state is unknown")
        return app
    return None


def receiver_status(ch: CastChannel):
    answer = ch.request(NS_RECEIVER, {"type": "GET_STATUS"})
    if answer.get("type") != "RECEIVER_STATUS":
        raise CastError("receiver answered %s to GET_STATUS" % (answer.get("type") or "nothing"))
    return answer.get("status")


def cast_info(host: str) -> dict:
    """The receiver's status (applications, volume, ...)."""
    with CastChannel(host) as ch:
        return receiver_status(ch)


def cast_site(host: str, url: str) -> dict:
    """Launch DashCast (even if it is running) and send it the URL, as catt cast_site does.

    The answer to LAUNCH must come first; the DashCast app with a transport from
    then on is the new one. Then the URL goes to that app, and a re-read must
    still show DashCast running. Returns that app.
    """
    with CastChannel(host) as ch:
        launch_id = ch.send(NS_RECEIVER, {"type": "LAUNCH", "appId": DASHCAST_APP_ID})
        answered = False
        while True:
            data = ch.recv()["data"]
            if data.get("requestId") == launch_id:
                answered = True
                if data.get("type") != "RECEIVER_STATUS":
                    raise CastError("launch answered %s %s" % (data.get("type") or "nothing", data.get("reason") or ""))
            if not answered or data.get("type") != "RECEIVER_STATUS":
                continue
            app = running_app(data.get("status"))
            if app and app.get("appId") == DASHCAST_APP_ID and app.get("transportId"):
                break
        transport = str(app["transportId"])
        ch.connect(transport)
        ch.send(NS_DASHCAST, {"url": url, "force": True, "reload": False, "reload_time": 0,
                              "sessionId": app.get("sessionId")}, transport)
        after = running_app(receiver_status(ch))
        if not after or after.get("appId") != DASHCAST_APP_ID:
            raise CastError("the cast app is not running after the page was sent")
        return after


def stop_app(host: str) -> None:
    """Quit the app casting, by its session. With no readable status, send STOP anyway, with no session."""
    with CastChannel(host) as ch:
        try:
            app = running_app(receiver_status(ch))
        except CastError:
            app = {}
        if app is None:
            return
        message = {"type": "STOP"}
        if app.get("sessionId"):
            message["sessionId"] = app["sessionId"]
        ch.request(NS_RECEIVER, message)


class Tv:
    def __init__(self, name: str, config_dir, log: Optional[Callable] = None):
        self.name = name
        self._log = log or (lambda message: None)
        self._relocated = False
        env_file, prefix = TVS[name]
        path = Path(config_dir) / env_file
        try:
            env = parse_env(path)
        except OSError:
            raise TvError("%s: cannot read %s" % (name, env_file))
        for suffix in ("IP", "TOKEN"):
            if not env.get(prefix + suffix):
                raise TvError("%s: %s missing from %s" % (name, prefix + suffix, env_file))
        self._ip = env[prefix + "IP"]
        self._token = env[prefix + "TOKEN"]

    def _scrub(self, text: str) -> str:
        return redact_ips(text.replace(self._token, "<token>").replace(self._ip, "<ip>"))

    def _request(self, method: str, path: str, body: Optional[dict] = None) -> dict:
        """One SmartCast call. If the TV does not answer at its configured address,
        look it up once by its mDNS name (TV_MDNS) and try again there."""
        try:
            return self._request_once(method, path, body)
        except TvUnreachable:
            if not self._relocate():
                raise
            return self._request_once(method, path, body)

    def _relocate(self) -> bool:
        name = TV_MDNS.get(self.name)
        if not name or self._relocated:
            return False
        self._relocated = True
        ip = mdns_lookup(name)
        if not ip or ip == self._ip:
            self._log("%s: no answer at the configured address; mDNS found %s"
                      % (self.name, "the same address" if ip else "nothing"))
            return False
        self._ip = ip
        self._log("%s: no answer at the configured address; using the address mDNS found" % self.name)
        return True

    def _request_once(self, method: str, path: str, body: Optional[dict] = None) -> dict:
        url = "https://%s:%d%s" % (self._ip, VIZIO_PORT, path)
        data = json.dumps(body).encode() if body is not None else None
        req = urllib.request.Request(
            url, data=data, method=method,
            headers={"AUTH": self._token, "Content-Type": "application/json"},
        )
        ctx = ssl.create_default_context()
        ctx.check_hostname = False
        ctx.verify_mode = ssl.CERT_NONE  # the TV's SmartCast certificate is self-signed
        try:
            with urllib.request.urlopen(req, timeout=10, context=ctx) as resp:
                payload = json.loads(resp.read().decode() or "{}")
        except (urllib.error.URLError, http.client.HTTPException, OSError, ValueError) as exc:
            message = "%s: request failed: %s" % (self.name, self._scrub(describe_error(exc)))
            if is_unreachable(exc):
                raise TvUnreachable(message)
            raise TvError(message)
        if not isinstance(payload, dict):
            raise TvError("%s: TV answer is not a JSON object" % self.name)
        status = (payload.get("STATUS") or {}).get("RESULT")
        if status not in (None, "SUCCESS"):
            raise TvError("%s: TV answered %s" % (self.name, status))
        return payload

    def power_key(self, state: str) -> None:
        self._request("PUT", "/key_command/", {
            "KEYLIST": [{"CODESET": 11, "CODE": POWER_CODES[state], "ACTION": "KEYPRESS"}],
        })

    def power_mode(self) -> str:
        """"on", "off", or "unknown" for an answer without a 1 or 0 VALUE. Raises TvError."""
        payload = self._request("GET", "/state/device/power_mode")
        items = payload.get("ITEMS")
        item = items[0] if isinstance(items, list) and items else None
        value = item.get("VALUE") if isinstance(item, dict) else None
        return {1: "on", 0: "off"}.get(value, "unknown") if isinstance(value, int) else "unknown"

    def cast_uptime(self) -> str:
        """The Chromecast's uptime, from port 8008 /setup/eureka_info (only that field). Never raises."""
        url = "http://%s:%d/setup/eureka_info" % (self._ip, CAST_INFO_PORT)
        try:
            with urllib.request.urlopen(url, timeout=5) as resp:
                uptime = json.loads(resp.read().decode() or "{}").get("uptime")
        except (urllib.error.URLError, OSError, ValueError, AttributeError) as exc:
            return "unreadable (%s)" % self._scrub(describe_error(exc))
        if isinstance(uptime, bool) or not isinstance(uptime, (int, float)):
            return "unreadable (no uptime field)"
        return "%d s" % uptime

    def _catt(self, catt: str, *args: str):
        return subprocess.run([catt, "-d", self._ip] + list(args), stdin=subprocess.DEVNULL,
                              capture_output=True, text=True, timeout=30)

    def cast_app(self, catt: Optional[str] = None) -> Optional[str]:
        """The receiver app running on the TV's Chromecast, or None when it reads idle.

        With catt (opt-in), from `catt info -j`; else over Cast. A status that
        cannot be read, or that says nothing (catt prints {} when it found no
        device), raises TvError: unknown is never idle.
        """
        if not catt:
            try:
                app = running_app(cast_info(self._ip))
            except (TvError, OSError) as exc:
                raise TvError("%s: cast status failed: %s" % (self.name, self._scrub(describe_error(exc))))
            return str(app["appId"]) if app else None
        try:
            done = self._catt(catt, "info", "-j")
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise TvError("%s: cast status failed: %s" % (self.name, self._scrub(describe_error(exc))))
        try:
            info = json.loads(done.stdout) if done.returncode == 0 else None
        except ValueError:
            info = None
        if not isinstance(info, dict):
            raise TvError("%s: cast status failed: exit %d %s" % (self.name, done.returncode,
                                                                   self._scrub(output_tail(done))))
        if "app_id" not in info:
            raise TvError("%s: cast status unknown: catt info gave no app_id" % self.name)
        app = info.get("app_id")
        return None if not app or app == BACKDROP_APP_ID else str(app)

    def stop_cast(self, catt: Optional[str], log: Callable) -> bool:
        """Quit whatever is casting and wait until the receiver is idle, STOP_WAIT_SECONDS at most.

        A TV powered off while the board is still casting can wake itself back up,
        so the off step stops the cast first. Returns True when the receiver reads idle.
        """
        try:
            if self.cast_app(catt) is None:
                return True
        except TvError as exc:
            log("%s, stopping anyway" % exc)
        self._stop(catt, log)
        deadline = time.monotonic() + STOP_WAIT_SECONDS
        last = ""
        while True:
            try:
                if self.cast_app(catt) is None:
                    log("%s: cast stopped, receiver idle" % self.name)
                    return True
            except TvError as exc:
                last = " (last read: %s)" % exc
            if time.monotonic() >= deadline:
                log("%s: receiver still not idle after %d s, powering off anyway%s"
                    % (self.name, STOP_WAIT_SECONDS, last))
                return False
            time.sleep(1)

    def _stop(self, catt: Optional[str], log: Callable) -> None:
        try:
            if not catt:
                stop_app(self._ip)
                return
            done = self._catt(catt, "stop")
            if done.returncode != 0:
                log("%s: cast stop exited %d %s" % (self.name, done.returncode, self._scrub(output_tail(done))))
        except (TvError, OSError, subprocess.TimeoutExpired) as exc:
            log("%s: cast stop failed: %s" % (self.name, self._scrub(describe_error(exc))))

    def power_off_verified(self, catt: Optional[str], log: Callable) -> None:
        """Stop the cast, power off, and make sure it stays off.

        After each power-off the power state is read at OFF_CHECKS seconds. If it
        reads on, the cast is stopped again and another power-off is sent, up to
        OFF_SENDS in all. Only a real "on" reading re-sends. An unreachable or
        unrecognised reading is "unknown": it is not counted as off, and it never
        re-sends (a TV that restarts itself from standby is briefly unreachable).
        Not read off at 90 s (still on, or unknown): an ERROR is logged and
        OffDidNotStick is raised, which the caller never retries. This is the only
        time the job reads a TV's state after it turned it on.
        """
        mode = "unknown"
        for send in range(1, OFF_SENDS + 1):
            self.stop_cast(catt, log)
            self.power_key("off")
            sent = time.monotonic()
            readings = []
            for after in OFF_CHECKS:
                time.sleep(max(0.0, sent + after - time.monotonic()))
                try:
                    mode = self.power_mode()
                except TvError:
                    mode = "unknown"
                readings.append("%ds %s" % (after, mode))
                if mode == "on":
                    break
            log("%s: power off %d of %d, then %s" % (self.name, send, OFF_SENDS, ", ".join(readings)))
            if mode != "on":
                break
        if mode == "off":
            return
        if mode == "on":
            message = "%s: still on after %d power-offs" % (self.name, OFF_SENDS)
        else:
            message = "%s: not confirmed off, power state unknown %d s after the off (not re-sent)" % (
                self.name, OFF_CHECKS[-1])
        log("ERROR: " + message)
        raise OffDidNotStick(message)

    def cast(self, catt: Optional[str] = None) -> None:
        """Cast the board, up to CAST_TRIES times: over Cast (cast_site), or with catt when it is given."""
        time.sleep(CAST_SETTLE_SECONDS)
        last = ""
        for attempt in range(CAST_TRIES):
            last = self._cast_once(catt)
            if last is None:
                return
            if attempt + 1 < CAST_TRIES:
                time.sleep(CAST_RETRY_SECONDS)
        raise TvError("%s: cast failed (%s)" % (self.name, last.strip()))

    def _cast_once(self, catt: Optional[str]) -> Optional[str]:
        """None when the cast went out, else why not (scrubbed)."""
        if not catt:
            try:
                cast_site(self._ip, cast_board_url)
            except (TvError, OSError) as exc:
                return self._scrub(describe_error(exc))
            return None
        try:
            done = subprocess.run([catt, "-d", self._ip, "cast_site", cast_board_url], stdin=subprocess.DEVNULL,
                                  capture_output=True, text=True, timeout=60)
        except (OSError, subprocess.TimeoutExpired) as exc:
            return self._scrub(describe_error(exc))
        if done.returncode == 0:
            return None
        return "exit %d %s" % (done.returncode, self._scrub(output_tail(done)))

    def castcheck(self, catt: Optional[str], log: Callable, wait: float = 10) -> None:
        """Cast the board, read that the cast app runs, stop it, read idle. Raises TvError on any miss."""
        self.cast(catt)
        time.sleep(wait)
        app = self.cast_app(catt)
        log("%s: castcheck: app running %ss after the cast: %s" % (self.name, wait, app or "none"))
        stopped = self.stop_cast(catt, log)
        if app != DASHCAST_APP_ID or not stopped:
            raise TvError("%s: castcheck failed: cast app %s, %s" % (
                self.name, "running" if app == DASHCAST_APP_ID else "not running",
                "stopped" if stopped else "not read idle after the stop"))


# --------------------------------------------------------------- tick logic


def empty_state(day: dt.date) -> dict:
    return {"date": day.isoformat(), "tvs": {}}


def acted_state(day: dt.date) -> dict:
    """A state that says every step was already done, so nothing is sent today."""
    return {"date": day.isoformat(), "note": "state file was unreadable; nothing sent",
            "tvs": {n: {"power_on_done": "unknown", "cast_done": "unknown", "off_done": "unknown"}
                    for n in TVS}}


def load_state(path, day: dt.date):
    """Return (state, damaged). Today's state. Missing or from another day: empty. Unreadable or corrupt:
    treated as already acted, so a damaged file can never cause a repeat send."""
    try:
        text = Path(path).read_text(encoding="utf-8")
    except FileNotFoundError:
        return empty_state(day), False
    except OSError:
        text = None
    state = None
    if text is not None:
        try:
            state = json.loads(text)
        except ValueError:
            state = None
    if isinstance(state, dict) and isinstance(state.get("tvs"), dict) and isinstance(state.get("date"), str):
        return (state if state["date"] == day.isoformat() else empty_state(day)), False
    return acted_state(day), True


def save_state(path, state: dict) -> None:
    path = Path(path)
    tmp = path.with_suffix(".tmp")
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp.write_text(json.dumps(state, indent=1, sort_keys=True), encoding="utf-8")
        os.replace(tmp, path)
    except OSError as exc:
        raise StateError("cannot write state file (%s)" % exc.__class__.__name__)


LOCK_WAIT_SECONDS = 120  # a manual command waits this long for a TV another command is using


@contextlib.contextmanager
def tv_lock(lock_dir, name: str, wait: float = 0.0):
    """Hold this TV's lock file (fcntl.flock on kids-tv-<key>.lock) for the block.

    Yields True when held, False if another kids-tv.py still has it after
    `wait` seconds. The lock goes when the process does, even on a crash."""
    path = Path(lock_dir) / ("kids-tv-%s.lock" % name)
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        handle = open(path, "a")
    except OSError as exc:
        raise StateError("cannot open the TV lock file (%s)" % exc.__class__.__name__)
    with handle:
        deadline = time.monotonic() + wait
        while True:
            try:
                fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.monotonic() >= deadline:
                    yield False
                    return
                time.sleep(1)
        try:
            yield True
        finally:
            fcntl.flock(handle, fcntl.LOCK_UN)


def decide(on_at: dt.datetime, off_at: dt.datetime, now: dt.datetime, st: dict) -> Optional[str]:
    """The one step a TV is due for right now: "on", "cast", "off" or None."""
    if st.get("off_done") or st.get("off_tries", 0) >= MAX_ATTEMPTS:
        return None
    if st.get("on_skipped"):
        return None
    if now >= off_at:
        if st.get("power_on_done") and now < off_at + OFF_GRACE:
            return "off"
        return None
    if now < on_at:
        return None
    if not st.get("power_on_done"):
        if now >= on_at + ON_GRACE:
            return "skip_on"
        return "on" if st.get("on_tries", 0) < MAX_ATTEMPTS else None
    if not st.get("cast_done") and st.get("cast_tries", 0) < MAX_ATTEMPTS:
        return "cast"
    return None


DONE_KEY = {"on": "power_on_done", "cast": "cast_done", "off": "off_done"}
SENT_TEXT = {"on": "power on sent", "cast": "cast sent", "off": "power off sent"}


def default_alert_path() -> Path:
    return Path(os.environ.get("KIDS_TV_ALERT", HOME / "Library" / "Application Support"
                               / "morning-board" / "kids-tv-alert.json"))


def write_alert(path, day: dt.date, tv: str, step: str, error: str, now: dt.datetime, log: Callable) -> None:
    """Record a failure someone should hear about now: an ALERT line in the log, and an entry in the alert file.

    The file is {"alerts": [{"date", "tv", "step", "error", "at"}, ...]}, newest
    last, the newest ALERT_KEEP kept, replaced atomically. An entry is written
    once per tv, step and date. With path None only the log line is written.
    A file that cannot be read starts over; one that cannot be written is
    noted in the log line. Nothing here raises.
    """
    entry = {"date": day.isoformat(), "tv": tv, "step": step, "error": error, "at": now.isoformat()}
    if path is None:
        log("ALERT: %s: %s: %s" % (tv, step, error))
        return
    path = Path(path)
    alerts: List[dict] = []
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(data, dict) and isinstance(data.get("alerts"), list):
            alerts = [a for a in data["alerts"] if isinstance(a, dict)]
    except (OSError, ValueError):
        pass
    if any((a.get("date"), a.get("tv"), a.get("step")) == (entry["date"], tv, step) for a in alerts):
        return
    note = ""
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps({"alerts": (alerts + [entry])[-ALERT_KEEP:]}, indent=1), encoding="utf-8")
        os.replace(tmp, path)
    except OSError as exc:
        note = " (alert file not written: %s)" % exc.__class__.__name__
    log("ALERT: %s: %s: %s%s" % (tv, step, error, note))


def alert_id(entry: dict) -> str:
    """An alert's stable ID: date/tv/step, which write_alert never repeats."""
    return "%s/%s/%s" % (entry.get("date"), entry.get("tv"), entry.get("step"))


def alert_ack_path(alert_path) -> Path:
    """Acknowledgements live in their own file, so a reader never rewrites the alert file the job writes."""
    path = Path(alert_path)
    return path.with_name(path.stem + "-ack.json")


def read_alerts(path) -> List[dict]:
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
    except FileNotFoundError:
        return []
    except (OSError, ValueError):
        raise StateError("the alert file is unreadable")
    if not isinstance(data, dict) or not isinstance(data.get("alerts"), list):
        raise StateError("the alert file has no alerts list")
    return [a for a in data["alerts"] if isinstance(a, dict)]


def alerts_command(alert_path, ack: List[str], ack_all: bool, show_all: bool, as_json: bool,
                   now: dt.datetime) -> int:
    """List the alerts not yet acknowledged (all with show_all), or acknowledge some or all.

    The ack file is {"acked": {"<id>": "<when>"}}, pruned to IDs still in the
    alert file. The alert file itself is only read here.
    """
    alerts = read_alerts(alert_path)
    ack_file = alert_ack_path(alert_path)
    try:
        acked = json.loads(ack_file.read_text(encoding="utf-8")).get("acked", {})
    except (OSError, ValueError, AttributeError):
        acked = {}
    if not isinstance(acked, dict):
        acked = {}
    ids = [alert_id(a) for a in alerts]
    if ack or ack_all:
        unknown = [i for i in ack if i not in ids]
        if unknown:
            sys.stderr.write("ERROR: no such alert: %s\n" % ", ".join(unknown))
            return 1
        stamp = now.isoformat(timespec="seconds")
        for i in (ids if ack_all else ack):
            acked.setdefault(i, stamp)
        save_state(ack_file, {"acked": {i: acked[i] for i in ids if i in acked}})
        print("acknowledged %d alert(s)" % len([i for i in ids if i in acked]))
        return 0
    shown = [dict(a, id=alert_id(a), acked=acked.get(alert_id(a))) for a in alerts
             if show_all or alert_id(a) not in acked]
    if as_json:
        print(json.dumps({"alerts": shown}, indent=1))
    else:
        for a in shown:
            print("%s  %s%s: %s" % (a["id"], a.get("at"), " (acked)" if a["acked"] else "", a.get("error")))
        if not shown:
            print("no alerts" if show_all else "no unacknowledged alerts")
    return 0


def attempt(name: str, step: str, st: dict, now: dt.datetime, state_path, state: dict,
            actions: Dict[str, Callable], log: Callable, alert_path=None) -> bool:
    """Run one step, writing the intent to the state file BEFORE acting.

    If the state cannot be written, StateError is raised and nothing is sent. The
    step is marked done first and unmarked only when the TV reports a failure,
    so a crash or a failed write afterwards can never repeat a send.
    The first failed power-on of the day, an off that did not stick, the first
    failed cast (step "cast") and the last allowed cast try failing (step
    "cast-final") are also written as an alert (write_alert). Returns True when
    the step went out.
    """
    st[DONE_KEY[step]] = now.isoformat()
    st[step + "_tries"] = st.get(step + "_tries", 0) + 1
    save_state(state_path, state)
    try:
        actions[step](name)
    except TvError as exc:
        if isinstance(exc, OffDidNotStick):
            # the power-offs went out and the ERROR is logged; a later tick must not repeat them
            write_alert(alert_path, now.date(), name, "off", str(exc), now, log)
            return False
        st.pop(DONE_KEY[step], None)
        restarting = False
        if step == "on" and isinstance(exc, TvUnreachable):
            since = st.setdefault("on_unreachable_since", now.isoformat())
            restarting = now - dt.datetime.fromisoformat(since) < ON_RESTART_WINDOW
        if restarting:
            st["on_tries"] -= 1  # a TV that may be restarting does not use up a try, for ON_RESTART_WINDOW
            log("%s: on failed, TV not answering, maybe restarting; retrying for up to %d min: %s"
                % (name, ON_RESTART_WINDOW.seconds // 60, exc))
        else:
            log("%s: %s failed, try %d of %d: %s" % (name, step, st[step + "_tries"], MAX_ATTEMPTS, exc))
            if step == "on" and not st.get("on_alerted"):
                st["on_alerted"] = now.isoformat()
                write_alert(alert_path, now.date(), name, "on", str(exc), now, log)
            if step == "cast" and st["cast_tries"] == 1:
                write_alert(alert_path, now.date(), name, "cast", "first try failed: %s" % exc, now, log)
            if step == "cast" and st["cast_tries"] >= MAX_ATTEMPTS:
                write_alert(alert_path, now.date(), name, "cast-final",
                            "gave up after %d tries: %s" % (st["cast_tries"], exc), now, log)
        try:
            save_state(state_path, state)
        except StateError:
            st[DONE_KEY[step]] = now.isoformat()  # unknown on disk: stay on the safe side
            raise
        return False
    log("%s: %s" % (name, SENT_TEXT[step]))
    return True


def _off_time(schedule: dict, day: dt.date, st: dict) -> Optional[dt.time]:
    """leaveBy saved at power-on, else the weekday's leaveBy in schedule.json."""
    saved = st.get("leave_by")
    if isinstance(saved, str):
        try:
            return parse_hm(saved, "leaveBy")
        except ScheduleError:
            pass
    times = schedule_day_times(schedule, day)
    return None if times is None else times["leaveBy"]


def _off_tvs_already_on(schedule, day, now, state_path, actions, log, dry_run, state_error,
                       alert_path=None) -> int:
    """Power off TVs that came on today. Returns how many off steps failed.

    A broken times file must not leave a TV on all day. The off time is the
    leaveBy saved when that TV was powered on, or schedule.json's leaveBy.
    """
    state, _corrupt = load_state(state_path, day)
    failures = 0
    try:
        for name in TVS:
            st = state["tvs"].get(name) or {}
            if not st.get("power_on_done"):
                continue
            off = _off_time(schedule, day, st)
            if off is None:
                continue
            off_at = dt.datetime.combine(day, off, tzinfo=now.tzinfo)
            # on_at == off_at so decide can return "off" and cannot return "on"
            step = decide(off_at, off_at, now, st)
            if step != "off":
                continue
            if dry_run:
                print("%s: would off" % name)
                continue
            with tv_lock(Path(state_path).parent, name) as held:
                if not held:
                    log("%s: another kids-tv command is using this TV; off skipped this tick" % name)
                    continue
                if not attempt(name, "off", st, now, state_path, state, actions, log, alert_path):
                    failures += 1
    except StateError as exc:
        state_error("%s, so nothing more is sent today" % exc)
        return failures + 1
    return failures


def tick(schedule: dict, now: dt.datetime, state_path, actions: Dict[str, Callable],
         log: Callable, dry_run: bool = False, error_marker=None, alert_path=None) -> int:
    """Do whatever is due. Returns the number of failed steps.

    With error_marker (a path), the state-file errors are reported once per day
    instead of on every minute's tick; see report_error_once. alert_path is
    where write_alert puts alerts (None: log only).
    """
    day = now.date()

    def state_error(message: str) -> None:
        if error_marker is None:
            log("ERROR: " + message)
        else:
            report_error_once(message, day, error_marker, log)

    global cast_board_url
    previous_url = cast_board_url
    cast_board_url = BOARD_URL
    try:
        try:
            plan = plan_for(schedule, day, now, log=log, alert_path=alert_path)
        except TimesError:
            # note_bad_times already alerted once. Do not turn a TV on, but one
            # that already came on today still powers off.
            return _off_tvs_already_on(schedule, day, now, state_path, actions, log, dry_run, state_error,
                                       alert_path) or 1
        if plan is None:
            return 0
        cast_board_url = board_url(plan["on"], plan["off"])
        on_at = dt.datetime.combine(day, plan["on"], tzinfo=now.tzinfo)
        off_at = dt.datetime.combine(day, plan["off"], tzinfo=now.tzinfo)
        state, corrupt = load_state(state_path, day)
        failures = 0
        try:
            if corrupt and not dry_run:
                save_state(state_path, state)  # so today is marked acted, and tomorrow recovers
                state_error("state file is unreadable, so nothing is sent today")
            for name in TVS:
                st = state["tvs"].setdefault(name, {})
                step = decide(on_at, off_at, now, st)
                if step is None:
                    continue
                if step == "skip_on":
                    if dry_run:
                        print("%s: would skip power-on, %d minutes or more past alarm" % (name, ON_GRACE.seconds // 60))
                        continue
                    st["on_skipped"] = now.isoformat()
                    save_state(state_path, state)
                    log("%s: power-on skipped, %d minutes or more past alarm" % (name, ON_GRACE.seconds // 60))
                    continue
                if dry_run:
                    print("%s: would %s" % (name, step))
                    continue
                if step == "on":
                    st["leave_by"] = hm(plan["off"])  # so a later bad times file can still power off
                with tv_lock(Path(state_path).parent, name) as held:
                    if not held:
                        log("%s: another kids-tv command is using this TV; %s skipped this tick" % (name, step))
                        continue
                    if not attempt(name, step, st, now, state_path, state, actions, log, alert_path):
                        failures += 1
                    elif step == "on":
                        # Power-on went out, so cast now in the same run; a miss retries next tick.
                        if not attempt(name, "cast", st, now, state_path, state, actions, log, alert_path):
                            failures += 1
        except StateError as exc:
            state_error("%s, so nothing more is sent today" % exc)
            return failures + 1
        return failures
    finally:
        cast_board_url = previous_url


def error_marker_path(args) -> Path:
    """Beside the log, not the state file: it must work when the state directory is the problem."""
    return Path(args.log).with_name("kids-tv-error-day.json")


def report_error_once(message: str, day: dt.date, marker_path, log: Callable) -> None:
    """Log an error and write it to stderr (launchd's .err file), once per day.

    tick runs every minute, so the same problem is reported only on the first
    run of the day. The marker is a small file beside the state file. If it
    cannot be read or written, the error is reported anyway: a noisy error is
    better than a silent one.
    """
    marker = Path(marker_path)
    seen: List[str] = []
    try:
        data = json.loads(marker.read_text(encoding="utf-8"))
        if isinstance(data, dict) and data.get("date") == day.isoformat() and isinstance(data.get("seen"), list):
            seen = [m for m in data["seen"] if isinstance(m, str)]
    except (OSError, ValueError):
        pass
    if message in seen:
        return
    try:
        marker.parent.mkdir(parents=True, exist_ok=True)
        tmp = marker.with_suffix(".tmp")
        tmp.write_text(json.dumps({"date": day.isoformat(), "seen": seen + [message]}), encoding="utf-8")
        os.replace(tmp, marker)
    except OSError:
        pass
    log("ERROR: %s" % message)
    sys.stderr.write("ERROR: %s\n" % message)


# --------------------------------------------------------------------- Sonos
#
# With a "sonos" block in the local config, tick also keeps the kids' rooms'
# native Sonos alarms in step with the run days, over plain UPnP SOAP on port
# 1400 (standard library only; /usr/bin/python3 has no soco):
#
#   {"sonos": {"backup": "~/.config/kids-sonos/alarms-backup-YYYYMMDD.json",
#              "rooms": {"boys-room": {"room": "<Sonos room name>", "ip": "<address>",
#                                      "alarm_id": "<optional ID>"},
#                        "girls-room": {...}},
#              "play_check": true}}   # optional; false: the morning check alerts but never sends Play
#
# Room names and addresses live only there. The job writes only the one alarm
# it owns per room: the configured alarm_id, else the ID it saved in
# kids-sonos-alarms.json, else the backup's alarm ID if that alarm is in the
# room (then saved). If an owned alarm is gone, it alerts and never makes
# another; it creates one only while it owns none. Without the block, nothing
# here runs.

SONOS_PORT = 1400
SONOS_TIMEOUT = 8
SONOS_SYNC_AT = dt.time(20, 30)  # the evening sync runs on the first tick at or after this
SONOS_SYNC_GIVE_UP = dt.time(23, 0)  # an undecidable tomorrow is retried each tick until this
SONOS_CHECK_AFTER = dt.timedelta(minutes=2)  # from alarm to this after it, each room should play
SONOS_PLAY_SETTLE_SECONDS = 3
SONOS_WATCH_BEFORE = dt.timedelta(minutes=1)  # the morning watch starts this long before alarm
SONOS_POLL_SECONDS = 5  # within a tick, a watched room is read this often
SONOS_TICK_BUDGET = 50  # seconds after a tick read the clock that it may keep polling (launchd runs it every 60)
SONOS_POLL_TIMEOUT = 3  # a watch read gives up this fast, so a round of reads fits the budget
ALARM_CLOCK = ("/AlarmClock/Control", "urn:schemas-upnp-org:service:AlarmClock:1")
AV_TRANSPORT = ("/MediaRenderer/AVTransport/Control", "urn:schemas-upnp-org:service:AVTransport:1")
ALARM_FIELDS = ("StartLocalTime", "Duration", "Recurrence", "Enabled", "RoomUUID", "ProgramURI",
                "ProgramMetaData", "PlayMode", "Volume", "IncludeLinkedZones")
sonos_config: Optional[dict] = None  # set by apply_local_config


class SonosError(Exception):
    pass


def apply_sonos_config(block) -> None:
    global sonos_config
    if block is None:
        sonos_config = None
        return
    if (not isinstance(block, dict) or not isinstance(block.get("backup"), str)
            or not isinstance(block.get("rooms"), dict)):
        raise ScheduleError("local config sonos needs a backup path and rooms")
    rooms = {}
    for key, spec in block["rooms"].items():
        if key not in TVS:
            raise ScheduleError("local config sonos names an unknown room key")
        if not isinstance(spec, dict) or not all(isinstance(spec.get(f), str) and spec[f] for f in ("room", "ip")):
            raise ScheduleError("local config has a bad sonos entry for " + key)
        alarm_id = spec.get("alarm_id")
        if alarm_id is not None and not (isinstance(alarm_id, str) and alarm_id.isdigit()):
            raise ScheduleError("local config has a bad sonos alarm_id for " + key)
        rooms[key] = {"room": spec["room"], "ip": spec["ip"], "alarm_id": alarm_id}
    play_check = block.get("play_check", True)
    if not isinstance(play_check, bool):
        raise ScheduleError("local config sonos play_check must be true or false")
    sonos_config = {"backup": block["backup"], "rooms": rooms, "play_check": play_check}


def sonos_day(day: dt.date) -> str:
    """Sonos recurrence digits count 0 = Sunday to 6 = Saturday."""
    return str((day.weekday() + 1) % 7)


class Speaker:
    """One Sonos player, by address. Errors are SonosError, with any address redacted."""

    def __init__(self, key: str, ip: str):
        self.key = key
        self._ip = ip

    def call(self, service, action: str, args=(), timeout: float = SONOS_TIMEOUT) -> Dict[str, str]:
        path, urn = service
        inner = "".join("<%s>%s</%s>" % (k, escape(str(v)), k) for k, v in args)
        envelope = ('<?xml version="1.0" encoding="utf-8"?>'
                    '<s:Envelope xmlns:s="http://schemas.xmlsoap.org/soap/envelope/" '
                    's:encodingStyle="http://schemas.xmlsoap.org/soap/encoding/"><s:Body>'
                    '<u:%s xmlns:u="%s">%s</u:%s></s:Body></s:Envelope>' % (action, urn, inner, action))
        req = urllib.request.Request(
            "http://%s:%d%s" % (self._ip, SONOS_PORT, path), data=envelope.encode("utf-8"), method="POST",
            headers={"Content-Type": 'text/xml; charset="utf-8"', "SOAPACTION": '"%s#%s"' % (urn, action)})
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                raw = resp.read()
        except urllib.error.HTTPError as exc:
            try:
                found = re.search(rb"<errorCode>(\d+)</errorCode>", exc.read() or b"")
            except (OSError, AttributeError):
                found = None
            raise SonosError("%s: %s failed: HTTP %s%s" % (self.key, action, exc.code,
                                                           " UPnP error " + found.group(1).decode() if found else ""))
        except (urllib.error.URLError, http.client.HTTPException, socket.timeout, OSError) as exc:
            raise SonosError("%s: %s failed: %s" % (self.key, action,
                                                     redact_ips(describe_error(exc).replace(self._ip, "<ip>"))))
        try:
            root = ET.fromstring(raw)
        except ET.ParseError:
            raise SonosError("%s: %s answer is not XML" % (self.key, action))
        for el in root.iter():
            if el.tag.endswith(action + "Response"):
                return {child.tag.split("}")[-1]: child.text or "" for child in el}
        raise SonosError("%s: %s answer has no response" % (self.key, action))

    def list_alarms(self) -> List[dict]:
        text = self.call(ALARM_CLOCK, "ListAlarms").get("CurrentAlarmList") or "<Alarms/>"
        try:
            root = ET.fromstring(text)
        except ET.ParseError:
            raise SonosError("%s: alarm list is not XML" % self.key)
        alarms = []
        for el in root.iter("Alarm"):
            alarm = dict(el.attrib)
            if "StartTime" in alarm:  # older firmware lists StartTime; Create and Update say StartLocalTime
                alarm["StartLocalTime"] = alarm.pop("StartTime")
            alarms.append(alarm)
        return alarms

    def create_alarm(self, fields: dict) -> str:
        return self.call(ALARM_CLOCK, "CreateAlarm", [(f, fields[f]) for f in ALARM_FIELDS]).get("AssignedID", "")

    def update_alarm(self, alarm: dict) -> None:
        self.call(ALARM_CLOCK, "UpdateAlarm", [("ID", alarm["ID"])] + [(f, alarm.get(f, "")) for f in ALARM_FIELDS])

    def transport_state(self, timeout: float = SONOS_TIMEOUT) -> str:
        return self.call(AV_TRANSPORT, "GetTransportInfo", [("InstanceID", 0)], timeout).get("CurrentTransportState", "")

    def play(self) -> None:
        self.call(AV_TRANSPORT, "Play", [("InstanceID", 0), ("Speed", 1)])


def load_alarm_templates(path) -> Dict[str, dict]:
    """Sonos room name -> that room's alarm in the backup, as CreateAlarm fields plus its old ID."""
    try:
        data = json.loads(Path(path).expanduser().read_text(encoding="utf-8"))
        out = {}
        for a in data["alarms"]:
            out[a["room"]] = {
                "ID": str(a["alarm_id"]), "StartLocalTime": a["start_time"], "Duration": a["duration"],
                "Recurrence": a["recurrence"], "Enabled": "1" if a["enabled"] else "0",
                "RoomUUID": a["zone_uid"], "ProgramURI": a["program_uri"],
                "ProgramMetaData": a["program_metadata"], "PlayMode": a["play_mode"],
                "Volume": str(a["volume"]), "IncludeLinkedZones": "1" if a["include_linked_zones"] else "0"}
        return out
    except (OSError, ValueError, KeyError, TypeError):
        raise SonosError("sonos alarm backup is unreadable or missing a field")


def room_alarm(alarms: List[dict], alarm_id: str, template: dict) -> Optional[dict]:
    """The alarm with exactly this ID in this room (by room UUID), or None."""
    for alarm in alarms:
        if alarm.get("ID") == alarm_id and alarm.get("RoomUUID") == template["RoomUUID"]:
            return alarm
    return None


def sonos_alarms_path(state_path) -> Path:
    return Path(state_path).with_name("kids-sonos-alarms.json")


def load_owned_alarms(path) -> dict:
    """Room key -> the alarm this job owns there: {"id", "from", "at"}, or {"creating": time}."""
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}
    except (OSError, ValueError):
        data = None
    if not isinstance(data, dict):
        raise SonosError("the sonos alarm record is unreadable, so no alarm is changed")
    return data


def alarm_text(want: dict) -> str:
    if want["Enabled"] == "0":
        return "off"
    return "on %s %s" % (want["StartLocalTime"][:5], want["Recurrence"])


def sync_room_alarm(sp: Speaker, template: dict, alarm_time: Optional[dt.time], day: dt.date,
                    record_path, configured_id: Optional[str] = None, now: Optional[dt.datetime] = None) -> str:
    """Make the room's owned alarm right for `day`: on at alarm_time for that weekday only, or off (None).

    The owned alarm is configured_id, else the ID saved in the record, else
    the backup's alarm ID if that alarm is in this room (and is then saved).
    An owned alarm that is gone raises SonosError; nothing is created then.
    Only while no alarm is owned, and only for an "on", is one created from
    the backup; its ID is saved (intent first, so a lost answer never makes a
    second). Only Enabled, StartLocalTime and Recurrence change. Nothing is
    written when it already matches. Every write is re-read and checked.
    """
    if alarm_time is None:
        want = {"Enabled": "0"}
    else:
        want = {"Enabled": "1", "StartLocalTime": alarm_time.strftime("%H:%M:00"), "Recurrence": "ON_" + sonos_day(day)}
    record = load_owned_alarms(record_path)
    entry = record.get(sp.key) if isinstance(record.get(sp.key), dict) else {}
    stamp = (now or dt.datetime.now().astimezone()).isoformat(timespec="seconds")
    if entry.get("creating") and not configured_id:
        raise SonosError("%s: an alarm create started %s was never confirmed; check the room's alarms and "
                         "set alarm_id in the local config" % (sp.key, entry["creating"]))
    owned = configured_id or (str(entry["id"]) if entry.get("id") else None)
    alarms = sp.list_alarms()
    if owned:
        current = room_alarm(alarms, owned, template)
        if current is None:
            raise SonosError("%s: alarm %s that this job owns is gone from the room; not creating another"
                             % (sp.key, owned))
    else:
        current = room_alarm(alarms, template["ID"], template)
        if current is not None:
            record[sp.key] = {"id": template["ID"], "from": "backup", "at": stamp}
            save_state(record_path, record)
    if current is None and alarm_time is None:
        return "no alarm, so nothing to turn off"
    if current is not None and all(current.get(k) == v for k, v in want.items()):
        return "already " + alarm_text(dict(current, **want))
    if current is None:
        fields = {f: template[f] for f in ALARM_FIELDS}
        fields.update(want)
        record[sp.key] = {"creating": stamp}
        save_state(record_path, record)
        target_id, verb = sp.create_alarm(fields), "created from the backup"
        if not target_id.isdigit():
            raise SonosError("%s: CreateAlarm gave no alarm ID" % sp.key)
        record[sp.key] = {"id": target_id, "from": "created", "at": stamp}
        save_state(record_path, record)
    else:
        fields = {f: current.get(f, "") for f in ALARM_FIELDS}
        fields.update(want)
        target_id, verb = current["ID"], "updated"
        sp.update_alarm(dict(fields, ID=target_id))
    after = room_alarm(sp.list_alarms(), target_id, template)
    if after is None or any(after.get(k) != v for k, v in want.items()):
        raise SonosError("%s: alarm %s, but the re-read does not match" % (sp.key, verb))
    return "%s (ID %s), re-read: %s" % (verb, target_id, alarm_text(after))


def sonos_state_path(args) -> Path:
    return Path(args.state).with_name("kids-sonos-state.json")


def load_sonos_state(path, day: dt.date):
    """Return (state, damaged), as load_state does: damaged means treated as all done today."""
    try:
        state = json.loads(Path(path).read_text(encoding="utf-8"))
    except FileNotFoundError:
        state = None
    except (OSError, ValueError):
        state = False
    if state is None or (isinstance(state, dict) and state.get("date") != day.isoformat()):
        return {"date": day.isoformat(), "sync": {}, "check": {}}, False
    if (isinstance(state, dict) and isinstance(state.get("sync"), dict)
            and isinstance(state.get("check"), dict)):
        return state, False
    rooms = list(TVS)
    return {"date": day.isoformat(), "note": "state file was unreadable; nothing done",
            "sync": {k: {"done": "unknown"} for k in rooms}, "check": {k: "unknown" for k in rooms}}, True


def room_is_playing(sp: Speaker, log: Callable, timeout: float = SONOS_POLL_TIMEOUT) -> bool:
    """One quick read of the room's transport state; a failed read counts as not playing (and is logged)."""
    try:
        return sp.transport_state(timeout) == "PLAYING"
    except SonosError as exc:
        log("%s: sonos state not read: %s" % (sp.key, exc))
        return False


def play_silent_room(sp: Speaker, now: dt.datetime, alert_path, log: Callable, reads: int = 0,
                     play: bool = True) -> int:
    """The room never played from 1 minute before alarm to 2 minutes after: send Play once
    (unless the play check is off) and alert either way."""
    missed = "room did not play in the %d min after alarm (%d reads, none playing)" % (
        SONOS_CHECK_AFTER.seconds // 60, reads)
    if not play:
        write_alert(alert_path, now.date(), sp.key, "sonos", missed + "; play_check is off, so no Play sent", now, log)
        return 1
    try:
        sp.play()
        time.sleep(SONOS_PLAY_SETTLE_SECONDS)
        after = sp.transport_state()
        error = "%s; Play sent, now %s" % (missed, after or "unknown")
        failed = 0 if after == "PLAYING" else 1
    except SonosError as exc:
        error, failed = "%s; %s" % (missed, exc), 1
    write_alert(alert_path, now.date(), sp.key, "sonos", error, now, log)
    return failed


def check_done(entry) -> bool:
    """A room's morning check is settled: ok, play_sent, alerted (or "unknown" from a damaged file).
    A {"watch": ..., "reads": n} entry is a watch still going."""
    return bool(entry) and not (isinstance(entry, dict) and set(entry) <= {"watch", "reads"})


def watch_rooms(keys: List[str], speaker: Callable, state: dict, state_path, now: dt.datetime,
                watch_to: dt.datetime, log: Callable, poll_from: Optional[float]) -> None:
    """Read each room's transport state; any PLAYING marks it OK for the day.

    Without poll_from, one read per room. With it (the monotonic time `now` was
    read), keep reading every SONOS_POLL_SECONDS while some room is unsettled,
    until watch_to. Each read gives up after SONOS_POLL_TIMEOUT, and a round of
    reads starts only if it can end (every pending room timing out) within
    SONOS_TICK_BUDGET of poll_from, so a slow TV part or silent speakers never
    push the watch past it. The read count is kept in the state, so the watch
    carries across ticks."""
    pending = list(keys)
    sp = {key: speaker(key) for key in keys}
    logged = set()

    def once(message):  # a room that does not answer is logged once per tick, not every 5 s
        key = message.split(":")[0]
        if key not in logged:
            logged.add(key)
            log(message)

    def round_fits(after: float = 0.0) -> bool:
        return time.monotonic() + after - poll_from + len(pending) * SONOS_POLL_TIMEOUT <= SONOS_TICK_BUDGET

    while pending:
        if poll_from is not None and not round_fits():
            break
        wall = now if poll_from is None else now + dt.timedelta(seconds=time.monotonic() - poll_from)
        for key in list(pending):
            if room_is_playing(sp[key], once):
                state["check"][key] = {"ok": wall.isoformat()}
                pending.remove(key)
                save_state(state_path, state)
                log("%s: sonos playing after alarm" % key)
            else:
                entry = state["check"].setdefault(key, {"watch": wall.isoformat()})
                entry["reads"] = entry.get("reads", 0) + 1
        if not pending or poll_from is None:
            break
        if not round_fits(SONOS_POLL_SECONDS) or wall + dt.timedelta(seconds=SONOS_POLL_SECONDS) >= watch_to:
            break
        time.sleep(SONOS_POLL_SECONDS)
    if pending:
        save_state(state_path, state)


def sonos_tick(schedule: dict, now: dt.datetime, state_path, alert_path, log: Callable,
               dry_run: bool = False, report: Optional[Callable] = None,
               speaker: Optional[Callable] = None, poll_from: Optional[float] = None) -> int:
    """The Sonos part of a tick. Returns the number of failed steps; never raises.

    Morning, on a run day: from SONOS_WATCH_BEFORE before alarm until
    SONOS_CHECK_AFTER after it, watch each room's transport state (watch_rooms:
    every SONOS_POLL_SECONDS for the rest of the tick when poll_from is given,
    after the TV part). Any PLAYING reading marks the room OK and leaves it
    alone for the day, even a short play that stopped. Each room holds its own
    lock (kids-tv-sonos-<key>.lock) while it is watched or played; a locked
    room is skipped that tick. On the first tick at or after alarm +
    SONOS_CHECK_AFTER (before ON_GRACE), a room never seen playing gets one
    last read, then one Play (only if play_check, default on) and an alert.
    Evening: from SONOS_SYNC_AT, once per room per day, set each room's alarm
    for tomorrow (sync_room_alarm): on at tomorrow's resolved alarm
    (resolved_day_times) if tomorrow is a run day (is_run_day: schedule,
    run-days file and skip list), off if not. If
    tomorrow cannot be decided (for example the run-days file is stale), the
    alarm is left as it is and retried each tick until SONOS_SYNC_GIVE_UP,
    then an alert is written. A times file that exists but cannot be trusted
    is not that path: one alert for tomorrow, and tomorrow's alarms are turned
    off. A failed sync is retried on later ticks, up to
    MAX_ATTEMPTS, with an alert on the first failure.
    """
    if not sonos_config:
        return 0
    rooms = sonos_config["rooms"]
    report = report or (lambda message: log("ERROR: " + message))
    speaker = speaker or (lambda key: Speaker(key, rooms[key]["ip"]))
    day = now.date()
    state, damaged = load_sonos_state(state_path, day)
    failures = 0
    try:
        if damaged:
            if not dry_run:
                save_state(state_path, state)
                report("sonos state file is unreadable, so no Sonos step runs today")
            return 0 if dry_run else 1
        try:
            plan = plan_for(schedule, day, now, log=log, alert_path=alert_path)
        except ScheduleError:
            plan = None  # the TV part reports today's schedule errors
        if plan:
            alarm_at = dt.datetime.combine(day, plan["on"], tzinfo=now.tzinfo)
            if alarm_at - SONOS_WATCH_BEFORE <= now < alarm_at + ON_GRACE:
                failures += sonos_morning(alarm_at, now, state, state_path, alert_path, log, dry_run,
                                          speaker, poll_from)
        if now.time() >= SONOS_SYNC_AT:
            failures += sonos_evening_sync(schedule, now, state, state_path, alert_path, log, dry_run, speaker)
    except StateError as exc:
        report("sonos: %s, so no Sonos step runs" % exc)
        return failures + 1
    except (SonosError, http.client.HTTPException, OSError) as exc:  # a last guard: never break the tick
        report("sonos: %s" % redact_ips(describe_error(exc)))
        return failures + 1
    return failures


def sonos_morning(alarm_at, now, state, state_path, alert_path, log, dry_run, speaker, poll_from) -> int:
    watch_to = alarm_at + SONOS_CHECK_AFTER
    keys = [k for k in sonos_config["rooms"] if not check_done(state["check"].get(k))]
    if dry_run:
        for key in keys:
            print("%s: would check the Sonos room is playing" % key)
        return 0
    failures = 0
    with contextlib.ExitStack() as locks:
        held = []
        for key in keys:
            if locks.enter_context(tv_lock(Path(state_path).parent, "sonos-" + key)):
                held.append(key)
            else:
                log("%s: another kids-tv command is watching this room; skipped this tick" % key)
        if now < watch_to:
            watch_rooms(held, speaker, state, state_path, now, watch_to, log, poll_from)
            return 0
        for key in held:  # the window is over: one last read, then Play and alert if never seen playing
            sp = speaker(key)
            reads = (state["check"].get(key) or {}).get("reads", 0)
            if room_is_playing(sp, log):
                state["check"][key] = {"ok": now.isoformat()}
                save_state(state_path, state)
                log("%s: sonos playing after alarm" % key)
                continue
            play = sonos_config.get("play_check", True)
            state["check"][key] = {"play_sent" if play else "alerted": now.isoformat(), "reads": reads + 1}
            save_state(state_path, state)
            failures += play_silent_room(sp, now, alert_path, log, reads + 1, play)
    return failures


def sonos_evening_sync(schedule, now, state, state_path, alert_path, log, dry_run, speaker) -> int:
    rooms = sonos_config["rooms"]
    pending = [k for k in rooms if not state["sync"].get(k, {}).get("done")
               and state["sync"].get(k, {}).get("tries", 0) < MAX_ATTEMPTS]
    if not pending:
        return 0
    day = now.date()
    tomorrow = day + dt.timedelta(days=1)
    try:
        # Same check as the morning. A bad times file alerts now, for tomorrow.
        # Tomorrow's alarms are then turned off, so last week's repeat cannot fire.
        resolved_day_times(schedule, tomorrow, now=now, log=log, alert_path=alert_path)
    except TimesError:
        plan = None
    else:
        try:
            plan = plan_for(schedule, tomorrow, now, log=log, alert_path=alert_path)
        except TimesError:
            plan = None
        except ScheduleError as exc:
            give_up = now.time() >= SONOS_SYNC_GIVE_UP
            for key in pending:
                if dry_run:
                    print("%s: would leave the Sonos alarm unchanged: %s" % (key, exc))
                    continue
                st = state["sync"].setdefault(key, {})
                if not give_up:
                    if not st.get("undecided"):  # logged once; retried quietly each tick until SONOS_SYNC_GIVE_UP
                        st["undecided"] = now.isoformat()
                        save_state(state_path, state)
                        log("%s: cannot tell yet whether %s runs (%s); alarm unchanged, retrying until %s"
                            % (key, tomorrow.isoformat(), exc, hm(SONOS_SYNC_GIVE_UP)))
                    continue
                state["sync"][key] = dict(st, done=now.isoformat(), result="left unchanged")
                save_state(state_path, state)
                write_alert(alert_path, day, key, "sonos-sync",
                            "cannot tell whether %s runs (%s) by %s; alarm left unchanged"
                            % (tomorrow.isoformat(), exc, hm(SONOS_SYNC_GIVE_UP)), now, log)
            return len(pending) if give_up and not dry_run else 0
    alarm_time = plan["on"] if plan else None
    failures = 0
    for key in pending:
        if dry_run:
            print("%s: would set the Sonos alarm for %s: %s" % (key, tomorrow.isoformat(),
                                                               "on " + hm(alarm_time) if alarm_time else "off"))
            continue
        st = state["sync"].setdefault(key, {})
        st["tries"] = st.get("tries", 0) + 1
        save_state(state_path, state)
        try:
            template = load_alarm_templates(sonos_config["backup"]).get(rooms[key]["room"])
            if template is None:
                raise SonosError("%s: the sonos alarm backup has no alarm for this room" % key)
            result = sync_room_alarm(speaker(key), template, alarm_time, tomorrow, sonos_alarms_path(state_path),
                                     rooms[key].get("alarm_id"), now=now)
        except SonosError as exc:
            failures += 1
            log("%s: sonos alarm for %s failed, try %d of %d: %s" % (key, tomorrow.isoformat(), st["tries"],
                                                                    MAX_ATTEMPTS, exc))
            if st["tries"] == 1:
                write_alert(alert_path, day, key, "sonos-sync", str(exc), now, log)
            save_state(state_path, state)
            continue
        st["done"] = now.isoformat()
        st["result"] = result
        save_state(state_path, state)
        log("%s: sonos alarm for %s: %s" % (key, tomorrow.isoformat(), result))
    return failures


# ------------------------------------------------------------------ netcheck
#
# Open one TCP connection to every port the job uses and close it at once; no
# TV or speaker is asked to do anything. Run from launchd right after a login
# (see README), it shows whether this Python may reach the local network. macOS
# Local Network privacy refuses a blocked process at once with "No route to
# host" (EHOSTUNREACH), so every address failing that way, with none reachable,
# is reported as that permission being blocked. A mix means some devices are
# down or moved, and each is named.

NETCHECK_TIMEOUT = 3
NETCHECK_RETRY_SECONDS = 10
BLOCKED_CAUSE = "Local Network permission blocked"


def probe(host: str, port: int, timeout: float = NETCHECK_TIMEOUT) -> str:
    """"ok", or why a TCP connection failed: "no route", "network unreachable", "host down",
    "refused", "timed out", or the error named."""
    try:
        socket.create_connection((host, port), timeout=timeout).close()
        return "ok"
    except ConnectionRefusedError:
        return "refused"
    except socket.timeout:
        return "timed out"
    except OSError as exc:
        named = {errno.EHOSTUNREACH: "no route", errno.ENETUNREACH: "network unreachable",
                 errno.EHOSTDOWN: "host down"}
        return named.get(exc.errno) or redact_ips(describe_error(exc).replace(host, "<ip>"))


def netcheck_targets(config_dir) -> List[tuple]:
    """(key, what, host, port) for each TV's Cast, Cast info and SmartCast ports and each Sonos room.
    A TV whose env file cannot be read is (key, what, None, error)."""
    targets = []
    for name in TVS:
        try:
            ip = Tv(name, config_dir)._ip
        except TvError as exc:
            targets.append((name, "config", None, str(exc)))
            continue
        for what, port in (("cast", CAST_PORT), ("cast-info", CAST_INFO_PORT), ("smartcast", VIZIO_PORT)):
            targets.append((name, what, ip, port))
    for key, room in (sonos_config or {}).get("rooms", {}).items():
        targets.append((key, "sonos", room["ip"], SONOS_PORT))
    return targets


def netcheck(targets: List[tuple], alert_path, log: Callable, now: dt.datetime, settle: float = 0,
             check: Optional[Callable] = None) -> int:
    """Probe every target; retry the failing ones every NETCHECK_RETRY_SECONDS for up to `settle` seconds
    (a network still coming up after login). Logs one line, alerts, returns the number still failing.

    Every probed target "no route" (none ok): one alert, tv "all", naming
    BLOCKED_CAUSE. Otherwise one alert per key with failures, naming each.
    """
    check = check or probe
    results = {}
    for key, what, host, port in targets:
        results[(key, what)] = check(host, port) if host else "not checked: %s" % port
    deadline = time.monotonic() + settle
    while time.monotonic() < deadline and any(r != "ok" and not r.startswith("not checked")
                                              for r in results.values()):
        time.sleep(NETCHECK_RETRY_SECONDS)
        for key, what, host, port in targets:
            if host and results[(key, what)] != "ok":
                results[(key, what)] = check(host, port)
    ports = {(key, what): port for key, what, host, port in targets if host}
    text = {k: "%s:%s %s" % (k[1], ports[k], r) if k in ports else "%s %s" % (k[1], r) for k, r in results.items()}
    log("netcheck: " + ", ".join("%s %s" % (k[0], text[k]) for k in results))
    failing = [k for k, r in results.items() if r != "ok"]
    if not failing:
        # The healthcheck looks for this line. It is written only when every
        # expected target is ok. Without Sonos that is 6 (2 TVs x 3 ports).
        log("%d targets ok" % len(results))
        return 0
    probed = [r for k, r in results.items() if k in ports]
    if probed and all(r == "no route" for r in probed):
        write_alert(alert_path, now.date(), "all", "netcheck",
                    "%s: every connection failed at once with no route to host (%s)"
                    % (BLOCKED_CAUSE, ", ".join("%s %s" % (k[0], text[k]) for k in failing)), now, log)
        return len(failing)
    for key in dict.fromkeys(k[0] for k in failing):
        write_alert(alert_path, now.date(), key, "netcheck",
                    "unreachable: " + ", ".join(text[k] for k in failing if k[0] == key), now, log)
    return len(failing)


# ------------------------------------------------------------------ healthcheck
#
# A local stand-in for the old alert-check routine. It reads logs, state, the
# run-days file, and the kids-tv job plist. It never opens a TV or a speaker,
# and it never reads ~/.config/vizio. Every run also GETs
# http://127.0.0.1:8780/schedule.json. A miss is a failure on the same status
# file and webhook, including when no TV slot is due. The 5-minute job is that
# schedule. A later healthy netcheck resolves open
# netcheck alerts, and a later successful Sonos sync resolves that room's open
# sonos-sync alert. Resolved alerts stay in the file with the time and the
# reason. The ack file is not written. Morning slots are due from
# resolved_day_times: on at alarm + ON_CHECK_AFTER, off at leaveBy + OFF_GRACE,
# each once per day. Evening is a separate 20:45 run.

HEALTH_PROBLEM_WINDOW = dt.timedelta(hours=2)
HEALTH_EVENING = dt.time(20, 45)
HELPER_EXE = "Applications/MorningBoardTVHelper.app/Contents/MacOS/kids-tv-helper"
_TARGETS_OK = re.compile(r"^[1-9]\d* targets ok$")
HEALTH_SLOTS = ("morning-on", "morning-off", "evening")
BROKEN_TIMES_REASON = "not a run day, alert already sent"
_LOG_LINE = re.compile(r"^(\d{4}-\d{2}-\d{2}) (\d{2}:\d{2}:\d{2}) (.*)$")
_SYNC_LINE = re.compile(r"^(\S+): sonos alarm for (\d{4}-\d{2}-\d{2}): (.+)$")
_TV_PHRASE = {"on": "power on sent", "cast": "cast sent", "off": "power off sent"}
_TV_STATE_KEY = {"on": "power_on_done", "cast": "cast_done", "off": "off_done"}


def read_stamp_lines(path, zone) -> Optional[List[tuple]]:
    """(aware stamp, message, raw line) for each timestamped line, or None if the file is missing."""
    try:
        text = Path(path).read_text(encoding="utf-8")
    except OSError:
        return None
    rows = []
    for raw in text.splitlines():
        match = _LOG_LINE.match(raw)
        if not match:
            continue
        stamp = dt.datetime.strptime(match.group(1) + " " + match.group(2), "%Y-%m-%d %H:%M:%S")
        rows.append((stamp.replace(tzinfo=zone), match.group(3), raw))
    return rows


def _problem_line(message: str) -> bool:
    lowered = message.lower()
    return ("alert:" in lowered or "error" in lowered or "no route to host" in lowered
            or "local network" in lowered)


def _failure_recovered(message: str, later) -> bool:
    """A retry line is not a failure once that TV's step has succeeded.

    The job logs URLError and "No route to host" while it is still trying.
    The final "power on sent" or "cast sent" line is the result.
    """
    match = re.match(r"ALERT: ([^:]+): ([a-z-]+):", message)
    if not (match and match.group(1) in TVS and match.group(2) in SENT_TEXT):
        match = re.match(r"([^:]+): (on|cast|off) failed\b", message)
        if not (match and match.group(1) in TVS):
            return False
    phrase = "%s: %s" % (match.group(1), SENT_TEXT[match.group(2)])
    return any(row[1] == phrase for row in later)


def _times_alert_line(message: str) -> bool:
    """The one alert resolved_day_times already sent for a broken times file."""
    lowered = message.lower()
    return "times override file" in lowered or lowered.startswith("alert: schedule:")


def netcheck_line_ok(message: str) -> bool:
    """True when every expected target is ok, whatever that count is.

    The helper logs "N targets ok" only when none of the targets it probed failed.
    N is 6 without Sonos and 8 with the two rooms. A detail line is ok when every
    listed target ends in ok.
    """
    text = message.strip()
    if _TARGETS_OK.fullmatch(text):
        return True
    if not text.startswith("netcheck:"):
        return False
    parts = [part.strip() for part in text[len("netcheck:"):].split(",") if part.strip()]
    return bool(parts) and all(part.endswith(" ok") for part in parts)


def load_ran_slots(path, day: dt.date) -> List[str]:
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    if not isinstance(data, dict) or data.get("date") != day.isoformat() or not isinstance(data.get("slots"), list):
        return []
    return [slot for slot in data["slots"] if slot in HEALTH_SLOTS]


def save_ran_slots(path, day: dt.date, slots: List[str]) -> None:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    payload = {"date": day.isoformat(), "slots": [slot for slot in HEALTH_SLOTS if slot in set(slots)]}
    tmp.write_text(json.dumps(payload, indent=1) + "\n", encoding="utf-8")
    os.replace(tmp, path)


def times_file_broken(schedule: dict, day: dt.date, now: dt.datetime) -> bool:
    """True when times.json exists but resolved_day_times refuses it.

    The refusal already recorded one alert. Calling this again does not add another.
    """
    try:
        resolved_day_times(schedule, day, now=now)
    except TimesError:
        return True
    return False


def morning_slots_due(now: dt.datetime, schedule: dict, ran_slots: List[str]) -> List[str]:
    """Morning checks due now and not already run today. Evening is not decided here.

    On is due at alarm + ON_CHECK_AFTER. Off is due at leaveBy + OFF_GRACE.
    Times come from resolved_day_times(schedule, day). Saturday and Sunday stay
    off. A broken times file is not a run day. A day that is not a run day has
    nothing due. A run-days error is not a due check: the TVs would have stayed
    off, and the evening run flags the error line.
    """
    day = now.date()
    if day.weekday() >= 5:
        return []
    try:
        times = resolved_day_times(schedule, day, now=now)
    except TimesError:
        return []
    if not times:
        return []
    try:
        runs = is_run_day(schedule, day, now=now)
    except (RunDaysError, ScheduleError):
        return []
    if not runs:
        return []
    due = []
    on_at = dt.datetime.combine(day, times["alarm"], tzinfo=now.tzinfo) + ON_CHECK_AFTER
    off_at = dt.datetime.combine(day, times["leaveBy"], tzinfo=now.tzinfo) + OFF_GRACE
    if now >= on_at and "morning-on" not in ran_slots:
        due.append("morning-on")
    if now >= off_at and "morning-off" not in ran_slots:
        due.append("morning-off")
    return due


def _json_object(path):
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def _not_before_ok(stamp: dt.datetime, not_before: Optional[dt.datetime]) -> bool:
    """True when a stamp is at or after the alarm. No alarm bound means any stamp."""
    if not_before is None:
        return True
    if stamp.tzinfo is None:
        stamp = stamp.replace(tzinfo=not_before.tzinfo)
    return stamp >= not_before


def _tv_evidence(lines, state, day: dt.date, name: str, step: str, not_before: Optional[dt.datetime] = None):
    phrase = _TV_PHRASE[step]
    if lines:
        for stamp, message, raw in lines:
            if not _not_before_ok(stamp, not_before):
                continue
            if stamp.date() == day and message == "%s: %s" % (name, phrase):
                return raw
    if state and state.get("date") == day.isoformat():
        tvs = state.get("tvs") if isinstance(state.get("tvs"), dict) else {}
        value = (tvs.get(name) or {}).get(_TV_STATE_KEY[step]) if isinstance(tvs.get(name), dict) else None
        if isinstance(value, str) and value not in ("", "unknown"):
            if not_before is not None:
                try:
                    done = dt.datetime.fromisoformat(value)
                except ValueError:
                    return None
                if not _not_before_ok(done, not_before):
                    return None
            return "state: %s %s %s" % (name, _TV_STATE_KEY[step], value)
    return None


def _sonos_morning_evidence(lines, sonos_state, day: dt.date, key: str, not_before: Optional[dt.datetime] = None):
    if lines:
        for stamp, message, raw in lines:
            if stamp.date() != day or not _not_before_ok(stamp, not_before):
                continue
            if message == "%s: sonos playing after alarm" % key:
                return raw
            if message.startswith("ALERT: %s:" % key) and "; Play sent" in message:
                return raw
    if sonos_state and sonos_state.get("date") == day.isoformat():
        entry = (sonos_state.get("check") or {}).get(key) if isinstance(sonos_state.get("check"), dict) else None
        if isinstance(entry, dict) and ("ok" in entry or "play_sent" in entry):
            which = "ok" if "ok" in entry else "play_sent"
            if not_before is not None:
                raw_when = entry.get(which)
                try:
                    done = dt.datetime.fromisoformat(raw_when) if isinstance(raw_when, str) else None
                except ValueError:
                    done = None
                if done is None or not _not_before_ok(done, not_before):
                    return None
            return "state: %s check %s" % (key, which)
    return None


def _sync_result(lines, sonos_state, day: dt.date, tomorrow: dt.date, key: str):
    found = None
    if lines:
        for stamp, message, raw in lines:
            if stamp.date() != day:
                continue
            match = _SYNC_LINE.match(message)
            if match and match.group(1) == key and match.group(2) == tomorrow.isoformat():
                found = (match.group(3), raw)
    if found:
        return found
    if sonos_state and sonos_state.get("date") == day.isoformat():
        sync = sonos_state.get("sync") if isinstance(sonos_state.get("sync"), dict) else {}
        entry = sync.get(key) if isinstance(sync.get(key), dict) else {}
        if entry.get("done") and isinstance(entry.get("result"), str):
            return entry["result"], "state: %s sync %s" % (key, entry["result"])
    return None, None


def _sync_matches(result: str, alarm_time: Optional[dt.time], day: dt.date) -> bool:
    if alarm_time is None:
        text = result.split("re-read:")[-1].strip() if "re-read:" in result else result
        if text.startswith("already "):
            text = text[len("already "):]
        return text == "off" or result.startswith("no alarm, so nothing to turn off")
    phrase = "on %s ON_%s" % (alarm_time.strftime("%H:%M"), sonos_day(day))
    final = result.split("re-read:")[-1] if "re-read:" in result else result
    return phrase in final


def _unacked_alerts(alert_path):
    alerts = read_alerts(alert_path)
    try:
        acked = json.loads(alert_ack_path(alert_path).read_text(encoding="utf-8")).get("acked", {})
    except (OSError, ValueError, AttributeError):
        acked = {}
    if not isinstance(acked, dict):
        acked = {}
    return [item for item in alerts if alert_id(item) not in acked]


def _boot_time(override, zone):
    if override:
        stamp = dt.datetime.fromisoformat(override)
        return stamp if stamp.tzinfo else stamp.replace(tzinfo=zone)
    try:
        out = subprocess.check_output(["/usr/sbin/sysctl", "-n", "kern.boottime"], text=True, timeout=2)
        match = re.search(r"sec = (\d+)", out)
        if match:
            return dt.datetime.fromtimestamp(int(match.group(1)), tz=zone)
    except (OSError, subprocess.SubprocessError, ValueError, TypeError):
        pass
    try:
        for line in Path("/proc/stat").read_text(encoding="utf-8").splitlines():
            if line.startswith("btime "):
                return dt.datetime.fromtimestamp(int(line.split()[1]), tz=zone)
    except (OSError, ValueError, IndexError):
        pass
    return None


def _common_findings(now, zone, args, ignore_times_alert: bool = False) -> tuple:
    """Findings that apply to every check that actually runs. (problems, evidence).

    No check requires the log to have been written in the last few minutes.
    The job writes only when it acts. The on check looks for today's power-on,
    cast, and Sonos lines from after the alarm.
    """
    problems, evidence = [], []
    lines = read_stamp_lines(args.log, zone)
    if not lines:
        problems.append("the morning-board log has not been written")
    else:
        flagged = 0
        for index, (stamp, message, raw) in enumerate(lines):
            if ignore_times_alert and _times_alert_line(message):
                continue
            if stamp < now - HEALTH_PROBLEM_WINDOW or stamp > now or not _problem_line(message):
                continue
            if _failure_recovered(message, lines[index + 1:]):
                continue
            flagged += 1
            if flagged <= 20:
                problems.append(message)
                evidence.append(raw)
        if flagged > 20:
            problems.append("%d more matching log lines in the last 2 hours" % (flagged - 20))
    boot = _boot_time(args.boot, zone)
    net_lines = read_stamp_lines(args.netcheck_log, zone)
    if boot is None:
        problems.append("the last boot time could not be read, so the helper netcheck was not judged")
    else:
        after = [row for row in (net_lines or []) if row[0] >= boot]
        if not after:
            problems.append("no helper netcheck line since the last boot")
        elif not netcheck_line_ok(after[-1][1]):
            problems.append("the latest helper netcheck line since boot does not say every target is ok")
            evidence.append(redact_ips(after[-1][2]))
        else:
            evidence.append(after[-1][2])
    expected = str(HOME / HELPER_EXE)
    try:
        job = plistlib.loads(Path(args.job_plist).read_bytes())
        arguments = job.get("ProgramArguments") if isinstance(job, dict) else None
        got = arguments[0] if isinstance(arguments, list) and arguments else ""
    except (OSError, ValueError, plistlib.InvalidFileException, TypeError):
        got = ""
        problems.append("the kids-tv job plist could not be read")
    if got and got != expected:
        problems.append("the kids-tv job ProgramArguments start with %s, not %s" % (got, expected))
        evidence.append("ProgramArguments[0] = " + got)
    elif got == expected:
        evidence.append("ProgramArguments[0] = " + got)
    return problems, evidence


def _morning_run(schedule, day, now) -> Optional[bool]:
    """True, False, or None when the run-days file cannot be trusted."""
    try:
        return is_run_day(schedule, day, now=now)
    except (RunDaysError, ScheduleError):
        return None


def _evaluate_slot(slot: str, now, schedule, lines, state, sonos_state, broken: bool = False) -> tuple:
    """(problems, evidence, plain reason) for one slot. Shared findings are added by the caller."""
    day = now.date()
    problems, evidence = [], []
    if slot in ("morning-on", "morning-off"):
        if broken:
            return [], [BROKEN_TIMES_REASON], BROKEN_TIMES_REASON
        runs = _morning_run(schedule, day, now)
        if runs is None:
            problems.append("today's run day could not be read, so the morning was not confirmed")
            return problems, evidence, ""
        if not runs:
            evidence.append("%s is not a run day, so the TVs stay off" % day.isoformat())
            return problems, evidence, "Today is not a run day, so the TVs were not expected on."
        alarm_at = None
        if slot == "morning-on":
            try:
                times = resolved_day_times(schedule, day, now=now)
            except TimesError:
                times = None
            if times:
                alarm_at = dt.datetime.combine(day, times["alarm"], tzinfo=now.tzinfo)
        for name in TVS:
            if slot == "morning-on":
                turned_on = _tv_evidence(lines, state, day, name, "on", alarm_at)
                cast = _tv_evidence(lines, state, day, name, "cast", alarm_at)
                if not turned_on:
                    problems.append("%s did not turn on" % name)
                else:
                    evidence.append(turned_on)
                if not cast:
                    problems.append("%s did not cast" % name)
                else:
                    evidence.append(cast)
            else:
                turned_off = _tv_evidence(lines, state, day, name, "off")
                if not turned_off:
                    problems.append("%s did not go off" % name)
                else:
                    evidence.append(turned_off)
        if slot == "morning-off":
            return problems, evidence, "" if problems else "Both TVs went off."
        if sonos_config:
            missing = [key for key in TVS if key not in sonos_config["rooms"]]
            if missing:
                problems.append("Sonos config has no " + ", ".join(missing))
            for key in sonos_config["rooms"]:
                found = _sonos_morning_evidence(lines, sonos_state, day, key, alarm_at)
                if not found:
                    problems.append("%s alarm did not fire and Play was not sent" % key)
                else:
                    evidence.append(found)
            if problems:
                return problems, evidence, ""
            names = " and ".join(sonos_config["rooms"])
            return problems, evidence, "Both TVs turned on and cast, and %s fired or were sent Play." % names
        evidence.append("Sonos is off, so the alarms were not checked.")
        return problems, evidence, "" if problems else "Both TVs turned on and cast."
    tomorrow = day + dt.timedelta(days=1)
    try:
        tomorrow_runs = is_run_day(schedule, tomorrow, now=now)
        tomorrow_error = None
    except (RunDaysError, ScheduleError) as exc:
        tomorrow_runs, tomorrow_error = None, str(exc)
    if not sonos_config:
        if broken:
            evidence.append(BROKEN_TIMES_REASON)
        elif tomorrow_error:
            problems.append("Sonos is off and tomorrow could not be read: " + tomorrow_error)
        elif tomorrow_runs:
            problems.append("Sonos is off, so %s's alarms are not automated" % tomorrow.isoformat())
        else:
            evidence.append("Sonos is off and %s is not a run day" % tomorrow.isoformat())
    else:
        if tomorrow_error:
            problems.append("could not tell whether %s runs: %s" % (tomorrow.isoformat(), tomorrow_error))
            alarm_time = None
        elif broken or not tomorrow_runs:
            # A broken times file does not start tomorrow, and the evening sync turns the alarms off.
            alarm_time = None
        else:
            try:
                times = resolved_day_times(schedule, tomorrow, now=now)
            except TimesError:
                times = None
            alarm_time = times["alarm"] if times else None
            if alarm_time is None:
                problems.append("%s is a run day but has no alarm time" % tomorrow.isoformat())
        for key in sonos_config["rooms"]:
            if tomorrow_error:
                break
            result, raw = _sync_result(lines, sonos_state, day, tomorrow, key)
            if result is None:
                problems.append("%s alarm was not synced tonight" % key)
                continue
            if not _sync_matches(result, alarm_time, tomorrow):
                wanted = "off" if alarm_time is None else "on %s ON_%s" % (
                    alarm_time.strftime("%H:%M"), sonos_day(tomorrow))
                problems.append("%s alarm for %s is %s, wanted %s" % (key, tomorrow.isoformat(), result, wanted))
            evidence.append(raw)
    if not problems and broken:
        reason = BROKEN_TIMES_REASON
    elif not problems and sonos_config:
        names = " and ".join(sonos_config["rooms"])
        reason = "Tonight's sync set %s for %s." % (names, tomorrow.isoformat())
    elif not problems:
        reason = "Evening check found nothing to flag."
    else:
        reason = ""
    return problems, evidence, reason


def _write_status(path, payload: dict) -> None:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(payload, indent=1, sort_keys=True) + "\n", encoding="utf-8")
    os.replace(tmp, path)


def _webhook_url(path):
    """(url or None, key or None, error or None).

    A missing file is no webhook. A mode other than 0600 is not read.
    WEBHOOK_KEY is the bearer token. Callers must not log it.
    """
    path = Path(path)
    if not path.is_file():
        return None, None, None
    if stat.S_IMODE(path.stat().st_mode) != 0o600:
        return None, None, "the webhook file is not chmod 600, so it was not read and nothing was sent"
    url = None
    key = None
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        if "=" in line:
            name, _, value = line.partition("=")
            value = value.strip().strip("\"'")
            if name.strip() in ("WEBHOOK_URL", "URL"):
                url = value or None
            elif name.strip() == "WEBHOOK_KEY" and value:
                key = value
        elif line.startswith("https://") or line.startswith("http://"):
            url = line
    return (url or None), key, None


def _post_json(url: str, payload: dict, key: str) -> None:
    body = json.dumps(payload).encode("utf-8")
    request = urllib.request.Request(
        url, data=body, method="POST",
        headers={"Content-Type": "application/json", "Authorization": "Bearer " + key})
    with urllib.request.urlopen(request, timeout=10) as response:
        response.read()


def _webhook_secrets(url: str, key: str) -> List[str]:
    """Pieces of the webhook that must not be written into a log or the status file."""
    found = []
    if key:
        found.append(key)
        found.append("Bearer " + key)
    if not url:
        return found
    found.append(url)
    parts = urllib.parse.urlsplit(url)
    if parts.username:
        found.append(urllib.parse.unquote(parts.username))
    if parts.password:
        found.append(urllib.parse.unquote(parts.password))
    if parts.netloc:
        found.append(parts.netloc)
    if parts.scheme and parts.netloc:
        found.append("%s://%s" % (parts.scheme, parts.netloc))
    for _name, value in urllib.parse.parse_qsl(parts.query, keep_blank_values=False):
        if value:
            found.append(value)
    return found


def _scrub_secrets(text: str, secrets: List[str]) -> str:
    for secret in sorted({item for item in secrets if item}, key=len, reverse=True):
        text = text.replace(secret, "<redacted>")
    return text


def _webhook_http_note(exc, url: str, key: str) -> str:
    """HTTP status and a short response snippet. The key, the URL, and the request stay out."""
    raw = b""
    try:
        raw = exc.read() or b""
    except Exception:
        raw = b""
    text = raw if isinstance(raw, str) else bytes(raw).decode("utf-8", "replace")
    snippet = _scrub_secrets(" ".join(text.split()), _webhook_secrets(url, key))[:80]
    if snippet:
        return "the webhook was not sent: HTTP %s %s" % (exc.code, snippet)
    return "the webhook was not sent: HTTP %s" % exc.code


def _record_webhook_note(args, payload, evidence, reason, note, log=None) -> None:
    """Save a webhook failure on the status and print it.

    The job log is scanned for the word "error", so a response body is not
    appended there. The missing-key line has no secret and is logged.
    """
    payload["evidence"] = list(evidence) + [note]
    payload["reason"] = reason + "; " + note
    _write_status(args.status, payload)
    print(note)
    if log is not None and note == "webhook key missing":
        log(note)


def _alert_is_resolved(item) -> bool:
    resolved = item.get("resolved") if isinstance(item, dict) else None
    return isinstance(resolved, dict) and bool(resolved.get("at"))


def _alert_opened(item, zone):
    raw = item.get("at") if isinstance(item, dict) else None
    if not isinstance(raw, str) or not raw:
        return None
    try:
        stamp = dt.datetime.fromisoformat(raw)
    except ValueError:
        return None
    if stamp.tzinfo is None:
        stamp = stamp.replace(tzinfo=zone)
    return stamp


def _earliest_after(rows, opened, accept):
    found = None
    for stamp, message, raw in rows or []:
        if stamp <= opened or not accept(message):
            continue
        if found is None or stamp < found[0]:
            found = (stamp, message, raw)
    return found


def _sync_line_ok(message: str, room: str) -> bool:
    match = _SYNC_LINE.match(message)
    return bool(match and match.group(1) == room)


def _acked_alert_ids(alert_path):
    try:
        acked = json.loads(alert_ack_path(alert_path).read_text(encoding="utf-8")).get("acked", {})
    except (OSError, ValueError, AttributeError):
        return set()
    if not isinstance(acked, dict):
        return set()
    return set(acked)


def _resolve_recovered_alerts(alert_path, zone, net_lines, job_lines) -> None:
    """Mark open netcheck and sonos-sync alerts resolved when a later check succeeded.

    Resolved entries stay in the alert file, with the time and the reason.
    Nothing is deleted, and the ack file is not written. A netcheck is healthy
    by the same rule as the rest of this check: every expected target is ok.
    A sonos-sync alert is resolved only for boys-room or girls-room.
    """
    path = Path(alert_path)
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return
    if not isinstance(data, dict) or not isinstance(data.get("alerts"), list):
        return
    acked = _acked_alert_ids(path)
    changed = False
    for item in data["alerts"]:
        if not isinstance(item, dict) or _alert_is_resolved(item) or alert_id(item) in acked:
            continue
        opened = _alert_opened(item, zone)
        if opened is None:
            continue
        step = item.get("step")
        room = item.get("tv")
        if step == "netcheck":
            later = _earliest_after(net_lines, opened, netcheck_line_ok)
            if later is None:
                continue
            text = later[1].strip()
            reason = "later netcheck: " + text if _TARGETS_OK.fullmatch(text) else "later netcheck: every target ok"
        elif step == "sonos-sync" and room in TVS:
            later = _earliest_after(job_lines, opened, lambda message, room=room: _sync_line_ok(message, room))
            if later is None:
                continue
            reason = "later sonos sync for %s succeeded" % room
        else:
            continue
        item["resolved"] = {"at": later[0].isoformat(timespec="seconds"), "reason": reason}
        changed = True
    if not changed:
        return
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps(data, indent=1), encoding="utf-8")
        os.replace(tmp, path)
    except OSError:
        return


BOARD_SCHEDULE_URL = "http://127.0.0.1:8780/schedule.json"
BOARD_SCHEDULE_TIMEOUT = 5
BOARD_SCHEDULE_MAX = 1000000


def board_schedule_problem(opener=None):
    """None when the board serves a schedule, else a short failure string.

    A pass is HTTP 200 and a JSON object with a non-empty days map. A down
    server, any other status, or any other body is a failure. The string is
    stable so the same outage dedupes, and it holds no secret.
    """
    open_url = opener or urllib.request.urlopen
    request = urllib.request.Request(BOARD_SCHEDULE_URL, headers={"Accept": "application/json"})
    try:
        response = open_url(request, timeout=BOARD_SCHEDULE_TIMEOUT)
    except urllib.error.HTTPError as exc:
        return "the board returned HTTP %s" % exc.code
    except Exception:
        return "the board is not answering"
    try:
        status = getattr(response, "status", None)
        if status is None:
            status = getattr(response, "code", 200)
        raw = response.read(BOARD_SCHEDULE_MAX + 1)
    except Exception:
        return "the board is not answering"
    finally:
        close = getattr(response, "close", None)
        if close is not None:
            try:
                close()
            except Exception:
                pass
    if status != 200:
        return "the board returned HTTP %s" % status
    if not isinstance(raw, (bytes, bytearray)) or len(raw) > BOARD_SCHEDULE_MAX:
        return "the board did not return a schedule"
    try:
        data = json.loads(raw.decode("utf-8"))
    except (UnicodeError, ValueError):
        return "the board did not return a schedule"
    days = data.get("days") if isinstance(data, dict) else None
    if not isinstance(days, dict) or not days:
        return "the board did not return a schedule"
    return None


def _sent_path(status_path):
    path = Path(status_path)
    return path.with_name(path.stem + "-sent.json")


def _clear_board_failure_sent(args) -> bool:
    """Drop the dedupe record for a board-only failure. True when one was open."""
    status = _json_object(args.status)
    if not status or status.get("slot") != "board" or status.get("result") != "fail":
        return False
    sent = _sent_path(args.status)
    if sent.exists():
        sent.unlink()
    return True


def _note_board_recovery(args, now) -> None:
    """A quiet tick that finds the board up closes a board-only failure.

    Another slot's status file is left as it was, so a TV result stays put.
    """
    if not _clear_board_failure_sent(args):
        return
    _write_status(args.status, {
        "at": now.isoformat(timespec="seconds"),
        "evidence": [],
        "reason": "The board is answering.",
        "result": "pass",
        "slot": "board",
    })


def _emit_healthcheck(args, log, now, problems, evidence, reasons, slot_name, alert_ids) -> int:
    """Write the status file and, on a new failure, the webhook. Same dedupe as before."""
    result = "fail" if problems else "pass"
    if problems:
        reason = "Failed: " + "; ".join(problems)
    elif reasons:
        reason = " ".join(reasons)
    else:
        reason = "The check passed."
    evidence = [redact_ips(str(item)) for item in evidence]
    reason = redact_ips(reason)
    payload = {"at": now.isoformat(timespec="seconds"), "evidence": evidence, "reason": reason,
               "result": result, "slot": slot_name}
    if alert_ids:
        payload["alert_ids"] = alert_ids
    _write_status(args.status, payload)
    print("healthcheck %s: %s" % (slot_name, result))
    sent_path = _sent_path(args.status)
    if result == "pass":
        if sent_path.exists():
            sent_path.unlink()
        return 0
    fingerprint = hashlib.sha256(json.dumps(
        {"evidence": evidence, "reason": reason, "result": result, "slot": slot_name},
        sort_keys=True).encode("utf-8")).hexdigest()
    previous = _json_object(sent_path) or {}
    if previous.get("fingerprint") == fingerprint:
        return 1
    url, webhook_key, webhook_error = _webhook_url(args.webhook)
    if webhook_error:
        payload["evidence"] = evidence + [webhook_error]
        payload["reason"] = reason + "; " + webhook_error
        _write_status(args.status, payload)
        return 1
    if not url:
        return 1
    if not webhook_key:
        _record_webhook_note(args, payload, evidence, reason, "webhook key missing", log)
        return 1
    body = {"evidence": evidence, "reason": reason, "result": result, "slot": slot_name,
            "alert_ids": alert_ids}
    try:
        _post_json(url, body, webhook_key)
    except urllib.error.HTTPError as exc:
        # Status and a short snippet only. The key, the URL, and the request body stay out.
        _record_webhook_note(args, payload, evidence, reason, _webhook_http_note(exc, url, webhook_key))
        return 1
    except Exception as exc:  # the URL is not included; delivery is retried next time
        _record_webhook_note(args, payload, evidence, reason,
                             "the webhook was not sent: %s" % exc.__class__.__name__)
        return 1
    sent_path.parent.mkdir(parents=True, exist_ok=True)
    tmp = sent_path.with_suffix(".tmp")
    tmp.write_text(json.dumps({"fingerprint": fingerprint, "at": payload["at"]}, indent=1) + "\n", encoding="utf-8")
    os.replace(tmp, sent_path)
    return 1


def _healthcheck_run(args, log) -> int:
    schedule = load_schedule(args.schedule or default_schedule_path())
    zone = schedule_zone(schedule)
    if args.now:
        now = dt.datetime.fromisoformat(args.now)
        now = now if now.tzinfo else now.replace(tzinfo=zone)
    else:
        now = dt.datetime.now(zone)
    auto = not args.slot
    ran_slots = load_ran_slots(args.ran, now.date()) if auto else []
    # Evening matches the sync, which alerts for tomorrow. Morning alerts for today.
    # One call per run, so a later tick does not add a second alert for the same morning.
    probe = now.date() + dt.timedelta(days=1) if args.slot == "evening" else now.date()
    broken = times_file_broken(schedule, probe, now)
    board_problem = board_schedule_problem()
    if auto and broken and not board_problem:
        # The interval job asks again every few minutes. The alert is already recorded.
        # This pass does not POST and does not write another alert.
        # A board that is up again clears only a board-only dedupe record.
        _clear_board_failure_sent(args)
        _write_status(args.status, {"at": now.isoformat(timespec="seconds"), "evidence": [],
                                    "reason": BROKEN_TIMES_REASON, "result": "pass", "slot": "auto"})
        print("healthcheck: " + BROKEN_TIMES_REASON)
        return 0
    if auto:
        slots = morning_slots_due(now, schedule, ran_slots)
        if not slots:
            if board_problem:
                return _emit_healthcheck(args, log, now, [board_problem], [], [], "board", [])
            _note_board_recovery(args, now)
            print("healthcheck: nothing due")
            return 0
    else:
        slots = [args.slot]
    lines = read_stamp_lines(args.log, zone)
    state = _json_object(args.state)
    sonos_state = _json_object(sonos_state_path(args))
    alert_path = args.alert or default_alert_path()
    problems, evidence = _common_findings(now, zone, args, ignore_times_alert=broken)
    reasons = []
    for slot in slots:
        slot_problems, slot_evidence, reason = _evaluate_slot(
            slot, now, schedule, lines, state, sonos_state, broken)
        problems.extend(slot_problems)
        evidence.extend(item for item in slot_evidence if item not in evidence)
        if reason and not slot_problems:
            reasons.append(reason)
    _resolve_recovered_alerts(alert_path, zone, read_stamp_lines(args.netcheck_log, zone), lines)
    alert_ids = []
    try:
        pending = _unacked_alerts(alert_path)
    except StateError as exc:
        problems.append(str(exc))
        pending = []
    for item in pending:
        if _alert_is_resolved(item):
            continue
        if broken and item.get("tv") == "schedule" and item.get("step") == "times":
            continue
        # A first-try alert for a step that later succeeded is not the result.
        # Leave it in the alert file for the other check. Do not ack it here.
        if item.get("tv") in TVS and item.get("step") in SENT_TEXT and _tv_evidence(
                lines, state, now.date(), item["tv"], item["step"]):
            continue
        alert_ids.append(alert_id(item))
        problems.append("unacknowledged alert %s: %s" % (alert_id(item), item.get("error")))
    if board_problem:
        problems.append(board_problem)
    if broken and not problems:
        reasons = [BROKEN_TIMES_REASON]
    if auto:
        save_ran_slots(args.ran, now.date(), ran_slots + slots)
    slot_name = args.slot or "+".join(slots)
    return _emit_healthcheck(args, log, now, problems, evidence, reasons, slot_name, alert_ids)


def healthcheck_command(args, log) -> int:
    """Run the healthcheck. Restores the path env vars it sets so a test does not leak them."""
    keys = ("KIDS_TV_SCHEDULE", "KIDS_TV_TIMES", "KIDS_TV_ALERT", "KIDS_TV_RUN_DAYS")
    saved = {key: os.environ.get(key) for key in keys}
    try:
        if args.schedule:
            os.environ["KIDS_TV_SCHEDULE"] = args.schedule
        if args.times:
            os.environ["KIDS_TV_TIMES"] = args.times
        if args.alert:
            os.environ["KIDS_TV_ALERT"] = args.alert
        if args.run_days:
            os.environ["KIDS_TV_RUN_DAYS"] = args.run_days
        try:
            return _healthcheck_run(args, log)
        except (ScheduleError, StateError, OSError, ValueError) as exc:
            reason = "Failed: " + redact_ips(str(exc))
            try:
                _write_status(args.status, {"evidence": [], "reason": reason, "result": "fail",
                                            "slot": args.slot or "auto"})
            except OSError:
                pass
            print("healthcheck: fail")
            return 1
    finally:
        for key, value in saved.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value


# ----------------------------------------------------------------------- cli


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description="Kids' bedroom TVs show the morning board.")
    p.add_argument("--schedule", default=None, help="schedule.json (default: this repo's)")
    p.add_argument("--run-days", default=None, help="calendar run-days file (default: KIDS_TV_RUN_DAYS, the local config's run_days_path, or ~/.config/kids-tv/run-days.json)")
    p.add_argument("--times", default=None, help="local alarm and leaveBy overrides (default: KIDS_TV_TIMES or ~/.config/kids-tv/times.json)")
    p.add_argument("--config", default=None, help="local config (default: ~/.config/kids-tv/config.json)")
    p.add_argument("--config-dir", default=str(HOME / ".config" / "vizio"))
    p.add_argument("--state", default=str(HOME / "Library" / "Application Support" / "morning-board" / "kids-tv-state.json"))
    p.add_argument("--log", default=str(HOME / "Library" / "Logs" / "kids-tv-morning-board.log"))
    p.add_argument("--alert", default=None, help="alert file (default: KIDS_TV_ALERT, or "
                   "~/Library/Application Support/morning-board/kids-tv-alert.json)")
    p.add_argument("--catt", default=os.environ.get("KIDS_TV_CATT") or None,
                   help="cast with this catt binary instead of over Cast (default: KIDS_TV_CATT, else none)")
    sub = p.add_subparsers(dest="cmd", required=True)
    plan = sub.add_parser("plan", help="print on and off times for a date; touches no TV")
    plan.add_argument("--date", help="YYYY-MM-DD (default: today)")
    plan.add_argument("--json", action="store_true")
    t = sub.add_parser("tick", help="do what is due now (launchd runs this)")
    t.add_argument("--now", help="ISO local time, for dry runs")
    t.add_argument("--dry-run", action="store_true", help="print the due steps, send nothing, save nothing")
    for cmd, text in (("on", "power on, then cast"), ("cast", "cast the board only"),
                      ("off", "power off"), ("status", "read the power state"),
                      ("info", "read the cast app running"), ("stop", "stop the cast"),
                      ("castcheck", "cast the board, read it runs, stop it")):
        a = sub.add_parser(cmd, help=text + " (manual; does not touch the daily state)")
        a.add_argument("--tv", choices=list(TVS) + ["all"], default="all")
        a.add_argument("--dry-run", action="store_true", help="print the steps, send nothing")
    n = sub.add_parser("netcheck", help="open each TV and Sonos port once; alert if blocked or unreachable")
    n.add_argument("--settle", type=float, default=0, help="retry failures for up to this many seconds")
    al = sub.add_parser("alerts", help="list alerts not yet acknowledged, or acknowledge them")
    al.add_argument("--json", action="store_true")
    al.add_argument("--all", action="store_true", help="include acknowledged alerts")
    al.add_argument("--ack", nargs="+", default=[], metavar="ID", help="acknowledge these alert IDs")
    al.add_argument("--ack-all", action="store_true", help="acknowledge every alert in the file")
    times = sub.add_parser("times", help="show or set local alarm and leaveBy overrides; touches no TV")
    times_sub = times.add_subparsers(dest="times_cmd", required=True)
    times_sub.add_parser("show", help="print resolved times for the next 7 days and any later date override")
    set_cmd = times_sub.add_parser("set", help="set one weekday or one date")
    set_cmd.add_argument("which", help="weekday name (friday) or YYYY-MM-DD")
    set_cmd.add_argument("--alarm", required=True, help="HH:MM")
    set_cmd.add_argument("--leave", required=True, help="HH:MM, after the alarm")
    h = sub.add_parser("healthcheck", help="read-only check of the kids' TVs, the job, and the local board; sends nothing")
    h.add_argument("--slot", choices=HEALTH_SLOTS, default=None,
                   help="run this check now; omit it and a morning check runs only when it is due")
    h.add_argument("--now", help="ISO local time, for tests")
    h.add_argument("--status", default=str(HOME / "Library" / "Application Support" / "morning-board"
                                           / "kids-tv-healthcheck.json"))
    h.add_argument("--ran", default=str(HOME / "Library" / "Application Support" / "morning-board"
                                        / "kids-tv-healthcheck-ran.json"),
                   help="which automatic checks already ran today")
    h.add_argument("--webhook", default=str(HOME / ".config" / "kids-tv" / "alert-webhook.env"),
                   help="chmod 600 file with WEBHOOK_URL and WEBHOOK_KEY; missing means write the status file only")
    h.add_argument("--netcheck-log", default=str(HOME / "Library" / "Logs" / "kids-tv-helper-netcheck.log"))
    h.add_argument("--job-plist", default=str(HOME / "Library" / "LaunchAgents"
                                              / "com.davidcasas.morningboard.kids-tv.plist"))
    h.add_argument("--boot", default=None, help="ISO time of the last boot, for tests")
    return p


def make_actions(args, log: Callable) -> Dict[str, Callable]:
    cache: Dict[str, Tv] = {}

    def tv(name: str) -> Tv:
        if name not in cache:
            cache[name] = Tv(name, args.config_dir, log)
        return cache[name]

    def on(name: str) -> None:
        tv(name).power_key("on")
        log("%s: cast uptime at on: %s" % (name, tv(name).cast_uptime()))

    def off(name: str) -> None:
        log("%s: cast uptime at off: %s" % (name, tv(name).cast_uptime()))
        tv(name).power_off_verified(args.catt, log)

    def stop(name: str) -> None:
        if not tv(name).stop_cast(args.catt, log):
            raise TvError("%s: stop failed: the receiver did not read idle within %d s" % (name, STOP_WAIT_SECONDS))

    return {
        "on": on,
        "off": off,
        "cast": lambda n: tv(n).cast(args.catt),
        "status": lambda n: print("%s: %s" % (n, tv(n).power_mode())),
        "info": lambda n: print("%s: cast app %s" % (n, tv(n).cast_app(args.catt) or "none (idle)")),
        "stop": stop,
        "castcheck": lambda n: tv(n).castcheck(args.catt, log),
    }


def main(argv: Optional[List[str]] = None) -> int:
    global cast_board_url
    args = build_parser().parse_args(argv)
    log = Log(args.log)
    if args.run_days:
        os.environ["KIDS_TV_RUN_DAYS"] = args.run_days
    if args.times:
        os.environ["KIDS_TV_TIMES"] = args.times
    schedule_path = args.schedule or default_schedule_path()
    error_day = dt.date.today()
    try:
        apply_local_config(load_local_config(args.config or default_config_path()))
        if args.cmd == "times":
            schedule = load_schedule(schedule_path)
            path = default_times_path()
            if args.times_cmd == "set":
                set_times_override(path, args.which, args.alarm, args.leave)
                print("wrote %s" % path)
                return 0
            now = dt.datetime.now(schedule_zone(schedule))
            print(render_times(schedule, now.date(), path, now, log, args.alert or default_alert_path()))
            return 0
        if args.cmd == "plan":
            schedule = load_schedule(schedule_path)
            # now carries the schedule's zone (America/Los_Angeles), as in tick, so a
            # generated_at without a zone is read as LA time by both.
            now = dt.datetime.now(schedule_zone(schedule))
            day = dt.date.fromisoformat(args.date) if args.date else now.date()
            plan = plan_for(schedule, day, now, log=log, alert_path=args.alert or default_alert_path())
            if args.json:
                out = None if plan is None else {"date": day.isoformat(), "label": plan["label"],
                                                  "tvs": {n: {"on": hm(plan["on"]), "off": hm(plan["off"])} for n in TVS}}
                print(json.dumps(out))
            else:
                print(render_plan(day, plan))
            return 0
        if args.cmd == "healthcheck":
            return healthcheck_command(args, log)
        if args.cmd == "tick":
            schedule = load_schedule(schedule_path)
            zone = schedule_zone(schedule)
            now = dt.datetime.fromisoformat(args.now).replace(tzinfo=zone) if args.now else dt.datetime.now(zone)
            poll_from = time.monotonic()  # the Sonos watch polls until SONOS_TICK_BUDGET after this
            error_day = now.date()
            alert_path = args.alert or default_alert_path()
            tv_error = None
            try:
                failed = tick(schedule, now, args.state, make_actions(args, log), log, dry_run=args.dry_run,
                              error_marker=error_marker_path(args), alert_path=alert_path)
            except (ScheduleError, TvError, ValueError) as exc:
                tv_error, failed = exc, 1
            # The Sonos part runs even when today's TV part could not (it may be about tomorrow).
            failed += sonos_tick(schedule, now, sonos_state_path(args), alert_path, log, dry_run=args.dry_run,
                                 report=lambda m: report_error_once(m, error_day, error_marker_path(args), log),
                                 poll_from=poll_from)
            if tv_error is not None:
                raise tv_error
            return 1 if failed else 0
        if args.cmd == "netcheck":
            now = dt.datetime.now().astimezone()
            failing = netcheck(netcheck_targets(args.config_dir), args.alert or default_alert_path(), log, now,
                               settle=args.settle)
            print("netcheck: %s" % ("all reachable" if not failing else "%d failing, see the log" % failing))
            return 1 if failing else 0
        if args.cmd == "alerts":
            return alerts_command(args.alert or default_alert_path(), args.ack, args.ack_all, args.all,
                                  args.json, dt.datetime.now().astimezone())
        previous_url = cast_board_url
        try:
            if args.cmd in ("on", "cast", "castcheck"):
                schedule = load_schedule(schedule_path)
                now = dt.datetime.now(schedule_zone(schedule))
                try:
                    plan = plan_for(schedule, now.date(), now, log=log,
                                    alert_path=args.alert or default_alert_path())
                except ScheduleError:
                    plan = None  # no resolved times: the page falls back to schedule.json
                cast_board_url = board_url(plan["on"], plan["off"]) if plan else BOARD_URL
            actions = make_actions(args, log)
            names = list(TVS) if args.tv == "all" else [args.tv]
            steps = ["on", "cast"] if args.cmd == "on" else [args.cmd]
            if args.dry_run:
                for name in names:
                    for step in steps:
                        print("%s: would %s%s" % (name, step, " " + cast_board_url if step == "cast" else ""))
                return 0
            failed = []
            for name in names:  # a TV that fails never stops the next one
                try:
                    with tv_lock(Path(args.state).parent, name, LOCK_WAIT_SECONDS) as held:
                        if not held:
                            failed.append(name)
                            message = "%s: another kids-tv command kept this TV busy for %d s; manual %s not sent" % (
                                name, LOCK_WAIT_SECONDS, args.cmd)
                            log("ERROR: " + message)
                            sys.stderr.write("ERROR: %s\n" % message)
                            continue
                        for step in steps:
                            try:
                                actions[step](name)
                            except TvError as exc:
                                failed.append(name)
                                if not isinstance(exc, OffDidNotStick):  # power_off_verified already logged that one
                                    log("ERROR: %s" % exc)
                                sys.stderr.write("ERROR: %s\n" % exc)
                                break
                            if step not in ("status", "info"):
                                log("%s: manual %s sent" % (name, step))
                                print("%s: %s sent" % (name, step))
                except StateError as exc:  # this TV's lock file cannot be opened: skip it, go on to the next
                    failed.append(name)
                    message = "%s: %s; manual %s not sent" % (name, exc, args.cmd)
                    log("ERROR: " + message)
                    sys.stderr.write("ERROR: %s\n" % message)
            return 1 if failed else 0
        finally:
            cast_board_url = previous_url
    except (ScheduleError, TvError, ValueError, StateError) as exc:  # StateError: a last guard, no traceback
        if args.cmd == "tick":
            report_error_once(str(exc), error_day, error_marker_path(args), log)
        else:
            log("ERROR: %s" % exc)
            sys.stderr.write("ERROR: %s\n" % exc)
        return 1


if __name__ == "__main__":
    sys.exit(main())
