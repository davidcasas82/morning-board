#!/usr/bin/env python3
"""Checks for the kids' TV job. No TV, no network, no real tokens."""

from __future__ import annotations

import datetime as dt
import importlib.util
import io
import json
import os
import plistlib
import re
import socket
import sys
import tempfile
import unittest
import io
import subprocess
import urllib.error
import xml.etree.ElementTree as ET
from xml.sax.saxutils import escape, quoteattr
from pathlib import Path
from unittest import mock
from zoneinfo import ZoneInfo

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location("kids_tv", Path(__file__).with_name("kids-tv.py"))
kt = importlib.util.module_from_spec(spec)
spec.loader.exec_module(kt)

LA = ZoneInfo("America/Los_Angeles")
SCHEDULE = {
    "timezone": "America/Los_Angeles",
    "days": {
        "monday": {"enabled": True, "label": "School day", "alarm": "06:00", "leaveBy": "07:10"},
        "tuesday": {"enabled": False, "label": "Not here", "alarm": None, "leaveBy": None},
        "wednesday": {"enabled": False, "alarm": None, "leaveBy": None},
        "thursday": {"enabled": True, "label": "School day", "alarm": "06:00", "leaveBy": "07:10"},
        "friday": {"enabled": True, "label": "Late start Friday", "alarm": "06:30", "leaveBy": "07:40"},
        "saturday": {"enabled": False, "alarm": None, "leaveBy": None},
        "sunday": {"enabled": False, "alarm": None, "leaveBy": None},
    },
}
THU = dt.date(2026, 10, 29)
TUE = dt.date(2026, 10, 27)
FRI = dt.date(2026, 10, 30)


_NO_SKIP_DIR = tempfile.TemporaryDirectory()
# The module's clock: the evening a (made-up) run-days file was written.
CLOCK = dt.datetime(2026, 10, 28, 21, 0, tzinfo=LA)
_clock_patch = mock.patch.object(kt, "clock", lambda: CLOCK)
# Default state, lock and log paths come from kt.HOME: keep them in a temp dir, never the mini's real ones.
_home_patch = mock.patch.object(kt, "HOME", Path(_NO_SKIP_DIR.name, "home"))


def run_days_doc(generated_at, days):
    """A run-days document. days: {"YYYY-MM-DD": run}; every other field is made up."""
    return {"generated_at": generated_at, "horizon_end": "2026-11-11",
            "days": {d: {"kids_home": bool(r), "no_school": not r, "run": r, "why": "made-up note"}
                     for d, r in days.items()}}


def every_day_runs(first=dt.date(2026, 10, 1), count=100):
    return {(first + dt.timedelta(days=i)).isoformat(): True for i in range(count)}


def setUpModule():
    # Other tests must not read the repo's real skip file, the mini's real local config,
    # or the mini's real run-days file. Run-days says run for every day, and the clock is fixed.
    os.environ["KIDS_TV_SKIP"] = str(Path(_NO_SKIP_DIR.name, "none.json"))
    os.environ["KIDS_TV_CONFIG"] = str(Path(_NO_SKIP_DIR.name, "no-config.json"))
    fixture = Path(_NO_SKIP_DIR.name, "run-days.json")
    fixture.write_text(json.dumps(run_days_doc(CLOCK.isoformat(), every_day_runs())))
    os.environ["KIDS_TV_RUN_DAYS"] = str(fixture)
    os.environ["KIDS_TV_TIMES"] = str(Path(_NO_SKIP_DIR.name, "no-times.json"))  # never the mini's real times file
    os.environ["KIDS_TV_ALERT"] = str(Path(_NO_SKIP_DIR.name, "alert.json"))  # never the mini's real alert file
    _clock_patch.start()
    _home_patch.start()


def tearDownModule():
    _clock_patch.stop()
    _home_patch.stop()
    os.environ.pop("KIDS_TV_SKIP", None)
    os.environ.pop("KIDS_TV_CONFIG", None)
    os.environ.pop("KIDS_TV_RUN_DAYS", None)
    os.environ.pop("KIDS_TV_TIMES", None)
    os.environ.pop("KIDS_TV_ALERT", None)
    _NO_SKIP_DIR.cleanup()


def at(day, h, m, s=0):
    return dt.datetime(day.year, day.month, day.day, h, m, s, tzinfo=LA)


class Recorder:
    def __init__(self, fail=()):
        self.calls = []
        self.fail = set(fail)

    def actions(self):
        def make(step):
            def run(name):
                self.calls.append((step, name))
                if (step, name) in self.fail:
                    raise kt.TvError(name + ": boom")
            return run
        return {step: make(step) for step in ("on", "cast", "off")}


class PlanTests(unittest.TestCase):
    def test_board_day(self):
        plan = kt.plan_for(SCHEDULE, THU)
        self.assertEqual((plan["on"], plan["off"]), (dt.time(6, 0), dt.time(7, 10)))

    def test_friday_late_start(self):
        plan = kt.plan_for(SCHEDULE, FRI)
        self.assertEqual((plan["on"], plan["off"]), (dt.time(6, 30), dt.time(7, 40)))

    def test_non_board_days(self):
        for day in (TUE, dt.date(2026, 10, 28), dt.date(2026, 10, 31), dt.date(2026, 11, 1)):
            self.assertIsNone(kt.plan_for(SCHEDULE, day), day)

    def test_is_run_day_is_the_only_gate(self):
        self.assertTrue(kt.is_run_day(SCHEDULE, THU))
        self.assertFalse(kt.is_run_day(SCHEDULE, TUE))
        with mock.patch.object(kt, "is_run_day", return_value=False):
            self.assertIsNone(kt.plan_for(SCHEDULE, THU))
        with mock.patch.object(kt, "is_run_day", return_value=True):
            self.assertEqual(kt.hm(kt.plan_for(SCHEDULE, THU)["on"]), "06:00")
            with self.assertRaises(kt.ScheduleError):
                kt.plan_for(SCHEDULE, TUE)

    def test_enabled_without_times_is_no_board_day(self):
        sched = json.loads(json.dumps(SCHEDULE))
        sched["days"]["thursday"]["leaveBy"] = None
        self.assertIsNone(kt.plan_for(sched, THU))

    def test_off_is_on_the_road_not_downstairs(self):
        self.assertEqual(kt.hm(kt.plan_for(SCHEDULE, THU)["off"]), "07:10")

    def test_bad_time_and_backwards_times_raise(self):
        sched = json.loads(json.dumps(SCHEDULE))
        sched["days"]["thursday"]["alarm"] = "6am"
        with self.assertRaises(kt.ScheduleError):
            kt.plan_for(sched, THU)
        sched["days"]["thursday"].update(alarm="08:00", leaveBy="07:10")
        with self.assertRaises(kt.ScheduleError):
            kt.plan_for(sched, THU)

    def test_render(self):
        self.assertEqual(kt.render_plan(TUE, None), "2026-10-27 Tuesday: no board day, nothing runs")
        text = kt.render_plan(FRI, kt.plan_for(SCHEDULE, FRI))
        self.assertIn("boys-room: on 06:30, off 07:40", text)
        self.assertIn("girls-room: on 06:30, off 07:40", text)


class SkipTests(unittest.TestCase):
    def skip_file(self, content):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        path = Path(tmp.name, "kids-tv-skip.json")
        if content is not None:
            path.write_text(content)
        return path

    def test_listed_date_is_skipped_and_neighbours_are_not(self):
        path = self.skip_file('{"skipDates": ["2026-10-30"]}')
        self.assertFalse(kt.is_run_day(SCHEDULE, FRI, path))
        self.assertTrue(kt.is_run_day(SCHEDULE, THU, path))
        self.assertTrue(kt.is_run_day(SCHEDULE, dt.date(2026, 11, 6), path))  # next Friday

    def test_skip_applies_through_plan_and_tick(self):
        path = self.skip_file('{"skipDates": ["2026-10-30"]}')
        with mock.patch.dict(os.environ, {"KIDS_TV_SKIP": str(path)}):
            self.assertIsNone(kt.plan_for(SCHEDULE, FRI))
            self.assertIsNotNone(kt.plan_for(SCHEDULE, THU))
            rec = Recorder()
            with tempfile.TemporaryDirectory() as tmp:
                kt.tick(SCHEDULE, at(FRI, 6, 31), Path(tmp, "s.json"), rec.actions(), kt.Log(Path(tmp, "l.log")))
            self.assertEqual(rec.calls, [])

    def test_read_fresh_each_call(self):
        path = self.skip_file('{"skipDates": []}')
        self.assertTrue(kt.is_run_day(SCHEDULE, FRI, path))
        path.write_text('{"skipDates": ["2026-10-30"]}')
        self.assertFalse(kt.is_run_day(SCHEDULE, FRI, path))

    def test_missing_file_means_no_skips(self):
        path = self.skip_file(None)
        self.assertTrue(kt.is_run_day(SCHEDULE, FRI, path))

    def test_malformed_file_logs_one_error_and_nothing_runs(self):
        for bad in ("{not json", "[]", "{}", '{"skipDates": "2026-10-30"}',
                    '{"skipDates": ["tomorrow"]}', '{"skipDates": [20261030]}',
                    '{"skipDates": ["2026-13-45"]}'):
            path = self.skip_file(bad)
            with self.assertRaises(kt.ScheduleError, msg=bad):
                kt.is_run_day(SCHEDULE, THU, path)

    def test_malformed_file_through_main_logs_error_and_sends_nothing(self):
        with tempfile.TemporaryDirectory() as tmp:
            skip = Path(tmp, "skip.json")
            skip.write_text("{oops")
            sched = Path(tmp, "schedule.json")
            sched.write_text(json.dumps(SCHEDULE))
            log = Path(tmp, "l.log")
            state = Path(tmp, "s.json")
            with mock.patch.dict(os.environ, {"KIDS_TV_SKIP": str(skip)}):
                code = kt.main(["--schedule", str(sched), "--log", str(log), "--state", str(state),
                                "tick", "--now", "2026-10-29T06:05:00"])
            self.assertEqual(code, 1)
            self.assertEqual(len(log.read_text().strip().splitlines()), 1)
            self.assertIn("skip file", log.read_text())
            self.assertFalse(state.exists())

    def test_repo_skip_file_lists_oct_30_only(self):
        self.assertEqual(kt.load_skip_dates(ROOT / "kids-tv-skip.json"), {dt.date(2026, 10, 30)})


class ConfigAndNitTests(unittest.TestCase):
    def test_enabled_must_be_a_real_true(self):
        for bad in ("false", "true", 1, "yes", None):
            sched = json.loads(json.dumps(SCHEDULE))
            sched["days"]["thursday"]["enabled"] = bad
            self.assertFalse(kt.is_run_day(sched, THU), repr(bad))
            self.assertIsNone(kt.plan_for(sched, THU))

    def test_bad_timezone_is_a_clean_error_not_a_traceback(self):
        for bad in ("Nowhere/Land", 5, ["x"]):
            with self.assertRaises(kt.ScheduleError):
                kt.schedule_zone({"days": {}, "timezone": bad})
        with tempfile.TemporaryDirectory() as tmp:
            sched = Path(tmp, "schedule.json")
            sched.write_text(json.dumps(dict(SCHEDULE, timezone="Nowhere/Land")))
            rc = kt.main(["--schedule", str(sched), "--log", tmp + "/log", "--state", tmp + "/s.json",
                          "--config", tmp + "/none.json", "tick"])
            self.assertEqual(rc, 1)
            self.assertIn("timezone", Path(tmp, "log").read_text())

    def test_local_config_maps_a_neutral_key_to_an_env_file(self):
        saved = dict(kt.TVS)
        self.addCleanup(lambda: (kt.TVS.clear(), kt.TVS.update(saved)))
        with tempfile.TemporaryDirectory() as tmp:
            cfg = Path(tmp, "config.json")
            cfg.write_text(json.dumps({"tvs": {"boys-room": {"env_file": "tv-one.env", "prefix": "VIZIO_ONE_"}}}))
            kt.apply_local_config(kt.load_local_config(cfg))
            self.assertEqual(kt.TVS["boys-room"], ("tv-one.env", "VIZIO_ONE_"))
            Path(tmp, "tv-one.env").write_text("VIZIO_ONE_IP=10.0.0.1\nVIZIO_ONE_TOKEN=abc\n")
            kt.Tv("boys-room", tmp)  # loads without error

    def test_local_config_missing_is_defaults_and_bad_is_an_error(self):
        self.assertEqual(kt.load_local_config("/nonexistent/config.json"), {})
        with self.assertRaises(kt.ScheduleError):
            kt.apply_local_config({"tvs": {"not-a-tv": {"env_file": "a.env", "prefix": "A_"}}})
        with self.assertRaises(kt.ScheduleError):
            kt.apply_local_config({"tvs": {"boys-room": {"env_file": "../x.env", "prefix": "A_"}}})


class LoadTests(unittest.TestCase):
    def test_reads_file_fresh_each_time(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp, "schedule.json")
            path.write_text(json.dumps(SCHEDULE))
            self.assertEqual(kt.hm(kt.plan_for(kt.load_schedule(path), THU)["on"]), "06:00")
            sched = json.loads(json.dumps(SCHEDULE))
            sched["days"]["thursday"]["alarm"] = "06:15"
            path.write_text(json.dumps(sched))
            self.assertEqual(kt.hm(kt.plan_for(kt.load_schedule(path), THU)["on"]), "06:15")

    def test_missing_file(self):
        with self.assertRaises(kt.ScheduleError):
            kt.load_schedule("/nonexistent/schedule.json")

    def test_bad_json_and_no_days(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp, "schedule.json")
            path.write_text("{nope")
            with self.assertRaises(kt.ScheduleError):
                kt.load_schedule(path)
            path.write_text("{}")
            with self.assertRaises(kt.ScheduleError):
                kt.load_schedule(path)

    def test_missing_file_runs_nothing_and_exits_1(self):
        with tempfile.TemporaryDirectory() as tmp:
            rc = kt.main(["--schedule", tmp + "/nope.json", "--log", tmp + "/log",
                          "--state", tmp + "/state.json", "tick"])
            self.assertEqual(rc, 1)
            self.assertFalse(Path(tmp, "state.json").exists())
            self.assertIn("cannot read schedule file", Path(tmp, "log").read_text())

    def test_repo_schedule_json_parses_for_every_day(self):
        sched = kt.load_schedule(ROOT / "schedule.json")
        for offset in range(7):
            kt.plan_for(sched, THU + dt.timedelta(days=offset))


class RunDaysTests(unittest.TestCase):
    """The calendar run-days file: run must be a literal true, and anything doubtful means no run."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name)
        self.path = self.dir / "run-days.json"

    def write(self, doc):
        self.path.write_text(doc if isinstance(doc, str) else json.dumps(doc))
        return self.path

    def fresh(self, days, generated_at=None):
        return self.write(run_days_doc(generated_at or CLOCK.isoformat(), days))

    def check(self, day=THU, **kw):
        return kt.is_run_day(SCHEDULE, day, self.dir / "no-skip.json", self.path, kw.get("now", CLOCK))

    def test_run_true_runs(self):
        self.fresh({"2026-10-29": True})
        self.assertTrue(self.check())

    def test_run_false_does_not_run_and_is_not_an_error(self):
        self.fresh({"2026-10-29": False})
        self.assertFalse(self.check())

    def test_no_school_with_run_false_does_not_run(self):
        doc = run_days_doc(CLOCK.isoformat(), {"2026-10-29": False})
        doc["days"]["2026-10-29"].update(kids_home=True, no_school=True, run=False)
        self.write(doc)
        self.assertFalse(self.check())

    def test_run_true_needs_the_schedule_too(self):
        self.fresh({"2026-10-27": True, "2026-10-29": True})
        self.assertFalse(self.check(TUE))  # schedule has Tuesday off
        sched = json.loads(json.dumps(SCHEDULE))
        sched["days"]["thursday"]["enabled"] = False
        self.assertFalse(kt.is_run_day(sched, THU, self.dir / "x.json", self.path, CLOCK))

    def test_off_schedule_day_never_reads_the_run_days_file(self):
        self.assertFalse(self.check(TUE))  # file does not exist, and no error

    def test_date_absent_is_an_error(self):
        self.fresh({"2026-10-30": True})
        with self.assertRaises(kt.RunDaysError) as ctx:
            self.check()
        self.assertIn("2026-10-29", str(ctx.exception))

    def test_missing_file_is_an_error(self):
        with self.assertRaises(kt.RunDaysError):
            self.check()

    def test_unreadable_file_is_an_error(self):
        self.path.mkdir()  # a directory where the file should be
        with self.assertRaises(kt.RunDaysError):
            self.check()

    def test_malformed_files_are_errors(self):
        good = run_days_doc(CLOCK.isoformat(), {"2026-10-29": True})
        cases = ["{not json", "[]", "{}", '{"days": []}', '{"generated_at": "x"}']
        for key in ('"true"', "1", "null", "[]"):
            doc = json.loads(json.dumps(good))
            cases.append(json.dumps(doc).replace('"run": true', '"run": ' + key))
        doc = json.loads(json.dumps(good)); doc["days"]["2026-10-29"] = "yes"; cases.append(json.dumps(doc))
        for bad_stamp in (None, 5, "yesterday", ""):
            doc = json.loads(json.dumps(good)); doc["generated_at"] = bad_stamp; cases.append(json.dumps(doc))
        for case in cases:
            self.write(case)
            with self.assertRaises(kt.RunDaysError, msg=case[:80]):
                self.check()

    def test_stale_generated_at_is_an_error_and_fresh_is_fine(self):
        for days_old, ok in ((4, True), (5, True), (6, False)):
            stamp = (CLOCK - dt.timedelta(days=days_old)).isoformat()
            self.fresh({"2026-10-29": True}, stamp)
            if ok:
                self.assertTrue(self.check(), days_old)
            else:
                with self.assertRaises(kt.RunDaysError) as ctx:
                    self.check()
                self.assertIn("stale", str(ctx.exception))

    def test_generated_at_in_the_future_is_an_error(self):
        self.fresh({"2026-10-29": True}, (CLOCK + dt.timedelta(hours=23)).isoformat())
        self.assertTrue(self.check())
        self.fresh({"2026-10-29": True}, (CLOCK + dt.timedelta(days=2)).isoformat())
        with self.assertRaises(kt.RunDaysError):
            self.check()

    def test_timestamp_spellings_are_accepted(self):
        for stamp in ("2026-10-28T20:15:00-07:00", "2026-10-29T03:15:00Z", "2026-10-28T20:15:00.123456789-07:00",
                      "2026-10-28T20:15:00.5+00:00", "2026-10-28T20:15:00"):
            self.fresh({"2026-10-29": True}, stamp)
            self.assertTrue(self.check(), stamp)

    def test_skip_list_overrides_run_true(self):
        self.fresh({"2026-10-30": True})
        skip = self.dir / "skip.json"
        skip.write_text('{"skipDates": ["2026-10-30"]}')
        self.assertFalse(kt.is_run_day(SCHEDULE, FRI, skip, self.path, CLOCK))
        # and a skipped day does not need a run-days entry at all
        self.fresh({"2026-10-29": True})
        self.assertFalse(kt.is_run_day(SCHEDULE, FRI, skip, self.path, CLOCK))

    def test_run_days_read_fresh_each_call(self):
        self.fresh({"2026-10-29": False})
        self.assertFalse(self.check())
        self.fresh({"2026-10-29": True})
        self.assertTrue(self.check())

    def test_path_comes_from_env_then_local_config_then_default(self):
        saved = kt.run_days_path_from_config
        self.addCleanup(lambda: setattr(kt, "run_days_path_from_config", saved))
        with mock.patch.dict(os.environ, {"KIDS_TV_RUN_DAYS": ""}):
            self.assertEqual(kt.default_run_days_path(), Path.home() / ".config" / "kids-tv" / "run-days.json")
            cfg = self.dir / "config.json"
            cfg.write_text(json.dumps({"run_days_path": str(self.dir / "from-config.json")}))
            kt.apply_local_config(kt.load_local_config(cfg))
            self.assertEqual(kt.default_run_days_path(), self.dir / "from-config.json")
            with mock.patch.dict(os.environ, {"KIDS_TV_RUN_DAYS": str(self.path)}):
                self.assertEqual(kt.default_run_days_path(), self.path)
            for bad in (5, "", ["x"]):
                with self.assertRaises(kt.ScheduleError):
                    kt.apply_local_config({"run_days_path": bad})

    def test_plan_for_and_tick_follow_the_file(self):
        self.fresh({"2026-10-29": False, "2026-10-30": True})
        with mock.patch.dict(os.environ, {"KIDS_TV_RUN_DAYS": str(self.path)}):
            self.assertIsNone(kt.plan_for(SCHEDULE, THU, CLOCK))
            self.assertIsNotNone(kt.plan_for(SCHEDULE, FRI, CLOCK))
            rec = Recorder()
            kt.tick(SCHEDULE, at(THU, 6, 1), self.dir / "s.json", rec.actions(), kt.Log(self.dir / "l.log"))
            self.assertEqual(rec.calls, [])

    def run_tick_main(self, now, log, state):
        sched = self.dir / "schedule.json"
        sched.write_text(json.dumps(SCHEDULE))
        return kt.main(["--schedule", str(sched), "--run-days", str(self.path), "--log", str(log),
                        "--state", str(state), "tick", "--now", now])

    def test_error_is_logged_once_per_day_not_every_minute_and_goes_to_stderr(self):
        log, state = self.dir / "l.log", self.dir / "s.json"
        err = io.StringIO()
        with mock.patch.dict(os.environ), mock.patch.object(sys, "stderr", err):
            for minute in range(0, 30):
                self.assertEqual(self.run_tick_main("2026-10-29T06:%02d:00" % minute, log, state), 1)
            lines = log.read_text().splitlines()
            self.assertEqual(len(lines), 1)
            self.assertIn("ERROR:", lines[0])
            self.assertIn("run-days file is missing", lines[0])
            self.assertEqual(len(err.getvalue().splitlines()), 1)
            # a new day logs again; a different problem the same day also logs
            self.assertEqual(self.run_tick_main("2026-10-30T06:31:00", log, state), 1)
            self.assertEqual(len(log.read_text().splitlines()), 2)
            self.path.write_text("{oops")
            self.assertEqual(self.run_tick_main("2026-10-30T06:32:00", log, state), 1)
            self.assertEqual(len(log.read_text().splitlines()), 3)
        self.assertFalse(state.exists())  # nothing was sent, so no state either

    def test_nothing_is_sent_when_the_file_is_missing(self):
        log, state = self.dir / "l.log", self.dir / "s.json"
        with mock.patch.dict(os.environ), mock.patch.object(sys, "stderr", io.StringIO()), \
                mock.patch.object(kt, "Tv", side_effect=AssertionError("must not touch a TV")):
            for minute in (0, 5, 60, 70):
                self.run_tick_main("2026-10-29T0%d:%02d:00" % (6 + minute // 60, minute % 60), log, state)

    def test_error_text_never_carries_the_why_note(self):
        doc = run_days_doc(CLOCK.isoformat(), {"2026-10-29": True})
        doc["days"]["2026-10-29"]["why"] = "SECRET-NOTE"
        doc["days"]["2026-10-29"]["run"] = "maybe"
        self.write(doc)
        log, state = self.dir / "l.log", self.dir / "s.json"
        with mock.patch.dict(os.environ), mock.patch.object(sys, "stderr", io.StringIO()) as err:
            self.run_tick_main("2026-10-29T06:00:00", log, state)
        self.assertNotIn("SECRET-NOTE", log.read_text())
        self.assertNotIn("SECRET-NOTE", err.getvalue())

    def test_repo_has_no_calendar_ids_custody_words_or_school_names(self):
        bad = re.compile("|".join(["group" + r"\.calendar", "dad'?s" + " house", "mom'?s" + " house", "kid" + " rotation"]), re.I)
        for path in (Path(kt.__file__), Path(__file__), ROOT / "README.md", ROOT / "kids-tv-skip.json"):
            self.assertIsNone(bad.search(path.read_text()), path.name)


def weekday_schedule():
    """Mon-Fri on, weekends off. Tuesday and Wednesday use the Monday times."""
    sched = json.loads(json.dumps(SCHEDULE))
    for key in ("tuesday", "wednesday"):
        sched["days"][key] = {"enabled": True, "label": "School day", "alarm": "06:00", "leaveBy": "07:10"}
    return sched


class TimesOverrideTests(unittest.TestCase):
    """Calendar wake-days and the local times file. Fixtures only: never ~/.config or ~/Library/Logs."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name)
        self.times = self.dir / "times.json"
        self.alert = self.dir / "alert.json"
        self.sched = weekday_schedule()

    def use_times(self, doc):
        self.times.write_text(doc if isinstance(doc, str) else json.dumps(doc))
        return mock.patch.dict(os.environ, {"KIDS_TV_TIMES": str(self.times)})

    def use_run_days(self, days, generated_at=None):
        path = self.dir / "run-days.json"
        path.write_text(json.dumps(run_days_doc(generated_at or CLOCK.isoformat(), days)))
        return mock.patch.dict(os.environ, {"KIDS_TV_RUN_DAYS": str(path)})

    def test_times_path_is_the_fixture_not_the_real_home(self):
        self.assertEqual(kt.default_times_path(), Path(_NO_SKIP_DIR.name, "no-times.json"))
        self.assertNotEqual(kt.default_times_path(), Path.home() / ".config" / "kids-tv" / "times.json")

    def test_tuesday_runs_when_the_calendar_says_run(self):
        with self.use_run_days({TUE.isoformat(): True}):
            plan = kt.plan_for(self.sched, TUE, CLOCK)
        self.assertEqual((plan["on"], plan["off"]), (dt.time(6, 0), dt.time(7, 10)))
        self.assertEqual((kt.resolved_day_times(self.sched, TUE, now=CLOCK)["alarm"],
                          kt.resolved_day_times(self.sched, TUE, now=CLOCK)["leaveBy"]),
                         (plan["on"], plan["off"]))
        repo = kt.load_schedule(ROOT / "schedule.json")
        self.assertTrue(repo["days"]["tuesday"]["enabled"])
        self.assertEqual((repo["days"]["tuesday"]["alarm"], repo["days"]["wednesday"]["leaveBy"]), ("06:00", "07:10"))
        with self.use_run_days({TUE.isoformat(): True}):
            self.assertEqual(kt.hm(kt.plan_for(repo, TUE, CLOCK)["on"]), "06:00")

    def test_tuesday_stays_off_when_the_calendar_says_no(self):
        # The file is from the evening before, so Tuesday morning can read it.
        stamp = dt.datetime(2026, 10, 26, 20, 0, tzinfo=LA).isoformat()
        with self.use_run_days({TUE.isoformat(): False}, stamp):
            self.assertIsNone(kt.plan_for(self.sched, TUE, at(TUE, 6, 0)))
            self.assertFalse(kt.is_run_day(self.sched, TUE, now=at(TUE, 6, 0)))
            rec = Recorder()
            kt.tick(self.sched, at(TUE, 6, 0), self.dir / "s.json", rec.actions(), kt.Log(self.dir / "l.log"))
        self.assertEqual(rec.calls, [])

    def test_saturday_stays_off_even_when_the_calendar_says_run(self):
        sat = dt.date(2026, 10, 31)
        with self.use_run_days({sat.isoformat(): True}), self.use_times(
                {"dates": {sat.isoformat(): {"alarm": "08:00", "leaveBy": "09:00"}}}):
            self.assertIsNone(kt.plan_for(self.sched, sat, CLOCK))
            self.assertFalse(kt.is_run_day(self.sched, sat, now=CLOCK))
            # a date override can name a time, and the day still does not run
            self.assertEqual(kt.hm(kt.resolved_day_times(self.sched, sat, now=CLOCK)["alarm"]), "08:00")
            rec = Recorder()
            kt.tick(self.sched, at(sat, 8, 0), self.dir / "s.json", rec.actions(), kt.Log(self.dir / "l.log"))
        self.assertEqual(rec.calls, [])
        repo = kt.load_schedule(ROOT / "schedule.json")
        self.assertFalse(repo["days"]["saturday"]["enabled"])
        self.assertFalse(repo["days"]["sunday"]["enabled"])

    def test_weekday_override_changes_plan_and_the_tv_tick(self):
        with self.use_times({"weekdays": {"thursday": {"alarm": "06:20", "leaveBy": "07:25"}}}):
            plan = kt.plan_for(SCHEDULE, THU, CLOCK)
            self.assertEqual((plan["on"], plan["off"]), (dt.time(6, 20), dt.time(7, 25)))
            self.assertEqual((kt.resolved_day_times(SCHEDULE, THU, now=CLOCK)["alarm"],
                              kt.resolved_day_times(SCHEDULE, THU, now=CLOCK)["leaveBy"]),
                             (plan["on"], plan["off"]))
            self.assertEqual(kt.plan_for(SCHEDULE, FRI, CLOCK)["on"], dt.time(6, 30))
            rec = Recorder()
            log = kt.Log(self.dir / "l.log")
            kt.tick(SCHEDULE, at(THU, 6, 0), self.dir / "early.json", rec.actions(), log)
            self.assertEqual(rec.calls, [])
            kt.tick(SCHEDULE, at(THU, 6, 20), self.dir / "s.json", rec.actions(), log)
        self.assertIn(("on", "boys-room"), rec.calls)
        self.assertIn(("on", "girls-room"), rec.calls)

    def test_date_override_beats_the_weekday(self):
        with self.use_times({"weekdays": {"friday": {"alarm": "06:15", "leaveBy": "07:25"}},
                             "dates": {"2026-10-30": {"alarm": "07:00", "leaveBy": "08:10"}}}):
            self.assertEqual((kt.plan_for(SCHEDULE, FRI, CLOCK)["on"], kt.plan_for(SCHEDULE, FRI, CLOCK)["off"]),
                             (dt.time(7, 0), dt.time(8, 10)))
            later = dt.date(2026, 11, 6)  # the next Friday keeps the weekday override
            self.assertEqual((kt.plan_for(SCHEDULE, later, CLOCK)["on"], kt.plan_for(SCHEDULE, later, CLOCK)["off"]),
                             (dt.time(6, 15), dt.time(7, 25)))

    def test_bad_override_fails_closed_alerts_once_and_does_not_run(self):
        when = at(THU, 6, 0)
        logs = []
        rec = Recorder()
        with self.use_times("{not json"):
            with self.assertRaises(kt.TimesError) as raised:
                kt.plan_for(SCHEDULE, THU, when, log=logs.append, alert_path=self.alert)
            self.assertIn("nothing runs", str(raised.exception))
            self.assertEqual(kt.tick(SCHEDULE, at(THU, 6, 0), self.dir / "s.json", rec.actions(),
                                     logs.append, alert_path=self.alert), 1)
            self.assertEqual(kt.tick(SCHEDULE, at(THU, 6, 1), self.dir / "s.json", rec.actions(),
                                     logs.append, alert_path=self.alert), 1)
        self.assertEqual(rec.calls, [])
        alerts = json.loads(self.alert.read_text())["alerts"]
        self.assertEqual([(a["date"], a["tv"], a["step"]) for a in alerts], [("2026-10-29", "schedule", "times")])
        self.assertIn("nothing runs", alerts[0]["error"])
        self.assertEqual(len([m for m in logs if str(m).startswith("ALERT:")]), 1)

    def test_a_tv_that_came_on_still_powers_off_when_times_breaks(self):
        rec = Recorder()
        state = self.dir / "s.json"
        log = kt.Log(self.dir / "l.log")
        with self.use_times({"weekdays": {"thursday": {"alarm": "06:00", "leaveBy": "06:30"}}}):
            self.assertEqual(kt.tick(SCHEDULE, at(THU, 6, 0), state, rec.actions(), log, alert_path=self.alert), 0)
            self.assertIn(("on", "boys-room"), rec.calls)
            self.assertIn(("on", "girls-room"), rec.calls)
            self.times.write_text("{not json")
            rec.calls.clear()
            kt.tick(SCHEDULE, at(THU, 6, 30), state, rec.actions(), log, alert_path=self.alert)
        self.assertEqual([c for c in rec.calls if c[0] == "off"],
                         [("off", "boys-room"), ("off", "girls-room")])
        self.assertFalse(any(c[0] == "on" for c in rec.calls))

    def test_a_bad_entry_is_also_a_bad_file(self):
        logs = []
        with self.use_times({"weekdays": {"friday": {"alarm": "08:00", "leaveBy": "07:40"}}}):
            with self.assertRaises(kt.TimesError):
                kt.plan_for(SCHEDULE, FRI, CLOCK, log=logs.append, alert_path=self.alert)
        self.assertIn("leaveBy is not after alarm", self.alert.read_text())
        self.assertIn("nothing runs", self.alert.read_text())
        self.assertEqual(len([m for m in logs if m.startswith("ALERT:")]), 1)

    def test_times_override_reaches_the_cast_url(self):
        seen = []
        rec = Recorder()
        actions = rec.actions()
        real_cast = actions["cast"]

        def spy(name):
            seen.append(kt.cast_board_url)
            return real_cast(name)

        actions["cast"] = spy
        previous = kt.cast_board_url
        self.addCleanup(setattr, kt, "cast_board_url", previous)
        with self.use_times({"weekdays": {"thursday": {"alarm": "06:20", "leaveBy": "07:25"}}}):
            self.assertEqual(kt.tick(SCHEDULE, at(THU, 6, 20), self.dir / "s.json", actions, kt.Log(self.dir / "l.log")), 0)
        self.assertIn(("cast", "boys-room"), rec.calls)
        self.assertTrue(seen)
        self.assertEqual(seen[0], kt.BOARD_URL + "?alarm=06:20&leaveBy=07:25")
        self.assertEqual(kt.cast_board_url, kt.BOARD_URL)

    def test_times_set_writes_atomically_and_show_prints_the_winner(self):
        sched = self.dir / "schedule.json"
        sched.write_text(json.dumps(SCHEDULE))
        log = self.dir / "l.log"
        base = ["--schedule", str(sched), "--times", str(self.times), "--log", str(log),
                "--alert", str(self.alert), "--config", str(self.dir / "no-config.json")]
        self.assertFalse(self.times.parent.joinpath("cfg").exists())
        nested = self.dir / "cfg" / "times.json"
        nested_cmd = ["--schedule", str(sched), "--times", str(nested), "--log", str(log),
                      "--config", str(self.dir / "no-config.json"),
                      "times", "set", "friday", "--alarm", "06:30", "--leave", "07:40"]
        self.assertEqual(kt.main(nested_cmd), 0)
        self.assertFalse(nested.with_suffix(".tmp").exists())
        self.assertEqual(json.loads(nested.read_text())["weekdays"]["friday"],
                         {"alarm": "06:30", "leaveBy": "07:40"})
        self.assertEqual(kt.main(base + ["times", "set", "monday", "--alarm", "06:05", "--leave", "07:15"]), 0)
        self.assertEqual(kt.main(base + ["times", "set", "2026-11-13", "--alarm", "07:05", "--leave", "08:15"]), 0)
        data = json.loads(self.times.read_text())
        self.assertEqual(data["weekdays"]["monday"]["alarm"], "06:05")
        self.assertEqual(data["dates"]["2026-11-13"], {"alarm": "07:05", "leaveBy": "08:15"})
        self.assertFalse(self.times.with_suffix(".tmp").exists())
        shown = []
        with mock.patch("builtins.print", lambda *a, **k: shown.append(" ".join(str(x) for x in a))):
            self.assertEqual(kt.main(base + ["times", "show"]), 0)
        text = "\n".join(shown)
        self.assertIn("2026-11-13: alarm 07:05, leaveBy 08:15 (date)", text)
        self.assertIn("monday", text)
        self.assertIn("06:05", text)

    def test_times_set_rejects_a_bad_clock_and_does_not_write(self):
        sched = self.dir / "schedule.json"
        sched.write_text(json.dumps(SCHEDULE))
        log = self.dir / "l.log"
        base = ["--schedule", str(sched), "--times", str(self.times), "--log", str(log),
                "--config", str(self.dir / "no-config.json")]
        for which, alarm, leave in (("friday", "6am", "07:40"), ("friday", "08:00", "07:40"),
                                    ("funday", "06:00", "07:00"), ("2026-13-40", "06:00", "07:00"),
                                    ("friday", "06:30", "06:30")):
            self.assertEqual(kt.main(base + ["times", "set", which, "--alarm", alarm, "--leave", leave]), 1, which)
            self.assertFalse(self.times.exists(), which)
        self.assertIn("not HH:MM", log.read_text())

    def test_times_set_refuses_weekends_and_times_outside_the_window(self):
        sched = self.dir / "schedule.json"
        sched.write_text(json.dumps(SCHEDULE))
        log = self.dir / "l.log"
        base = ["--schedule", str(sched), "--times", str(self.times), "--log", str(log),
                "--config", str(self.dir / "no-config.json")]
        refused = (("saturday", "06:00", "07:10", "weekend"),
                   ("sunday", "06:00", "07:10", "weekend"),
                   ("2026-11-07", "06:00", "07:10", "weekend"),  # Saturday
                   ("2026-11-08", "06:00", "07:10", "weekend"),  # Sunday
                   ("friday", "04:59", "07:10", "05:00 to 09:00"),
                   ("friday", "09:01", "10:00", "05:00 to 09:00"),
                   ("friday", "05:00", "05:59", "06:00 to 10:00"),
                   ("friday", "06:00", "10:01", "06:00 to 10:00"))
        for which, alarm, leave, message in refused:
            self.assertEqual(kt.main(base + ["times", "set", which, "--alarm", alarm, "--leave", leave]), 1, which)
            self.assertFalse(self.times.exists(), which)
            self.assertIn(message, log.read_text(), which)
        self.assertEqual(kt.main(base + ["times", "set", "friday", "--alarm", "05:00", "--leave", "06:00"]), 0)
        self.assertEqual(kt.main(base + ["times", "set", "friday", "--alarm", "09:00", "--leave", "10:00"]), 0)
        saved = json.loads(self.times.read_text())["weekdays"]["friday"]
        self.assertEqual(saved, {"alarm": "09:00", "leaveBy": "10:00"})


class GraceAndStateErrorTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name)

    def test_power_on_grace_edge_is_fifteen_minutes_or_more(self):
        for minute, second, sent in ((14, 59, True), (15, 0, False)):
            rec, logs = Recorder(), []
            state = self.dir / ("s%d.json" % minute)
            kt.tick(SCHEDULE, at(THU, 6, minute, second), state, rec.actions(), logs.append)
            self.assertEqual(bool(rec.calls), sent, (minute, second))
            if not sent:
                self.assertTrue(all("15 minutes or more past alarm" in m for m in logs if "skipped" in m))

    def test_unwritable_state_error_is_logged_once_a_day_not_every_minute(self):
        blocker = self.dir / "blocker"
        blocker.write_text("a file, so a state file under it can never be written")
        state, log, sched = blocker / "s.json", self.dir / "l.log", self.dir / "schedule.json"
        sched.write_text(json.dumps(SCHEDULE))
        rec = Recorder()

        def run(now):
            with mock.patch.object(kt, "make_actions", return_value=rec.actions()), \
                    mock.patch.object(sys, "stderr", io.StringIO()) as err:
                code = kt.main(["--schedule", str(sched), "--log", str(log), "--state", str(state),
                                "tick", "--now", now])
            return code, err.getvalue()

        for minute in range(0, 20):
            code, err = run("2026-10-29T06:%02d:00" % minute)
            self.assertEqual(code, 1)
            self.assertEqual(err.count("ERROR:"), 1 if minute == 0 else 0)
        self.assertEqual(rec.calls, [])  # nothing was sent while the state could not be written
        lines = log.read_text().splitlines()
        self.assertEqual(len(lines), 1)
        self.assertIn("cannot write state file", lines[0])
        run("2026-10-30T06:30:00")  # a new day logs again
        self.assertEqual(len(log.read_text().splitlines()), 2)


class TickTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.state = Path(self.tmp.name, "state.json")
        self.logs = []

    def run_tick(self, now, rec, dry=False):
        return kt.tick(SCHEDULE, now, self.state, rec.actions(), lambda m: self.logs.append(m), dry)

    def test_nothing_before_alarm_or_on_non_board_day(self):
        rec = Recorder()
        self.run_tick(at(THU, 5, 59, 59), rec)
        self.run_tick(at(TUE, 6, 30), rec)
        self.assertEqual(rec.calls, [])
        self.assertFalse(self.state.exists())

    def test_alarm_turns_both_on_then_casts(self):
        rec = Recorder()
        self.assertEqual(self.run_tick(at(THU, 6, 0), rec), 0)
        self.assertEqual(rec.calls, [("on", "boys-room"), ("cast", "boys-room"), ("on", "girls-room"), ("cast", "girls-room")])

    def test_no_repeat_and_no_recast_between_on_and_off(self):
        rec = Recorder()
        for minute in range(0, 70):
            self.run_tick(at(THU, 6, 0) + dt.timedelta(minutes=minute), rec)
        self.assertEqual(len(rec.calls), 4)

    def test_one_power_off_per_tv_at_on_the_road_time(self):
        rec = Recorder()
        for minute in range(0, 90):
            self.run_tick(at(THU, 6, 0) + dt.timedelta(minutes=minute), rec)
        self.assertEqual([c for c in rec.calls if c[0] == "off"], [("off", "boys-room"), ("off", "girls-room")])
        self.assertEqual(rec.calls[-2:], [("off", "boys-room"), ("off", "girls-room")])

    def test_friday_waits_for_its_own_times(self):
        rec = Recorder()
        self.run_tick(at(FRI, 6, 0), rec)
        self.assertEqual(rec.calls, [])
        self.run_tick(at(FRI, 6, 30), rec)
        self.assertEqual(rec.calls[0], ("on", "boys-room"))
        rec.calls.clear()
        self.run_tick(at(FRI, 7, 10), rec)
        self.assertEqual(rec.calls, [])
        self.run_tick(at(FRI, 7, 40), rec)
        self.assertEqual(rec.calls, [("off", "boys-room"), ("off", "girls-room")])

    def test_survives_a_reboot_state_is_on_disk(self):
        rec = Recorder()
        self.run_tick(at(THU, 6, 0), rec)
        rec2 = Recorder()
        self.run_tick(at(THU, 6, 5), rec2)
        self.assertEqual(rec2.calls, [])

    def test_late_boot_inside_the_window_still_turns_on(self):
        rec = Recorder()
        self.run_tick(at(THU, 6, 10), rec)
        self.assertEqual(rec.calls[0], ("on", "boys-room"))

    def test_power_on_past_the_grace_window_is_skipped_and_logged_once(self):
        rec = Recorder()
        for minute in (16, 17, 40):
            self.run_tick(at(THU, 6, 0) + dt.timedelta(minutes=minute), rec)
        self.assertEqual(rec.calls, [])
        self.assertEqual(len([m for m in self.logs if "power-on skipped" in m]), 2)  # one per TV
        self.run_tick(at(THU, 7, 11), rec)
        self.assertEqual(rec.calls, [])  # and no power-off for a TV that never came on
        self.run_tick(at(THU, 6, 14), Recorder())  # inside grace on the same day is not retroactive

    def test_last_minute_inside_grace_still_turns_on(self):
        rec = Recorder()
        self.run_tick(at(THU, 6, 14, 59), rec)
        self.assertEqual(rec.calls[0], ("on", "boys-room"))

    def test_intent_is_on_disk_before_the_tv_is_touched(self):
        seen = []

        def spy(name):
            seen.append(json.loads(self.state.read_text())["tvs"][name].get("power_on_done"))

        actions = {"on": spy, "cast": lambda n: None, "off": lambda n: None}
        kt.tick(SCHEDULE, at(THU, 6, 0), self.state, actions, self.logs.append)
        self.assertEqual(len(seen), 2)
        self.assertTrue(all(seen))

    def test_unwritable_state_sends_nothing_and_logs_an_error(self):
        rec = Recorder()
        blocker = Path(self.tmp.name, "afile")
        blocker.write_text("x")
        bad_state = Path(blocker, "state.json")  # a file where a directory should be
        failures = kt.tick(SCHEDULE, at(THU, 6, 0), bad_state, rec.actions(), self.logs.append)
        self.assertEqual(rec.calls, [])
        self.assertEqual(failures, 1)
        self.assertEqual(len([m for m in self.logs if m.startswith("ERROR:")]), 1)

    def test_state_write_failing_after_a_send_does_not_repeat(self):
        rec = Recorder()
        real = kt.save_state
        calls = {"n": 0}

        def flaky(path, state):
            calls["n"] += 1
            if calls["n"] > 1:
                raise kt.StateError("cannot write state file (OSError)")
            real(path, state)

        with mock.patch.object(kt, "save_state", flaky):
            self.run_tick(at(THU, 6, 0), rec)
        self.assertEqual(rec.calls, [("on", "boys-room")])  # on went out; nothing after the write failed
        rec2 = Recorder()
        self.run_tick(at(THU, 6, 1), rec2)
        self.assertEqual([c for c in rec2.calls if c[:2] == ("on", "boys-room")], [])

    def test_corrupt_state_file_means_already_acted(self):
        self.state.write_text("{garbage")
        rec = Recorder()
        for minute in (0, 1, 70):
            self.run_tick(at(THU, 6, 0) + dt.timedelta(minutes=minute), rec)
        self.assertEqual(rec.calls, [])
        self.assertEqual(len([m for m in self.logs if m.startswith("ERROR:")]), 1)
        # the next day starts clean
        self.run_tick(at(FRI, 6, 30), rec)
        self.assertEqual(rec.calls[0], ("on", "boys-room"))

    def test_boot_after_off_time_does_nothing(self):
        rec = Recorder()
        self.run_tick(at(THU, 7, 11), rec)
        self.assertEqual(rec.calls, [])

    def test_no_power_off_if_it_never_came_on(self):
        rec = Recorder(fail={("on", "boys-room")} | {("on", "girls-room")})
        for minute in range(0, 80):
            self.run_tick(at(THU, 6, 0) + dt.timedelta(minutes=minute), rec)
        self.assertFalse([c for c in rec.calls if c[0] == "off"])

    def test_late_power_off_is_skipped(self):
        rec = Recorder()
        self.run_tick(at(THU, 6, 0), rec)
        rec.calls.clear()
        self.run_tick(at(THU, 9, 0), rec)
        self.assertEqual(rec.calls, [])

    def test_failed_on_retries_then_stops(self):
        rec = Recorder(fail={("on", "boys-room")})
        failures = 0
        for minute in range(0, 20):
            failures += self.run_tick(at(THU, 6, 0) + dt.timedelta(minutes=minute), rec)
        self.assertEqual(len([c for c in rec.calls if c == ("on", "boys-room")]), kt.MAX_ATTEMPTS)
        self.assertEqual(failures, kt.MAX_ATTEMPTS)
        self.assertEqual(len([c for c in rec.calls if c == ("on", "girls-room")]), 1)
        self.assertTrue(any("boys-room: on failed" in m for m in self.logs))

    def test_failed_cast_retries_the_cast_only(self):
        rec = Recorder(fail={("cast", "girls-room")})
        self.run_tick(at(THU, 6, 0), rec)
        self.run_tick(at(THU, 6, 1), rec)
        self.assertEqual(len([c for c in rec.calls if c == ("on", "girls-room")]), 1)
        self.assertEqual(len([c for c in rec.calls if c == ("cast", "girls-room")]), 2)

    def test_new_day_resets_state(self):
        rec = Recorder()
        self.run_tick(at(THU, 6, 0), rec)
        self.run_tick(at(FRI, 6, 30), rec)
        self.assertEqual(len([c for c in rec.calls if c[0] == "on"]), 4)

    def test_dry_run_sends_and_saves_nothing(self):
        rec = Recorder()
        with mock.patch("builtins.print") as shown:
            self.run_tick(at(THU, 6, 0), rec, dry=True)
        self.assertEqual(rec.calls, [])
        self.assertFalse(self.state.exists())
        shown.assert_any_call("boys-room: would on")


class SecretTests(unittest.TestCase):
    TOKEN = "SECRETTOKEN123"
    IP = "10.9.8.7"

    def make_tv(self, tmp):
        Path(tmp, "boys-room.env").write_text(
            "VIZIO_BOYS_ROOM_IP=%s\nVIZIO_BOYS_ROOM_TOKEN='%s'\n" % (self.IP, self.TOKEN))
        return kt.Tv("boys-room", tmp)

    def test_env_parse_and_missing_key_names_only_the_key(self):
        with tempfile.TemporaryDirectory() as tmp:
            self.make_tv(tmp)
            Path(tmp, "girls-room.env").write_text("VIZIO_GIRLS_ROOM_IP=%s\n" % self.IP)
            with self.assertRaises(kt.TvError) as ctx:
                kt.Tv("girls-room", tmp)
            self.assertIn("VIZIO_GIRLS_ROOM_TOKEN", str(ctx.exception))
            self.assertNotIn(self.IP, str(ctx.exception))

    def test_errors_never_carry_the_token_or_ip(self):
        with tempfile.TemporaryDirectory() as tmp:
            tv = self.make_tv(tmp)
            with mock.patch("urllib.request.urlopen",
                            side_effect=urllib.error.URLError("https://%s %s" % (self.IP, self.TOKEN))):
                with self.assertRaises(kt.TvError) as ctx:
                    tv.power_key("off")
            self.assertNotIn(self.TOKEN, str(ctx.exception))
            self.assertNotIn(self.IP, str(ctx.exception))

    def test_token_goes_in_a_header_not_the_url_or_catt_command(self):
        with tempfile.TemporaryDirectory() as tmp:
            tv = self.make_tv(tmp)
            seen = {}

            class Resp:
                def __enter__(self): return self
                def __exit__(self, *a): return False
                def read(self): return b'{"STATUS":{"RESULT":"SUCCESS"}}'

            def fake(req, timeout, context):
                seen["req"] = req
                return Resp()

            with mock.patch("urllib.request.urlopen", fake):
                tv.power_key("off")
            req = seen["req"]
            self.assertNotIn(self.TOKEN, req.full_url)
            self.assertEqual(req.get_header("Auth"), self.TOKEN)
            self.assertEqual(json.loads(req.data)["KEYLIST"][0]["CODE"], 0)
            with mock.patch.object(kt.time, "sleep"), mock.patch.object(kt.subprocess, "run") as run:
                run.return_value = mock.Mock(returncode=0, stdout="", stderr="")
                tv.cast("/fake/catt")
            self.assertNotIn(self.TOKEN, " ".join(run.call_args[0][0]))
            self.assertEqual(run.call_args[0][0][-2:], ["cast_site", kt.BOARD_URL])

    def test_failed_cast_message_is_scrubbed(self):
        with tempfile.TemporaryDirectory() as tmp:
            tv = self.make_tv(tmp)
            bad = mock.Mock(returncode=1, stdout="", stderr="no device at %s" % self.IP)
            with mock.patch.object(kt.time, "sleep"), mock.patch.object(kt.subprocess, "run", return_value=bad):
                with self.assertRaises(kt.TvError) as ctx:
                    tv.cast("/fake/catt")
            self.assertNotIn(self.IP, str(ctx.exception))


class OffSticksTests(unittest.TestCase):
    """The off step stops the cast, powers off, and checks it stayed off. No TV, no network."""

    DASHCAST = "84912283"

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        Path(self.tmp.name, "boys-room.env").write_text("VIZIO_BOYS_ROOM_IP=10.9.8.7\nVIZIO_BOYS_ROOM_TOKEN=t\n")
        self.tv = kt.Tv("boys-room", self.tmp.name)
        self.now = 0.0
        self.events = []  # (seconds, what)
        self.logs = []
        self.app = None  # what the receiver reports: None is idle
        self.power = lambda t: "off"  # power state at fake time t
        patches = [
            mock.patch.object(kt.time, "sleep", self.sleep),
            mock.patch.object(kt.time, "monotonic", lambda: self.now),
            mock.patch.object(self.tv, "_catt", self.catt),
            mock.patch.object(self.tv, "power_key", lambda state: self.events.append((self.now, "key " + state))),
            mock.patch.object(self.tv, "power_mode", self.read_power),
        ]
        for patch in patches:
            patch.start()
            self.addCleanup(patch.stop)

    def sleep(self, seconds):
        self.now += max(0.0, seconds)

    def read_power(self):
        mode = self.power(self.now)
        self.events.append((self.now, "read " + mode))
        return mode

    def catt(self, catt, *args):
        self.events.append((self.now, "catt " + " ".join(args)))
        self.now += 1.0  # a catt call takes a moment
        if args[0] == "stop":
            self.app = None
        if args[0] == "info":
            return mock.Mock(returncode=0, stdout=json.dumps({"app_id": self.app}), stderr="")
        return mock.Mock(returncode=0, stdout="", stderr="")

    def off(self):
        self.tv.power_off_verified("/fake/catt", self.logs.append)

    def names(self):
        return [what for _, what in self.events]

    def test_cast_is_stopped_before_power_off(self):
        self.app = self.DASHCAST
        self.off()
        names = self.names()
        self.assertLess(names.index("catt stop"), names.index("key off"))
        # the receiver was read idle after the stop and before the power-off
        self.assertIn("catt info -j", names[names.index("catt stop"):names.index("key off")])
        self.assertTrue(any("receiver idle" in m for m in self.logs))

    def test_idle_receiver_is_not_stopped(self):
        self.off()
        self.assertNotIn("catt stop", self.names())

    def test_success_first_try_reads_at_5_30_60_90(self):
        self.off()
        sent = [t for t, what in self.events if what == "key off"]
        self.assertEqual(len(sent), 1)
        reads = [t - sent[0] for t, what in self.events if what.startswith("read")]
        self.assertEqual(reads, [5, 30, 60, 90])
        self.assertEqual(self.logs[-1], "boys-room: power off 1 of 3, then 5s off, 30s off, 60s off, 90s off")

    def test_bounce_back_stops_the_cast_again_and_retries(self):
        self.app = self.DASHCAST

        def power(t):
            sent = [x for x, what in self.events if what == "key off"]
            if len(sent) == 1 and t - sent[0] >= 30:
                self.app = self.DASHCAST  # the receiver woke the TV back up
                return "on"
            return "off"

        self.power = power
        self.off()
        names = self.names()
        self.assertEqual(names.count("key off"), 2)
        self.assertEqual(names.count("catt stop"), 2)
        second_off = len(names) - 1 - names[::-1].index("key off")
        self.assertLess(len(names) - 1 - names[::-1].index("catt stop"), second_off)
        self.assertIn("boys-room: power off 1 of 3, then 5s off, 30s on", self.logs)
        self.assertTrue(self.logs[-1].startswith("boys-room: power off 2 of 3"))
        self.assertFalse(any(m.startswith("ERROR") for m in self.logs))

    def test_three_bounces_log_error_and_raise(self):
        self.power = lambda t: "on"
        with self.assertRaises(kt.OffDidNotStick):
            self.off()
        self.assertEqual(self.names().count("key off"), kt.OFF_SENDS)
        self.assertEqual(kt.OFF_SENDS, 3)
        self.assertEqual(self.logs[-1], "ERROR: boys-room: still on after 3 power-offs")

    def test_stop_wait_is_bounded(self):
        self.app = self.DASHCAST

        def stubborn(catt, *args):
            self.events.append((self.now, "catt " + " ".join(args)))
            self.now += 1.0
            return mock.Mock(returncode=0, stdout=json.dumps({"app_id": self.DASHCAST}), stderr="")

        with mock.patch.object(self.tv, "_catt", stubborn):
            self.off()
        first_off = [t for t, what in self.events if what == "key off"][0]
        self.assertLessEqual(first_off, kt.STOP_WAIT_SECONDS + 3)
        self.assertTrue(any("not idle" in m for m in self.logs))

    def test_manual_off_that_does_not_stick_exits_nonzero(self):
        log = Path(self.tmp.name, "kids-tv.log")
        with mock.patch.object(kt.Tv, "power_off_verified", side_effect=kt.OffDidNotStick("boys-room: still on")), \
                mock.patch.object(kt.Tv, "cast_uptime", return_value="1 s"), mock.patch("sys.stderr"):
            rc = kt.main(["--config-dir", self.tmp.name, "--log", str(log), "off", "--tv", "boys-room"])
        self.assertEqual(rc, 1)

    def test_tick_never_repeats_an_off_that_did_not_stick(self):
        state = Path(self.tmp.name, "state.json")
        logs = []
        offs = []

        def off(name):
            offs.append(name)
            raise kt.OffDidNotStick(name + ": still on after 3 power-offs")

        actions = {"on": lambda n: None, "cast": lambda n: None, "off": off}
        kt.tick(SCHEDULE, at(THU, 6, 0), state, actions, logs.append)
        failures = [kt.tick(SCHEDULE, at(THU, 7, 10) + dt.timedelta(minutes=m), state, actions, logs.append)
                    for m in range(0, 25)]
        self.assertEqual(offs, ["boys-room", "girls-room"])
        self.assertEqual(failures[0], 2)
        self.assertEqual(sum(failures[1:]), 0)
        saved = json.loads(state.read_text())["tvs"]
        self.assertTrue(saved["boys-room"]["off_done"])


# ------------------------------------------------------------ follow-up tests

IP = "10.9.8.7"


def tv_dir(tmp, keys=("boys-room", "girls-room")):
    for key in keys:
        prefix = "VIZIO_%s_" % key.upper().replace("-", "_")
        Path(tmp, key + ".env").write_text("%sIP=%s\n%sTOKEN=t0ken\n" % (prefix, IP, prefix))


class Resp:
    def __init__(self, body: bytes):
        self.body = body

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def read(self):
        return self.body


class ErrorDetailTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        tv_dir(self.tmp.name)
        self.tv = kt.Tv("boys-room", self.tmp.name)

    def test_describe_error_has_errno_and_strerror(self):
        exc = urllib.error.URLError(OSError(65, "No route to host"))
        self.assertEqual(kt.describe_error(exc), "URLError(OSError): [Errno 65] No route to host")
        self.assertEqual(kt.describe_error(ConnectionRefusedError(61, "Connection refused")),
                         "ConnectionRefusedError: [Errno 61] Connection refused")
        self.assertEqual(kt.describe_error(subprocess.TimeoutExpired(["catt", "-d", IP], 30)),
                         "TimeoutExpired: no answer in 30 s")

    def test_request_logs_the_full_reason_and_no_address(self):
        exc = urllib.error.URLError(OSError(65, "No route to host"))
        with mock.patch("urllib.request.urlopen", side_effect=exc):
            with self.assertRaises(kt.TvUnreachable) as ctx:
                self.tv.power_key("on")
        self.assertIn("[Errno 65] No route to host", str(ctx.exception))
        self.assertNotIn(IP, str(ctx.exception))

    def test_unreachable_versus_an_answer(self):
        self.assertTrue(kt.is_unreachable(urllib.error.URLError(ConnectionRefusedError(61, "refused"))))
        self.assertTrue(kt.is_unreachable(urllib.error.URLError("timed out")))
        self.assertTrue(kt.is_unreachable(ConnectionResetError()))
        self.assertFalse(kt.is_unreachable(urllib.error.HTTPError("u", 403, "Forbidden", {}, None)))
        self.assertFalse(kt.is_unreachable(ValueError("bad json")))
        with mock.patch("urllib.request.urlopen", side_effect=urllib.error.HTTPError("u", 403, "Forbidden", {}, None)):
            with self.assertRaises(kt.TvError) as ctx:
                self.tv.power_key("on")
        self.assertNotIsInstance(ctx.exception, kt.TvUnreachable)
        self.assertIn("HTTP 403", str(ctx.exception))

    def test_catt_failure_carries_its_stderr_tail_with_any_address_redacted(self):
        bad = mock.Mock(returncode=1, stdout="", stderr="trace\\nNo device at 192.168.7.50 or %s\\n" % IP)
        with mock.patch.object(kt.subprocess, "run", return_value=bad):
            with self.assertRaises(kt.TvError) as ctx:
                self.tv.cast_app("/fake/catt")
        text = str(ctx.exception)
        self.assertIn("exit 1", text)
        self.assertIn("No device at <ip>", text)
        self.assertNotIn("192.168", text)
        self.assertNotIn(IP, text)

    def test_catt_timeout_is_named(self):
        with mock.patch.object(kt.subprocess, "run", side_effect=subprocess.TimeoutExpired(["catt", IP], 30)):
            with self.assertRaises(kt.TvError) as ctx:
                self.tv.cast_app("/fake/catt")
        self.assertIn("TimeoutExpired: no answer in 30 s", str(ctx.exception))
        self.assertNotIn(IP, str(ctx.exception))

    def test_ipv6_short_forms_are_redacted_and_times_are_not(self):
        for text in ("fe80::1", "::1", "fe80::1%en0", "2001:db8::8a2e:370:7334", "2001:db8:0:0:0:0:2:1",
                     "::ffff:10.1.2.3", "fe80::1%en0.", "10.1.2.3"):
            self.assertEqual(kt.redact_ips("at %s now" % text), "at <ip>%s now" % ("." if text.endswith(".") else ""), text)
        for text in ("06:00:00", "2026-11-02T06:00:00-08:00", "ON_145 06:00", "a:b", "07:30:01.123"):
            self.assertEqual(kt.redact_ips(text), text)

    def test_mac_addresses_are_redacted(self):
        for text in ("aa:bb:cc:dd:ee:0f", "AA-BB-CC-DD-EE-0F", "00:1A:2b:3C:4d:5E"):
            self.assertEqual(kt.redact_ips("player %s down" % text), "player <mac> down", text)
        self.assertEqual(kt.redact_ips("uid RINCON_AABBCCDDEE0F01400 at 10.1.2.3"), "uid RINCON_<mac>01400 at <ip>")
        for text in ("06:00:00", "2026-11-02T06:00:00-08:00", "aa:bb:cc:dd:ee", "ON_145 06:00"):
            self.assertEqual(kt.redact_ips(text), text)
        exc = urllib.error.URLError(OSError(64, "Host aa:bb:cc:dd:ee:0f is down"))
        self.assertEqual(kt.redact_ips(kt.describe_error(exc)), "URLError(OSError): [Errno 64] Host <mac> is down")

    def test_http_client_errors_are_tv_errors(self):
        import http.client
        with mock.patch("urllib.request.urlopen", side_effect=http.client.RemoteDisconnected("closed")):
            with self.assertRaises(kt.TvUnreachable):
                self.tv.power_key("on")
        with mock.patch("urllib.request.urlopen", side_effect=http.client.BadStatusLine("x")):
            with self.assertRaises(kt.TvError) as ctx:
                self.tv.power_key("on")
        self.assertIn("BadStatusLine", str(ctx.exception))

class PowerModeTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        tv_dir(self.tmp.name)
        self.tv = kt.Tv("boys-room", self.tmp.name)

    def test_odd_answers_read_unknown(self):
        cases = [({"ITEMS": [{"VALUE": 1}]}, "on"), ({"ITEMS": [{"VALUE": 0}]}, "off"), ({}, "unknown"),
                 ({"ITEMS": "x"}, "unknown"), ({"ITEMS": [5]}, "unknown"), ({"ITEMS": []}, "unknown"),
                 ({"ITEMS": [{"VALUE": "1"}]}, "unknown"), ({"ITEMS": [{"VALUE": 2}]}, "unknown")]
        for payload, want in cases:
            with mock.patch.object(self.tv, "_request", return_value=payload):
                self.assertEqual(self.tv.power_mode(), want, payload)

    def test_a_non_object_answer_is_an_error(self):
        with mock.patch("urllib.request.urlopen", return_value=Resp(b"[1]")):
            with self.assertRaises(kt.TvError):
                self.tv.power_mode()


class OffVerifyFollowUpTests(OffSticksTests):
    """Unknown is not off, never re-sends; cast status failing during the stop-wait."""

    def test_unreachable_readings_never_resend_and_do_not_count_as_off(self):
        def unreachable():
            self.events.append((self.now, "read failed"))
            raise kt.TvUnreachable("boys-room: request failed: URLError(OSError): [Errno 65] No route to host")

        with mock.patch.object(self.tv, "power_mode", unreachable):
            with self.assertRaises(kt.OffDidNotStick) as ctx:
                self.off()
        self.assertEqual(self.names().count("key off"), 1)
        self.assertIn("not confirmed off", str(ctx.exception))
        self.assertEqual(self.logs[-2], "boys-room: power off 1 of 3, then 5s unknown, 30s unknown, 60s unknown, 90s unknown")
        self.assertTrue(self.logs[-1].startswith("ERROR: boys-room: not confirmed off"))

    def test_unknown_reading_then_off_is_off(self):
        self.power = lambda t: "unknown" if t < 40 else "off"
        self.off()
        self.assertEqual(self.names().count("key off"), 1)
        self.assertFalse(any(m.startswith("ERROR") for m in self.logs))

    def test_unknown_after_an_on_bounce_stops_resending(self):
        def power(t):
            sent = [x for x, what in self.events if what == "key off"]
            return "on" if len(sent) == 1 else "unknown"

        self.power = power
        with self.assertRaises(kt.OffDidNotStick):
            self.off()
        self.assertEqual(self.names().count("key off"), 2)

    def test_cast_status_timing_out_during_stop_wait_still_powers_off(self):
        self.app = self.DASHCAST
        calls = {"n": 0}

        def slow(catt, *args):
            self.events.append((self.now, "catt " + " ".join(args)))
            self.now += 1.0
            calls["n"] += 1
            if args[0] == "info" and calls["n"] > 1:
                raise subprocess.TimeoutExpired(["catt", IP, "info"], 30)
            return mock.Mock(returncode=0, stdout=json.dumps({"app_id": self.DASHCAST}), stderr="")

        with mock.patch.object(self.tv, "_catt", slow):
            self.off()
        self.assertEqual(self.names().count("key off"), 1)
        line = [m for m in self.logs if "not idle" in m][0]
        self.assertIn("no answer in 30 s", line)
        self.assertNotIn(IP, " ".join(self.logs))

    def test_cast_status_failing_before_and_during_stop_wait_still_powers_off(self):
        def broken(catt, *args):
            self.events.append((self.now, "catt " + " ".join(args)))
            self.now += 1.0
            if args[0] == "info":
                return mock.Mock(returncode=2, stdout="", stderr="Error: device %s not found" % IP)
            return mock.Mock(returncode=0, stdout="", stderr="")

        with mock.patch.object(self.tv, "_catt", broken):
            self.off()
        names = self.names()
        self.assertLess(names.index("catt stop"), names.index("key off"))
        self.assertTrue(any("stopping anyway" in m and "exit 2" in m for m in self.logs))
        self.assertTrue(any("not idle" in m and "exit 2" in m for m in self.logs))
        self.assertNotIn(IP, " ".join(self.logs))


class ManualOffAllTests(unittest.TestCase):
    def test_off_all_keeps_going_logs_once_and_exits_nonzero(self):
        with tempfile.TemporaryDirectory() as tmp:
            tv_dir(tmp)
            log = Path(tmp, "kids-tv.log")
            tried = []

            def off(self_tv, catt, log_fn):
                tried.append(self_tv.name)
                if self_tv.name == "boys-room":
                    log_fn("ERROR: boys-room: still on after 3 power-offs")
                    raise kt.OffDidNotStick("boys-room: still on after 3 power-offs")

            with mock.patch.object(kt.Tv, "power_off_verified", off), \
                    mock.patch.object(kt.Tv, "cast_uptime", return_value="5 s"), \
                    mock.patch("sys.stderr"), mock.patch("builtins.print"):
                rc = kt.main(["--config-dir", tmp, "--log", str(log), "off", "--tv", "all"])
            self.assertEqual(rc, 1)
            self.assertEqual(tried, ["boys-room", "girls-room"])
            text = log.read_text()
            self.assertEqual(text.count("still on"), 1)
            self.assertIn("girls-room: manual off sent", text)

    def test_manual_lock_file_that_cannot_be_opened_logs_one_error_and_exits_1(self):
        with tempfile.TemporaryDirectory() as tmp:
            tv_dir(tmp)
            log = Path(tmp, "kids-tv.log")
            blocker = Path(tmp, "not-a-dir")
            blocker.write_text("")  # the state directory is a file, so the lock file cannot be opened
            with mock.patch.object(kt.Tv, "power_off_verified", side_effect=AssertionError("sent")), \
                    mock.patch("sys.stderr") as err, mock.patch("builtins.print"):
                rc = kt.main(["--config-dir", tmp, "--log", str(log), "--state", str(blocker / "state.json"),
                              "off", "--tv", "boys-room"])
            self.assertEqual(rc, 1)
            text = log.read_text()
            self.assertEqual(text.count("ERROR"), 1)
            self.assertIn("boys-room: cannot open the TV lock file", text)
            self.assertNotIn("Traceback", text)
            self.assertEqual(sum("ERROR" in str(c) for c in err.write.call_args_list), 1)

    def test_off_all_goes_on_past_a_first_tv_whose_lock_file_cannot_be_opened(self):
        with tempfile.TemporaryDirectory() as tmp:
            tv_dir(tmp)
            log = Path(tmp, "kids-tv.log")
            Path(tmp, "kids-tv-boys-room.lock").mkdir()  # a directory where the lock file should be
            tried = []
            with mock.patch.object(kt.Tv, "power_off_verified", lambda tv, catt, log_fn: tried.append(tv.name)), \
                    mock.patch.object(kt.Tv, "cast_uptime", return_value="5 s"), \
                    mock.patch("sys.stderr"), mock.patch("builtins.print"):
                rc = kt.main(["--config-dir", tmp, "--log", str(log), "--state", str(Path(tmp, "state.json")),
                              "off", "--tv", "all"])
            self.assertEqual(rc, 1)
            self.assertEqual(tried, ["girls-room"])
            text = log.read_text()
            self.assertEqual(text.count("ERROR"), 1)
            self.assertIn("boys-room: cannot open the TV lock file", text)
            self.assertIn("girls-room: manual off sent", text)

    def test_off_all_goes_on_past_an_unreachable_first_tv(self):
        with tempfile.TemporaryDirectory() as tmp:
            tv_dir(tmp)
            log = Path(tmp, "kids-tv.log")
            tried = []

            def off(self_tv, catt, log_fn):
                tried.append(self_tv.name)
                if self_tv.name == "boys-room":
                    raise kt.TvUnreachable("boys-room: request failed: URLError(OSError): [Errno 64] Host is down")

            with mock.patch.object(kt.Tv, "power_off_verified", off), \
                    mock.patch.object(kt.Tv, "cast_uptime", return_value="5 s"), \
                    mock.patch("sys.stderr"), mock.patch("builtins.print"):
                rc = kt.main(["--config-dir", tmp, "--log", str(log), "--state", tmp + "/s.json",
                              "off", "--tv", "all"])
            self.assertEqual(rc, 1)
            self.assertEqual(tried, ["boys-room", "girls-room"])
            text = log.read_text()
            self.assertEqual(text.count("Host is down"), 1)
            self.assertIn("ERROR: boys-room: request failed", text)
            self.assertIn("girls-room: manual off sent", text)

    def test_on_all_skips_the_cast_of_a_tv_whose_on_failed(self):
        with tempfile.TemporaryDirectory() as tmp:
            tv_dir(tmp)
            sent = []

            def key(self_tv, state):
                if self_tv.name == "boys-room":
                    raise kt.TvError("boys-room: TV answered BLOCKED")
                sent.append((self_tv.name, "on"))

            with mock.patch.object(kt.Tv, "power_key", key), \
                    mock.patch.object(kt.Tv, "cast", lambda self_tv, catt: sent.append((self_tv.name, "cast"))), \
                    mock.patch.object(kt.Tv, "cast_uptime", return_value="5 s"), \
                    mock.patch("sys.stderr"), mock.patch("builtins.print"):
                rc = kt.main(["--config-dir", tmp, "--log", tmp + "/l.log", "--state", tmp + "/s.json",
                              "on", "--tv", "all"])
            self.assertEqual(rc, 1)
            self.assertEqual(sent, [("girls-room", "on"), ("girls-room", "cast")])

    def test_make_actions_uses_the_log_it_is_given(self):
        logs = []
        args = mock.Mock(config_dir="/nonexistent", catt="/fake/catt", log="/nonexistent/should-not-be-used.log")
        with mock.patch.object(kt, "Log", side_effect=AssertionError("a second Log")), \
                mock.patch.object(kt.Tv, "__init__", lambda self, name, d, log=None: setattr(self, "name", name)), \
                mock.patch.object(kt.Tv, "cast_uptime", return_value="42 s"), \
                mock.patch.object(kt.Tv, "power_key"), \
                mock.patch.object(kt.Tv, "power_off_verified", lambda self, catt, log: log("off verified")):
            actions = kt.make_actions(args, logs.append)
            actions["on"]("girls-room")
            actions["off"]("girls-room")
        self.assertEqual(logs, ["girls-room: cast uptime at on: 42 s", "girls-room: cast uptime at off: 42 s",
                                "off verified"])


class UptimeTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        tv_dir(self.tmp.name)
        self.tv = kt.Tv("girls-room", self.tmp.name)

    def test_reads_only_the_uptime_field(self):
        body = json.dumps({"uptime": 223.9, "name": "a room", "ssid": "home"}).encode()
        seen = {}

        def fake(url, timeout):
            seen["url"] = url
            return Resp(body)

        with mock.patch("urllib.request.urlopen", fake):
            self.assertEqual(self.tv.cast_uptime(), "223 s")
        self.assertTrue(seen["url"].endswith(":8008/setup/eureka_info"))

    def test_unreadable_uptime_never_raises_and_has_no_address(self):
        with mock.patch("urllib.request.urlopen", side_effect=urllib.error.URLError(OSError(61, "Connection refused"))):
            text = self.tv.cast_uptime()
        self.assertIn("[Errno 61] Connection refused", text)
        self.assertNotIn(IP, text)
        with mock.patch("urllib.request.urlopen", return_value=Resp(b'{"name": "x"}')):
            self.assertEqual(self.tv.cast_uptime(), "unreadable (no uptime field)")


class MdnsTests(unittest.TestCase):
    OUT = (b"Lookup Girls._viziocast._tcp.local\n"
           b" 7:30:01.123  Girls._viziocast._tcp.local. can be reached at Girls-tv.local.:7345 (interface 7)\n")

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        tv_dir(self.tmp.name)
        self.addCleanup(kt.TV_MDNS.clear)

    GET = (b"Timestamp     A/R  Flags  IF  Hostname         Address    TTL\n"
           b" 7:30:02.001  Add  40000002  7  Girls-tv.local.  10.1.1.9   120\n")

    def test_lookup_parses_dns_sd_after_its_timeout(self):
        def fake(cmd, **kw):
            self.assertEqual(kw["timeout"], kt.MDNS_SECONDS)
            raise subprocess.TimeoutExpired(cmd, 4, output=self.OUT if cmd[1] == "-L" else self.GET)

        with mock.patch.object(kt.subprocess, "run", side_effect=fake) as run, \
                mock.patch.object(kt.socket, "gethostbyname", side_effect=AssertionError("unbounded lookup")):
            self.assertEqual(kt.mdns_lookup("Girls"), "10.1.1.9")
        self.assertEqual([c[0][0] for c in run.call_args_list],
                         [["dns-sd", "-L", "Girls", "_viziocast._tcp", "local"], ["dns-sd", "-G", "v4", "Girls-tv.local"]])

    def test_host_lookup_that_finds_nothing_in_time(self):
        with mock.patch.object(kt.subprocess, "run",
                               side_effect=lambda cmd, **kw: (_ for _ in ()).throw(
                                   subprocess.TimeoutExpired(cmd, 4, output=self.OUT if cmd[1] == "-L" else b""))):
            self.assertIsNone(kt.mdns_lookup("Girls"))

    def test_lookup_finds_nothing(self):
        with mock.patch.object(kt.subprocess, "run", side_effect=subprocess.TimeoutExpired(["dns-sd"], 4, output=b"")):
            self.assertIsNone(kt.mdns_lookup("Girls"))
        with mock.patch.object(kt.subprocess, "run", side_effect=OSError()):
            self.assertIsNone(kt.mdns_lookup("Girls"))

    def test_unreachable_tv_is_found_by_name_and_retried_there(self):
        kt.apply_local_config({"tvs": {"girls-room": {"env_file": "girls-room.env", "prefix": "VIZIO_GIRLS_ROOM_",
                                                      "mdns_name": "Girls"}}})
        logs = []
        tv = kt.Tv("girls-room", self.tmp.name, logs.append)
        hosts = []

        def fake(req, timeout, context):
            hosts.append(req.host)
            if req.host.startswith(IP):
                raise urllib.error.URLError(OSError(65, "No route to host"))
            return Resp(b'{"STATUS": {"RESULT": "SUCCESS"}}')

        with mock.patch("urllib.request.urlopen", fake), \
                mock.patch.object(kt, "mdns_lookup", return_value="10.1.1.9") as lookup:
            tv.power_key("on")
        lookup.assert_called_once_with("Girls")
        self.assertEqual(hosts, [IP + ":7345", "10.1.1.9:7345"])
        self.assertEqual(logs, ["girls-room: no answer at the configured address; using the address mDNS found"])

    def test_no_name_means_no_lookup(self):
        tv = kt.Tv("girls-room", self.tmp.name)
        with mock.patch("urllib.request.urlopen", side_effect=urllib.error.URLError(OSError(65, "No route"))), \
                mock.patch.object(kt, "mdns_lookup") as lookup:
            with self.assertRaises(kt.TvUnreachable):
                tv.power_key("on")
        lookup.assert_not_called()

    def test_bad_mdns_name_in_config_is_an_error(self):
        with self.assertRaises(kt.ScheduleError):
            kt.apply_local_config({"tvs": {"girls-room": {"env_file": "g.env", "prefix": "G_", "mdns_name": ""}}})


class LockTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        tv_dir(self.tmp.name)

    def hold(self, name):
        """Hold a TV's lock as another kids-tv.py would (flock is per open file)."""
        import fcntl
        handle = open(Path(self.tmp.name, "kids-tv-%s.lock" % name), "a")
        fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        self.addCleanup(handle.close)
        return handle

    def test_lock_is_exclusive_and_released(self):
        with kt.tv_lock(self.tmp.name, "boys-room") as first:
            self.assertTrue(first)
            with kt.tv_lock(self.tmp.name, "boys-room") as second:
                self.assertFalse(second)
            with kt.tv_lock(self.tmp.name, "girls-room") as other:
                self.assertTrue(other)
        with kt.tv_lock(self.tmp.name, "boys-room") as again:
            self.assertTrue(again)

    def test_tick_skips_a_locked_tv_and_does_it_next_minute(self):
        state = Path(self.tmp.name, "state.json")
        logs = []
        rec = Recorder()
        handle = self.hold("boys-room")
        kt.tick(SCHEDULE, at(THU, 6, 0), state, rec.actions(), logs.append)
        self.assertEqual(rec.calls, [("on", "girls-room"), ("cast", "girls-room")])
        self.assertIn("boys-room: another kids-tv command is using this TV; on skipped this tick", logs)
        handle.close()
        kt.tick(SCHEDULE, at(THU, 6, 1), state, rec.actions(), logs.append)
        self.assertEqual(rec.calls[2:], [("on", "boys-room"), ("cast", "boys-room")])

    def test_manual_command_waits_then_gives_up_and_still_does_the_other_tv(self):
        self.hold("boys-room")
        clock = {"t": 0.0}

        def sleep(seconds):
            clock["t"] += seconds

        log = Path(self.tmp.name, "l.log")
        with mock.patch.object(kt.time, "monotonic", lambda: clock["t"]), \
                mock.patch.object(kt.time, "sleep", sleep), \
                mock.patch.object(kt.Tv, "power_off_verified", lambda self_tv, catt, log: None), \
                mock.patch.object(kt.Tv, "cast_uptime", return_value="5 s"), \
                mock.patch("sys.stderr"), mock.patch("builtins.print"):
            rc = kt.main(["--config-dir", self.tmp.name, "--log", str(log), "--state",
                          str(Path(self.tmp.name, "s.json")), "off", "--tv", "all"])
        self.assertEqual(rc, 1)
        self.assertGreaterEqual(clock["t"], kt.LOCK_WAIT_SECONDS)
        self.assertLess(clock["t"], kt.LOCK_WAIT_SECONDS + 2)
        text = log.read_text()
        self.assertIn("ERROR: boys-room: another kids-tv command kept this TV busy for 120 s; manual off not sent", text)
        self.assertIn("girls-room: manual off sent", text)

    def test_manual_command_gets_the_lock_once_it_is_free(self):
        handle = self.hold("girls-room")
        clock = {"t": 0.0}

        def sleep(seconds):
            clock["t"] += seconds
            if clock["t"] >= 5:
                handle.close()

        with mock.patch.object(kt.time, "monotonic", lambda: clock["t"]), mock.patch.object(kt.time, "sleep", sleep), \
                mock.patch.object(kt.Tv, "power_mode", return_value="on"), mock.patch("builtins.print") as shown:
            rc = kt.main(["--config-dir", self.tmp.name, "--log", self.tmp.name + "/l.log", "--state",
                          self.tmp.name + "/s.json", "status", "--tv", "girls-room"])
        self.assertEqual(rc, 0)
        shown.assert_any_call("girls-room: on")


class AlertTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.alert = Path(self.tmp.name, "sub", "kids-tv-alert.json")
        self.state = Path(self.tmp.name, "state.json")
        self.logs = []

    def alerts(self):
        return json.loads(self.alert.read_text())["alerts"] if self.alert.exists() else []

    def test_path_is_overridable_and_defaults_outside_the_repo(self):
        with mock.patch.dict(os.environ, {"KIDS_TV_ALERT": str(self.alert)}):
            self.assertEqual(kt.default_alert_path(), self.alert)
        with mock.patch.dict(os.environ):
            os.environ.pop("KIDS_TV_ALERT", None)
            path = kt.default_alert_path()
        self.assertTrue(str(path).endswith("Library/Application Support/morning-board/kids-tv-alert.json"))
        self.assertNotIn(str(ROOT), str(path))

    def test_once_per_tv_step_and_day(self):
        now = at(THU, 6, 0)
        for _ in range(3):
            kt.write_alert(self.alert, THU, "girls-room", "on", "girls-room: request failed", now, self.logs.append)
        kt.write_alert(self.alert, THU, "girls-room", "off", "girls-room: still on", now, self.logs.append)
        kt.write_alert(self.alert, FRI, "girls-room", "on", "girls-room: request failed", now, self.logs.append)
        self.assertEqual([(a["date"], a["tv"], a["step"]) for a in self.alerts()],
                         [("2026-10-29", "girls-room", "on"), ("2026-10-29", "girls-room", "off"),
                          ("2026-10-30", "girls-room", "on")])
        self.assertEqual(set(self.alerts()[0]), {"date", "tv", "step", "error", "at"})
        self.assertEqual(len([m for m in self.logs if m.startswith("ALERT: ")]), 3)
        self.assertFalse(Path(self.tmp.name, "sub", "kids-tv-alert.tmp").exists())

    def test_damaged_file_starts_over_and_unwritable_is_noted(self):
        self.alert.parent.mkdir()
        self.alert.write_text("{nope")
        kt.write_alert(self.alert, THU, "boys-room", "on", "x", at(THU, 6, 0), self.logs.append)
        self.assertEqual(len(self.alerts()), 1)
        blocker = Path(self.tmp.name, "afile")
        blocker.write_text("x")
        kt.write_alert(Path(blocker, "a.json"), THU, "boys-room", "on", "x", at(THU, 6, 0), self.logs.append)
        self.assertIn("alert file not written", self.logs[-1])

    def tick(self, now, actions):
        return kt.tick(SCHEDULE, now, self.state, actions, self.logs.append, alert_path=self.alert)

    def test_first_failed_on_alerts_at_once_and_only_once(self):
        rec = Recorder(fail={("on", "boys-room")})
        self.tick(at(THU, 6, 0), rec.actions())
        self.assertEqual([(a["tv"], a["step"]) for a in self.alerts()], [("boys-room", "on")])
        self.assertIn("boom", self.alerts()[0]["error"])
        for minute in range(1, 10):
            self.tick(at(THU, 6, minute), rec.actions())
        self.assertEqual(len(self.alerts()), 1)
        self.assertEqual(len([c for c in rec.calls if c == ("on", "boys-room")]), kt.MAX_ATTEMPTS)

    def test_off_that_does_not_stick_alerts(self):
        def off(name):
            raise kt.OffDidNotStick(name + ": still on after 3 power-offs")

        actions = {"on": lambda n: None, "cast": lambda n: None, "off": off}
        self.tick(at(THU, 6, 0), actions)
        self.tick(at(THU, 7, 10), actions)
        self.assertEqual([(a["tv"], a["step"]) for a in self.alerts()], [("boys-room", "off"), ("girls-room", "off")])

    def test_restarting_tv_is_retried_for_4_minutes_before_the_alert(self):
        tries = []

        def on(name):
            tries.append(name)
            if name == "girls-room":
                raise kt.TvUnreachable("girls-room: request failed: URLError(ConnectionRefusedError): [Errno 61] refused")

        actions = {"on": on, "cast": lambda n: None, "off": lambda n: None}
        for minute in range(0, 4):
            self.tick(at(THU, 6, minute), actions)
        self.assertEqual(self.alerts(), [])
        self.assertEqual(tries.count("girls-room"), 4)
        self.assertTrue(all("maybe restarting" in m for m in self.logs if "girls-room: on failed" in m))
        self.tick(at(THU, 6, 4), actions)
        self.assertEqual([(a["tv"], a["step"]) for a in self.alerts()], [("girls-room", "on")])
        self.assertIn("try 1 of 4", [m for m in self.logs if "girls-room: on failed" in m][-1])
        for minute in range(5, 12):
            self.tick(at(THU, 6, minute), actions)
        self.assertEqual(len(self.alerts()), 1)
        self.assertEqual(tries.count("girls-room"), 4 + kt.MAX_ATTEMPTS)

    def test_restart_that_comes_back_in_time_sends_no_alert(self):
        state = {"n": 0}

        def on(name):
            if name == "boys-room":
                state["n"] += 1
                if state["n"] < 3:
                    raise kt.TvUnreachable("boys-room: request failed: URLError(OSError): [Errno 65] No route to host")

        cast = []
        actions = {"on": on, "cast": cast.append, "off": lambda n: None}
        for minute in range(0, 4):
            self.tick(at(THU, 6, minute), actions)
        self.assertEqual(self.alerts(), [])
        self.assertIn("boys-room", cast)


class PlanZoneNitTests(unittest.TestCase):
    def test_plan_reads_times_in_the_schedule_zone_like_tick(self):
        seen = []
        real = kt.plan_for

        def spy(schedule, day, now=None, **_extra):
            seen.append(now)
            return real(schedule, day, now)

        with tempfile.TemporaryDirectory() as tmp, mock.patch.object(kt, "plan_for", spy), \
                mock.patch("builtins.print"):
            sched = Path(tmp, "schedule.json")
            sched.write_text(json.dumps(SCHEDULE))
            kt.main(["--schedule", str(sched), "--log", tmp + "/l.log", "plan", "--date", "2026-10-29"])
        self.assertEqual(str(seen[0].tzinfo), "America/Los_Angeles")

    def test_naive_generated_at_is_schedule_zone_time(self):
        now = dt.datetime(2026, 10, 29, 6, 0, tzinfo=LA)
        stamp = kt.parse_generated_at("2026-10-28T20:15:00", now)
        self.assertEqual(stamp, dt.datetime(2026, 10, 28, 20, 15, tzinfo=LA))


# ------------------------------------------------------------------- Sonos

BOYS_UID = "RINCON_BOYS000000000001400"
GIRLS_UID = "RINCON_GIRLS00000000001400"
OTHER_UID = "RINCON_OTHER00000000001400"
QUEUE = "file:///jffs/settings/savedqueues.rsq#0"
ALBUM = "x-rincon-cpcontainer:album-made-up"
DIDL = '<DIDL-Lite xmlns="urn:schemas-upnp-org:metadata-1-0/DIDL-Lite/"><item><dc:title>x &amp; y</dc:title></item></DIDL-Lite>'


def backup_doc():
    def alarm(aid, room, uid, uri, volume, linked):
        return {"alarm_id": aid, "room": room, "zone_uid": uid, "start_time": "06:00:00", "recurrence": "ON_145",
                "enabled": False, "volume": volume, "program_uri": uri, "program_metadata_title": "t",
                "program_metadata": DIDL, "duration": "01:00:00", "include_linked_zones": linked,
                "play_mode": "SHUFFLE", "note": "made up"}
    return {"zones": [], "alarms": [alarm("18", "Room One", BOYS_UID, QUEUE, 13, False),
                                    alarm("5", "Room Two", GIRLS_UID, ALBUM, 10, True)]}


def listed(aid, uid, uri, enabled="0", start="06:00:00", rec="ON_145", volume="10", linked="1"):
    return {"ID": aid, "StartTime": start, "Duration": "01:00:00", "Recurrence": rec, "Enabled": enabled,
            "RoomUUID": uid, "ProgramURI": uri, "ProgramMetaData": DIDL, "PlayMode": "SHUFFLE",
            "Volume": volume, "IncludeLinkedZones": linked}


class FakeSonos:
    """Answers SOAP calls like a Sonos household, from a list of alarms. No network."""

    def __init__(self, alarms, transport="PLAYING", play_works=True, ignore_writes=False):
        self.alarms = alarms
        self.transport = dict.fromkeys(("10.0.0.21", "10.0.0.22"), transport)
        self.play_works = play_works
        self.ignore_writes = ignore_writes
        self.calls = []
        self.next_id = 40
        self.start_key = "StartTime"  # current firmware lists StartLocalTime

    def answer(self, action, inner):
        return Resp(('<s:Envelope xmlns:s="http://schemas.xmlsoap.org/soap/envelope/"><s:Body>'
                     '<u:%sResponse xmlns:u="urn:x">%s</u:%sResponse></s:Body></s:Envelope>'
                     % (action, inner, action)).encode())

    def urlopen(self, req, timeout=None):
        action = req.get_header("Soapaction").strip('"').split("#")[1]
        body = ET.fromstring(req.data)
        args = {}
        for el in body.iter():
            if el.tag.endswith("}" + action):
                args = {c.tag: c.text or "" for c in el}
        host = req.host.split(":")[0]
        self.calls.append((action, args))
        if action == "ListAlarms":
            xml = "<Alarms>%s</Alarms>" % "".join(
                "<Alarm %s/>" % " ".join("%s=%s" % (k, quoteattr(v)) for k, v in a.items()) for a in self.alarms)
            return self.answer(action, "<CurrentAlarmList>%s</CurrentAlarmList><CurrentAlarmListVersion>v</CurrentAlarmListVersion>" % escape(xml))
        if action in ("CreateAlarm", "UpdateAlarm"):
            if not self.ignore_writes:
                fields = {(self.start_key if k == "StartLocalTime" else k): v for k, v in args.items()}
                if action == "CreateAlarm":
                    fields["ID"] = str(self.next_id)
                    self.alarms.append(fields)
                else:
                    for a in self.alarms:
                        if a["ID"] == args["ID"]:
                            a.update(fields)
            return self.answer(action, "<AssignedID>%d</AssignedID>" % self.next_id if action == "CreateAlarm" else "")
        if action == "GetTransportInfo":
            return self.answer(action, "<CurrentTransportState>%s</CurrentTransportState>" % self.transport[host])
        if action == "Play":
            if self.play_works:
                self.transport[host] = "PLAYING"
            return self.answer(action, "")
        raise AssertionError(action)

    def writes(self):
        return [(a, args) for a, args in self.calls if a in ("CreateAlarm", "UpdateAlarm", "Play")]


class SonosTests(unittest.TestCase):
    SUN = dt.date(2026, 11, 1)
    MON = dt.date(2026, 11, 2)

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        backup = Path(self.tmp.name, "alarms-backup.json")
        backup.write_text(json.dumps(backup_doc()))
        kt.apply_sonos_config({"backup": str(backup), "rooms": {
            "boys-room": {"room": "Room One", "ip": "10.0.0.21"}, "girls-room": {"room": "Room Two", "ip": "10.0.0.22"}}})
        self.addCleanup(kt.apply_sonos_config, None)
        self.state = Path(self.tmp.name, "kids-sonos-state.json")
        self.alert = Path(self.tmp.name, "alert.json")
        self.logs = []
        self.other = listed("7", OTHER_UID, QUEUE, enabled="1", start="07:00:00", rec="DAILY")
        self.fake = FakeSonos([listed("5", GIRLS_UID, ALBUM), dict(self.other)])
        sleep = mock.patch.object(kt.time, "sleep")
        sleep.start()
        self.addCleanup(sleep.stop)

    def tick(self, now, dry=False):
        with mock.patch("urllib.request.urlopen", self.fake.urlopen):
            return kt.sonos_tick(SCHEDULE, now, self.state, self.alert, self.logs.append, dry_run=dry)

    def alarm(self, uid):
        return [a for a in self.fake.alarms if a["RoomUUID"] == uid]

    def alerts(self):
        return json.loads(self.alert.read_text())["alerts"] if self.alert.exists() else []

    def owned(self):
        path = Path(self.tmp.name, "kids-sonos-alarms.json")
        return json.loads(path.read_text()) if path.exists() else {}

    def test_evening_sets_tomorrows_run_day_alarm_and_creates_the_missing_one(self):
        self.assertEqual(self.tick(dt.datetime(2026, 11, 1, 20, 29, tzinfo=LA)), 0)
        self.assertEqual(self.fake.calls, [])  # before 20:30 nothing
        self.assertEqual(self.tick(dt.datetime(2026, 11, 1, 20, 30, tzinfo=LA)), 0)
        girls = self.alarm(GIRLS_UID)
        self.assertEqual(len(girls), 1)
        self.assertEqual((girls[0]["ID"], girls[0]["Enabled"], girls[0]["StartTime"], girls[0]["Recurrence"]),
                         ("5", "1", "06:00:00", "ON_1"))  # Monday only
        self.assertEqual((girls[0]["ProgramURI"], girls[0]["Volume"], girls[0]["IncludeLinkedZones"]), (ALBUM, "10", "1"))
        boys = self.alarm(BOYS_UID)
        self.assertEqual(len(boys), 1)
        self.assertEqual({k: boys[0][k] for k in ("Enabled", "StartTime", "Recurrence", "ProgramURI", "Volume",
                                                  "Duration", "PlayMode", "IncludeLinkedZones", "ProgramMetaData")},
                         {"Enabled": "1", "StartTime": "06:00:00", "Recurrence": "ON_1", "ProgramURI": QUEUE,
                          "Volume": "13", "Duration": "01:00:00", "PlayMode": "SHUFFLE", "IncludeLinkedZones": "0",
                          "ProgramMetaData": DIDL})
        self.assertEqual(self.alarm(OTHER_UID), [self.other])  # another room's alarm is never changed
        updates = [args for a, args in self.fake.calls if a == "UpdateAlarm"]
        self.assertEqual([u["ID"] for u in updates], ["5"])
        # every write is followed by a re-read
        actions = [a for a, _ in self.fake.calls]
        for i, name in enumerate(actions):
            if name in ("CreateAlarm", "UpdateAlarm"):
                self.assertEqual(actions[i + 1], "ListAlarms")
        self.assertIn("boys-room: sonos alarm for 2026-11-02: created from the backup (ID 40), re-read: on 06:00 ON_1",
                      self.logs)
        self.assertIn("girls-room: sonos alarm for 2026-11-02: updated (ID 5), re-read: on 06:00 ON_1", self.logs)
        owned = self.owned()
        self.assertEqual((owned["boys-room"]["id"], owned["boys-room"]["from"]), ("40", "created"))
        self.assertEqual((owned["girls-room"]["id"], owned["girls-room"]["from"]), ("5", "backup"))

    def test_evening_sync_uses_the_resolved_override_time(self):
        # Monday's weekday override loses to the one date. Both rooms get 06:22, not the schedule's 06:00.
        times = Path(self.tmp.name, "times.json")
        times.write_text(json.dumps({
            "weekdays": {"monday": {"alarm": "06:15", "leaveBy": "07:20"}},
            "dates": {"2026-11-02": {"alarm": "06:22", "leaveBy": "07:33"}}}))
        with mock.patch.dict(os.environ, {"KIDS_TV_TIMES": str(times)}):
            self.tick(dt.datetime(2026, 11, 1, 20, 30, tzinfo=LA))
        self.assertEqual(self.alarm(GIRLS_UID)[0]["StartTime"], "06:22:00")
        self.assertEqual(self.alarm(BOYS_UID)[0]["StartTime"], "06:22:00")
        self.assertEqual(self.alarm(GIRLS_UID)[0]["Recurrence"], "ON_1")
        self.assertEqual(self.alarm(GIRLS_UID)[0]["Enabled"], "1")

    def test_evening_sync_turns_tomorrows_alarm_off_when_times_is_broken(self):
        # Last week's repeating alarm is armed. A bad times file must turn it off.
        self.fake.alarms[0].update(Enabled="1", Recurrence="ON_145", StartTime="06:00:00")
        self.fake.alarms.append(listed("18", BOYS_UID, QUEUE, enabled="1", start="06:00:00", rec="ON_145"))
        times = Path(self.tmp.name, "times.json")
        times.write_text("{not json")
        when = dt.datetime(2026, 11, 1, 20, 30, tzinfo=LA)
        with mock.patch.dict(os.environ, {"KIDS_TV_TIMES": str(times)}):
            self.assertEqual(self.tick(when), 0)
            self.assertEqual(self.tick(when.replace(minute=31)), 0)
        self.assertEqual(self.alarm(GIRLS_UID)[0]["Enabled"], "0")
        self.assertEqual(self.alarm(BOYS_UID)[0]["Enabled"], "0")
        self.assertEqual(self.alarm(OTHER_UID)[0]["Enabled"], "1")
        updates = [args for action, args in self.fake.writes() if action == "UpdateAlarm"]
        self.assertEqual(sorted(u["ID"] for u in updates), ["18", "5"])
        self.assertTrue(all(u["Enabled"] == "0" for u in updates))
        alerts = self.alerts()
        self.assertEqual([(a["date"], a["tv"], a["step"]) for a in alerts], [("2026-11-02", "schedule", "times")])
        self.assertIn("nothing runs", alerts[0]["error"])
        self.assertEqual(len([m for m in self.logs if str(m).startswith("ALERT:")]), 1)

    def fresh_evening(self, when=dt.datetime(2026, 11, 1, 20, 30, tzinfo=LA)):
        if self.state.exists():
            self.state.unlink()
        self.fake.calls.clear()
        return self.tick(when)

    def test_a_created_alarm_that_is_later_deleted_alerts_and_is_never_recreated(self):
        self.fresh_evening()
        self.fake.alarms = [a for a in self.fake.alarms if a["ID"] != "40"]
        self.fresh_evening()
        self.assertNotIn("CreateAlarm", [a for a, _ in self.fake.calls])
        self.assertEqual(self.alarm(BOYS_UID), [])
        boys = [a for a in self.alerts() if a["tv"] == "boys-room" and a["step"] == "sonos-sync"]
        self.assertEqual(len(boys), 1)
        self.assertIn("alarm 40 that this job owns is gone from the room; not creating another", boys[0]["error"])

    def test_only_the_owned_alarm_id_is_touched(self):
        # Another alarm in the girls' room with the same source, and one in the boys' room: never written.
        twin = listed("9", GIRLS_UID, ALBUM, enabled="0")
        stray = listed("12", BOYS_UID, QUEUE, enabled="0")
        self.fake.alarms += [dict(twin), dict(stray)]
        self.fresh_evening()
        self.assertEqual([a for a in self.fake.alarms if a["ID"] == "9"], [twin])
        self.assertEqual([a for a in self.fake.alarms if a["ID"] == "12"], [stray])
        self.assertEqual(sorted(args["ID"] for a, args in self.fake.calls if a == "UpdateAlarm"), ["5"])

    def test_the_backup_alarm_gone_after_it_was_adopted_alerts(self):
        self.fresh_evening()
        self.fake.alarms = [a for a in self.fake.alarms if a["ID"] != "5"]
        self.fresh_evening()
        self.assertEqual(self.alarm(GIRLS_UID), [])
        self.assertIn("alarm 5 that this job owns is gone",
                      [a for a in self.alerts() if a["tv"] == "girls-room"][0]["error"])

    def test_configured_alarm_id_wins_and_is_never_replaced(self):
        kt.sonos_config["rooms"]["girls-room"]["alarm_id"] = "9"
        self.fake.alarms.append(listed("9", GIRLS_UID, ALBUM, enabled="0"))
        self.fresh_evening()
        self.assertEqual([args["ID"] for a, args in self.fake.calls if a == "UpdateAlarm"], ["9"])
        self.assertEqual(self.alarm(GIRLS_UID)[0]["Enabled"], "0")  # alarm 5 left alone
        self.fake.alarms = [a for a in self.fake.alarms if a["ID"] != "9"]
        self.fresh_evening()
        self.assertEqual([a for a, _ in self.fake.calls if a in ("UpdateAlarm", "CreateAlarm")],
                         [])  # boys' alarm already right; girls' configured alarm gone: alert only
        self.assertIn("alarm 9 that this job owns is gone",
                      [a for a in self.alerts() if a["tv"] == "girls-room"][0]["error"])

    def test_an_unconfirmed_create_is_never_repeated(self):
        self.fake.next_id = 0
        orig = self.fake.answer
        self.fake.answer = lambda action, inner: orig(action, "<AssignedID></AssignedID>" if action == "CreateAlarm" else inner)
        self.fresh_evening()
        self.assertEqual(self.owned()["boys-room"].keys(), {"creating"})
        self.fresh_evening()
        self.assertEqual([a for a, _ in self.fake.calls].count("CreateAlarm"), 0)
        self.assertTrue(any("never confirmed" in m for m in self.logs))

    def test_non_run_day_with_no_owned_alarm_creates_nothing(self):
        self.fake.alarms = [dict(self.other)]
        self.fresh_evening(dt.datetime(2026, 11, 2, 20, 30, tzinfo=LA))  # Tuesday is no board day
        self.assertEqual(self.fake.writes(), [])
        self.assertEqual(self.owned(), {})

    def test_evening_sync_is_once_a_day_and_idempotent(self):
        self.tick(dt.datetime(2026, 11, 1, 20, 30, tzinfo=LA))
        self.fake.calls.clear()
        self.tick(dt.datetime(2026, 11, 1, 20, 31, tzinfo=LA))
        self.assertEqual(self.fake.calls, [])
        self.state.unlink()  # a fresh state: it reads, finds both right, and writes nothing
        self.tick(dt.datetime(2026, 11, 1, 21, 0, tzinfo=LA))
        self.assertEqual([a for a, _ in self.fake.calls], ["ListAlarms", "ListAlarms"])
        self.assertTrue(any("already on 06:00 ON_1" in m for m in self.logs))

    def test_current_firmware_spelling_of_the_start_time(self):
        self.fake.start_key = "StartLocalTime"
        for alarm in self.fake.alarms:
            alarm["StartLocalTime"] = alarm.pop("StartTime")
        self.tick(dt.datetime(2026, 11, 1, 20, 30, tzinfo=LA))
        girls = self.alarm(GIRLS_UID)[0]
        self.assertEqual((girls["StartLocalTime"], girls["Recurrence"], girls["Enabled"]), ("06:00:00", "ON_1", "1"))
        self.state.unlink()
        self.fake.calls.clear()
        self.tick(dt.datetime(2026, 11, 1, 21, 0, tzinfo=LA))
        self.assertEqual([a for a, _ in self.fake.calls], ["ListAlarms", "ListAlarms"])

    def test_friday_uses_its_own_time_and_weekday(self):
        self.tick(dt.datetime(2026, 10, 29, 20, 30, tzinfo=LA))
        girls = self.alarm(GIRLS_UID)[0]
        self.assertEqual((girls["StartTime"], girls["Recurrence"], girls["Enabled"]), ("06:30:00", "ON_5", "1"))

    def test_non_run_day_turns_it_off_and_a_missing_alarm_stays_missing(self):
        self.fake.alarms[0].update(Enabled="1", Recurrence="ON_1")
        self.tick(dt.datetime(2026, 11, 2, 20, 30, tzinfo=LA))  # Monday evening: Tuesday is no board day
        girls = self.alarm(GIRLS_UID)[0]
        self.assertEqual((girls["Enabled"], girls["Recurrence"], girls["StartTime"]), ("0", "ON_1", "06:00:00"))
        self.assertEqual(self.alarm(BOYS_UID), [])
        self.assertNotIn("CreateAlarm", [a for a, _ in self.fake.calls])
        self.assertEqual(self.alarm(OTHER_UID), [self.other])

    def test_run_days_false_and_skip_list_turn_it_off(self):
        self.fake.alarms[0].update(Enabled="1", Recurrence="ON_1")
        doc = Path(self.tmp.name, "rd.json")
        doc.write_text(json.dumps(run_days_doc(CLOCK.isoformat(), dict(every_day_runs(), **{"2026-11-02": False}))))
        with mock.patch.dict(os.environ, {"KIDS_TV_RUN_DAYS": str(doc)}):
            self.tick(dt.datetime(2026, 11, 1, 20, 30, tzinfo=LA))
        self.assertEqual(self.alarm(GIRLS_UID)[0]["Enabled"], "0")

    def test_undecidable_tomorrow_is_retried_until_23_then_alerts_once(self):
        doc = Path(self.tmp.name, "rd.json")
        doc.write_text(json.dumps(run_days_doc("2026-10-01T20:15:00-07:00", every_day_runs())))
        with mock.patch.dict(os.environ, {"KIDS_TV_RUN_DAYS": str(doc)}):
            for hour, minute in ((20, 30), (20, 31), (21, 45), (22, 59)):
                self.assertEqual(self.tick(dt.datetime(2026, 11, 1, hour, minute, tzinfo=LA)), 0)
            self.assertEqual(self.alerts(), [])
            self.assertEqual(len([m for m in self.logs if "cannot tell yet" in m]), 2)  # once per room
            failed = self.tick(dt.datetime(2026, 11, 1, 23, 0, tzinfo=LA))
            self.tick(dt.datetime(2026, 11, 1, 23, 1, tzinfo=LA))
        self.assertEqual(failed, 2)
        self.assertEqual(self.fake.calls, [])
        self.assertEqual(sorted((a["tv"], a["step"]) for a in self.alerts()),
                         [("boys-room", "sonos-sync"), ("girls-room", "sonos-sync")])
        self.assertIn("stale", self.alerts()[0]["error"])
        self.assertIn("by 23:00", self.alerts()[0]["error"])

    def test_undecidable_tomorrow_that_becomes_clear_before_23_is_synced(self):
        doc = Path(self.tmp.name, "rd.json")
        doc.write_text(json.dumps(run_days_doc("2026-10-01T20:15:00-07:00", every_day_runs())))
        with mock.patch.dict(os.environ, {"KIDS_TV_RUN_DAYS": str(doc)}):
            self.tick(dt.datetime(2026, 11, 1, 20, 30, tzinfo=LA))
            doc.write_text(json.dumps(run_days_doc("2026-11-01T21:00:00-08:00", every_day_runs())))
            self.tick(dt.datetime(2026, 11, 1, 21, 5, tzinfo=LA))
        self.assertEqual(self.alerts(), [])
        self.assertEqual(self.alarm(GIRLS_UID)[0]["Enabled"], "1")

    def test_owned_alarm_record_is_stamped_with_the_ticks_now(self):
        now = dt.datetime(2026, 11, 1, 20, 30, tzinfo=LA)
        self.tick(now)
        self.assertEqual({k: v["at"] for k, v in self.owned().items()},
                         {"boys-room": "2026-11-01T20:30:00-08:00", "girls-room": "2026-11-01T20:30:00-08:00"})

    def test_reread_that_does_not_match_fails_retries_and_alerts_once(self):
        self.fake.ignore_writes = True
        for minute in range(30, 40):
            self.tick(dt.datetime(2026, 11, 1, 20, minute, tzinfo=LA))
        updates = [a for a, _ in self.fake.calls if a == "UpdateAlarm"]
        self.assertEqual(len(updates), kt.MAX_ATTEMPTS)
        self.assertTrue(any("re-read does not match" in m for m in self.logs))
        self.assertEqual([a["tv"] for a in self.alerts() if a["step"] == "sonos-sync"], ["boys-room", "girls-room"])

    def run_morning(self, readings, minutes=range(0, 6)):
        """readings: room address -> list of states, one per read; the last repeats."""
        seq = {ip: list(v) for ip, v in readings.items()}
        orig = self.fake.urlopen

        def urlopen(req, timeout=None):
            host = req.host.split(":")[0]
            if req.get_header("Soapaction").endswith('#GetTransportInfo"') and host in seq:
                states = seq[host]
                self.fake.transport[host] = states.pop(0) if len(states) > 1 else states[0]
            return orig(req, timeout)

        self.fake.urlopen = urlopen
        for minute in minutes:
            self.tick(dt.datetime(2026, 11, 2, 6, minute, tzinfo=LA))

    def calls_to(self, action):
        return [a for a, _ in self.fake.calls if a == action]

    def test_morning_room_that_never_played_gets_one_play_and_an_alert(self):
        self.run_morning({"10.0.0.22": ["STOPPED"], "10.0.0.21": ["PLAYING"]})
        self.assertEqual(len(self.calls_to("Play")), 1)
        self.assertEqual([(a["tv"], a["step"]) for a in self.alerts()], [("girls-room", "sonos")])
        self.assertIn("did not play in the 2 min after alarm", self.alerts()[0]["error"])
        # girls: 06:00, 06:01, 06:02 reads, then one more after Play; boys: one read at 06:00
        self.assertEqual(len(self.calls_to("GetTransportInfo")), 5)

    def test_morning_room_that_played_then_stopped_is_left_alone(self):
        self.run_morning({"10.0.0.22": ["PAUSED_PLAYBACK", "PLAYING", "STOPPED"], "10.0.0.21": ["PLAYING"]})
        self.assertEqual(self.calls_to("Play"), [])
        self.assertEqual(self.alerts(), [])
        self.assertEqual(len(self.calls_to("GetTransportInfo")), 3)  # read until seen playing, then never again
        state = json.loads(self.state.read_text())
        self.assertEqual(set(state["check"]["girls-room"]), {"ok"})

    def test_morning_room_still_playing_is_read_once(self):
        self.run_morning({"10.0.0.22": ["PLAYING"], "10.0.0.21": ["PLAYING"]})
        self.assertEqual(self.calls_to("Play"), [])
        self.assertEqual(self.alerts(), [])
        self.assertEqual(len(self.calls_to("GetTransportInfo")), 2)
        self.assertIn("girls-room: sonos playing after alarm", self.logs)

    def poll_morning(self, plays_from=None, plays_for=0):
        """launchd ticks at 05:59:30, 06:00:30, ...: each polls, as main() does, on a fake clock.
        The girls-room speaker plays for plays_for seconds from plays_from; boys-room plays throughout."""
        clock = {"t": 1000.0}
        tick_at = {}
        orig = self.fake.urlopen

        def sleep(seconds):
            clock["t"] += seconds

        def urlopen(req, timeout=None):
            wall = tick_at["now"] + dt.timedelta(seconds=clock["t"] - tick_at["mono"])
            playing = plays_from is not None and plays_from <= wall < plays_from + dt.timedelta(seconds=plays_for)
            self.fake.transport["10.0.0.22"] = "PLAYING" if playing else "STOPPED"
            return orig(req, timeout)

        with mock.patch.object(kt.time, "monotonic", lambda: clock["t"]), mock.patch.object(kt.time, "sleep", sleep), \
                mock.patch("urllib.request.urlopen", urlopen):
            for second in range(30, 400, 60):
                now = dt.datetime(2026, 11, 2, 5, 59, tzinfo=LA) + dt.timedelta(seconds=second)
                clock["t"] = 1000.0 + second  # launchd starts one tick a minute
                tick_at.update(now=now, mono=clock["t"])
                kt.sonos_tick(SCHEDULE, now, self.state, self.alert, self.logs.append, poll_from=clock["t"])
                self.assertLessEqual(clock["t"] - tick_at["mono"], kt.SONOS_TICK_BUDGET)  # under the 60 s interval

    def test_a_ten_second_play_then_stop_counts_as_fired(self):
        self.poll_morning(dt.datetime(2026, 11, 2, 6, 0, tzinfo=LA), plays_for=10)
        self.assertEqual(self.calls_to("Play"), [])
        self.assertEqual(self.alerts(), [])
        self.assertEqual(set(json.loads(self.state.read_text())["check"]["girls-room"]), {"ok"})
        self.assertIn("girls-room: sonos playing after alarm", self.logs)

    def test_polled_room_that_never_played_gets_one_play_and_an_alert(self):
        self.poll_morning()
        self.assertEqual(len(self.calls_to("Play")), 1)
        self.assertEqual([(a["tv"], a["step"]) for a in self.alerts()], [("girls-room", "sonos")])
        reads = json.loads(self.state.read_text())["check"]["girls-room"]["reads"]
        self.assertGreater(reads, 20)  # every 5 s from 05:59:30 to 06:02, carried across ticks
        self.assertIn("(%d reads, none playing)" % reads, self.alerts()[0]["error"])
        self.assertEqual(self.calls_to("GetTransportInfo").count("GetTransportInfo"), reads + 2)  # + boys, + after Play

    def test_silent_speakers_and_a_slow_tv_part_end_the_tick_within_its_budget(self):
        """Both speakers time out on every read; the TV part takes 0 to 55 s. Through main(), on a fake clock."""
        config = Path(self.tmp.name, "config.json")
        config.write_text(json.dumps({"sonos": {"backup": str(Path(self.tmp.name, "alarms-backup.json")), "rooms": {
            "boys-room": {"room": "Room One", "ip": "10.0.0.21"}, "girls-room": {"room": "Room Two", "ip": "10.0.0.22"}}}}))
        sched = Path(self.tmp.name, "schedule.json")
        sched.write_text(json.dumps(SCHEDULE))
        clock = {"t": 1000.0}
        timeouts = []

        def silent(req, timeout=None):
            timeouts.append(timeout)
            clock["t"] += timeout
            raise urllib.error.URLError(socket.timeout("timed out"))

        def sleep(seconds):
            clock["t"] += seconds

        for tv_seconds in (0, 20, 35, 44, 47, 55):
            for at in ("05:59:30", "06:00:30", "06:01:30"):
                self.state.unlink() if self.state.exists() else None

                def slow_tv_part(*args, **kwargs):
                    clock["t"] += tv_seconds
                    return 0

                start = clock["t"]
                with mock.patch.object(kt.time, "monotonic", lambda: clock["t"]), \
                        mock.patch.object(kt.time, "sleep", sleep), mock.patch("urllib.request.urlopen", silent), \
                        mock.patch.object(kt, "tick", slow_tv_part):
                    kt.main(["--schedule", str(sched), "--config", str(config), "--log", self.tmp.name + "/l.log",
                             "--state", str(Path(self.tmp.name, "kids-tv-state.json")), "--alert", str(self.alert),
                             "tick", "--now", "2026-11-02T" + at])
                elapsed = clock["t"] - start
                self.assertLessEqual(elapsed, max(tv_seconds, kt.SONOS_TICK_BUDGET), (tv_seconds, at))
                self.assertLess(elapsed, 60, (tv_seconds, at))
        self.assertTrue(timeouts)
        self.assertEqual(set(timeouts), {kt.SONOS_POLL_TIMEOUT})
        self.assertEqual(self.calls_to("Play"), [])

    def test_a_room_already_playing_a_minute_before_alarm_counts_as_fired(self):
        self.tick(dt.datetime(2026, 11, 2, 5, 59, tzinfo=LA))
        self.fake.transport["10.0.0.22"] = "STOPPED"
        for minute in range(0, 4):
            self.tick(dt.datetime(2026, 11, 2, 6, minute, tzinfo=LA))
        self.assertEqual(self.calls_to("Play"), [])
        self.assertEqual(self.alerts(), [])
        self.assertEqual(len(self.calls_to("GetTransportInfo")), 2)

    def test_watch_starts_one_minute_before_alarm(self):
        self.tick(dt.datetime(2026, 11, 2, 5, 58, 59, tzinfo=LA))
        self.assertEqual(self.fake.calls, [])
        self.tick(dt.datetime(2026, 11, 2, 5, 59, tzinfo=LA))
        self.assertEqual(self.calls_to("GetTransportInfo"), ["GetTransportInfo"] * 2)

    def test_play_check_off_never_sends_play_but_still_alerts(self):
        backup = Path(self.tmp.name, "alarms-backup.json")
        kt.apply_sonos_config({"backup": str(backup), "play_check": False, "rooms": {
            "boys-room": {"room": "Room One", "ip": "10.0.0.21"}, "girls-room": {"room": "Room Two", "ip": "10.0.0.22"}}})
        self.run_morning({"10.0.0.22": ["STOPPED"], "10.0.0.21": ["PLAYING"]})
        self.assertEqual(self.calls_to("Play"), [])
        alerts = self.alerts()
        self.assertEqual([(a["tv"], a["step"]) for a in alerts], [("girls-room", "sonos")])
        self.assertIn("play_check is off, so no Play sent", alerts[0]["error"])
        self.assertIn("alerted", json.loads(self.state.read_text())["check"]["girls-room"])
        with self.assertRaises(kt.ScheduleError):
            kt.apply_sonos_config({"backup": "b", "play_check": "no", "rooms": {}})

    def test_a_room_another_command_is_watching_is_skipped(self):
        self.fake.transport["10.0.0.22"] = "STOPPED"
        with kt.tv_lock(self.tmp.name, "sonos-girls-room") as held:
            self.assertTrue(held)
            self.tick(dt.datetime(2026, 11, 2, 6, 2, tzinfo=LA))
        self.assertEqual(self.calls_to("Play"), [])
        self.assertIn("girls-room: another kids-tv command is watching this room; skipped this tick", self.logs)
        self.tick(dt.datetime(2026, 11, 2, 6, 3, tzinfo=LA))
        self.assertEqual(len(self.calls_to("Play")), 1)

    def test_morning_failed_reads_count_as_not_playing(self):
        self.run_morning({"10.0.0.22": ["STOPPED"]}, minutes=[1])
        self.assertEqual(self.calls_to("Play"), [])  # still inside the window
        self.run_morning({"10.0.0.22": ["STOPPED"]}, minutes=[2])
        self.assertEqual(len(self.calls_to("Play")), 1)

    def test_morning_check_only_on_run_days(self):
        self.fake.transport["10.0.0.22"] = "STOPPED"
        self.tick(dt.datetime(2026, 10, 27, 6, 2, tzinfo=LA))  # Tuesday: no board, no check
        self.assertEqual(self.fake.calls, [])
        self.tick(dt.datetime(2026, 10, 30, 6, 32, tzinfo=LA))  # Friday: alarm 06:30, first tick after the window
        self.assertEqual([a for a, _ in self.fake.calls], ["GetTransportInfo", "GetTransportInfo", "Play",
                                                           "GetTransportInfo"])

    def test_http_client_errors_are_sonos_errors_and_never_break_the_tick(self):
        import http.client
        with mock.patch("urllib.request.urlopen", side_effect=http.client.IncompleteRead(b"")):
            with self.assertRaises(kt.SonosError) as ctx:
                kt.Speaker("girls-room", "10.0.0.22").list_alarms()
        self.assertIn("IncompleteRead", str(ctx.exception))
        reports = []
        with mock.patch("urllib.request.urlopen", self.fake.urlopen), \
                mock.patch.object(kt, "room_is_playing", side_effect=http.client.HTTPException("odd")):
            failed = kt.sonos_tick(SCHEDULE, dt.datetime(2026, 11, 2, 6, 2, tzinfo=LA), self.state, self.alert,
                                   self.logs.append, report=reports.append)
        self.assertEqual(failed, 1)
        self.assertEqual(reports, ["sonos: HTTPException: odd"])

    def test_unreachable_speaker_alerts_without_its_address(self):
        def down(req, timeout=None):
            raise urllib.error.URLError(OSError(64, "Host is down"))

        with mock.patch("urllib.request.urlopen", down):
            failed = kt.sonos_tick(SCHEDULE, dt.datetime(2026, 11, 2, 6, 2, tzinfo=LA), self.state, self.alert,
                                   self.logs.append)
        self.assertEqual(failed, 2)
        errors = [a["error"] for a in self.alerts()]
        self.assertIn("[Errno 64] Host is down", errors[0])
        self.assertIn("did not play", errors[0])
        self.assertNotIn("10.0.0.2", " ".join(errors + self.logs))

    def test_upnp_fault_is_named(self):
        def fault(req, timeout=None):
            raise urllib.error.HTTPError("u", 500, "Internal Server Error", {},
                                         io.BytesIO(b"<s:Fault><detail><UPnPError><errorCode>402</errorCode></UPnPError></detail></s:Fault>"))

        with mock.patch("urllib.request.urlopen", fault):
            with self.assertRaises(kt.SonosError) as ctx:
                kt.Speaker("girls-room", "10.0.0.22").list_alarms()
        self.assertEqual(str(ctx.exception), "girls-room: ListAlarms failed: HTTP 500 UPnP error 402")

    def test_dry_run_prints_and_sends_nothing(self):
        with mock.patch("builtins.print") as shown:
            self.tick(dt.datetime(2026, 11, 1, 20, 30, tzinfo=LA), dry=True)
            self.tick(dt.datetime(2026, 11, 2, 6, 2, tzinfo=LA), dry=True)
        self.assertEqual(self.fake.calls, [])
        self.assertFalse(self.state.exists())
        shown.assert_any_call("girls-room: would set the Sonos alarm for 2026-11-02: on 06:00")
        shown.assert_any_call("boys-room: would check the Sonos room is playing")

    def test_without_sonos_config_nothing_runs(self):
        kt.apply_sonos_config(None)
        with mock.patch("urllib.request.urlopen", side_effect=AssertionError("network")):
            self.assertEqual(kt.sonos_tick(SCHEDULE, dt.datetime(2026, 11, 1, 20, 30, tzinfo=LA), self.state,
                                           self.alert, self.logs.append), 0)

    def test_damaged_state_does_nothing_today(self):
        self.state.write_text("{garbage")
        errors = []
        with mock.patch("urllib.request.urlopen", self.fake.urlopen):
            kt.sonos_tick(SCHEDULE, dt.datetime(2026, 11, 1, 20, 30, tzinfo=LA), self.state, self.alert,
                          self.logs.append, report=errors.append)
            kt.sonos_tick(SCHEDULE, dt.datetime(2026, 11, 1, 20, 31, tzinfo=LA), self.state, self.alert,
                          self.logs.append, report=errors.append)
        self.assertEqual(self.fake.calls, [])
        self.assertEqual(len(errors), 1)

    def test_config_validation(self):
        for bad in ({"rooms": {}}, {"backup": "b", "rooms": {"kitchen": {"room": "K", "ip": "x"}}},
                    {"backup": "b", "rooms": {"boys-room": {"room": "", "ip": "x"}}}, "yes"):
            with self.assertRaises(kt.ScheduleError, msg=bad):
                kt.apply_sonos_config(bad)

    def test_sonos_day_digits(self):
        self.assertEqual([kt.sonos_day(self.SUN + dt.timedelta(days=i)) for i in range(7)],
                         ["0", "1", "2", "3", "4", "5", "6"])

    def test_tick_runs_sonos_even_when_the_tv_part_raises(self):
        with tempfile.TemporaryDirectory() as tmp:
            sched = Path(tmp, "schedule.json")
            sched.write_text(json.dumps(SCHEDULE))
            with mock.patch.object(kt, "tick", side_effect=kt.ScheduleError("boom")), \
                    mock.patch.object(kt, "sonos_tick", return_value=0) as sonos, \
                    mock.patch.object(kt, "apply_local_config"), mock.patch("sys.stderr"):
                rc = kt.main(["--schedule", str(sched), "--log", tmp + "/l.log", "--state", tmp + "/s.json",
                              "--alert", tmp + "/a.json", "tick", "--now", "2026-11-01T20:30:00"])
        self.assertEqual(rc, 1)
        sonos.assert_called_once()
        self.assertEqual(sonos.call_args[0][2], Path(tmp, "kids-sonos-state.json"))
        self.assertEqual(sonos.call_args[0][3], tmp + "/a.json")


class TestIsolationTests(unittest.TestCase):
    def test_default_paths_are_not_the_real_home(self):
        args = kt.build_parser().parse_args(["status"])
        for path in (args.state, args.log, args.config_dir):
            self.assertTrue(str(path).startswith(_NO_SKIP_DIR.name), path)


class PlistTests(unittest.TestCase):
    def test_plist_runs_tick_each_minute_and_is_parseable(self):
        path = ROOT / "launchd" / "com.davidcasas.morningboard.kids-tv.plist"
        data = plistlib.loads(path.read_bytes())
        self.assertEqual(data["Label"], "com.davidcasas.morningboard.kids-tv")
        self.assertEqual(data["ProgramArguments"][1], "__REPO__/scripts/kids-tv.py")
        self.assertEqual(data["ProgramArguments"][-1], "tick")
        self.assertEqual(data["StartInterval"], 60)
        self.assertTrue(data["RunAtLoad"])


# ------------------------------------------------------------- Cast protocol

import shutil
import ssl
import struct
import threading
import time


class FakeReceiver:
    """A Cast receiver on 127.0.0.1 over TLS (a self-signed certificate made for the test).

    It answers GET_STATUS, LAUNCH and STOP on the receiver namespace as a
    Chromecast does, records every message it gets as (namespace, dest, data),
    and before answering a LAUNCH sends a PING and a stale unsolicited status,
    so the client must answer heartbeats and wait for its own reply.
    """

    BACKDROP = {"appId": kt.BACKDROP_APP_ID, "isIdleScreen": True, "sessionId": "idle", "transportId": "idle"}

    def __init__(self, certfile, keyfile):
        self.apps = [dict(self.BACKDROP)]
        self.status_override = None  # a value here is sent as the status instead
        self.launch_error = None
        self.messages = []
        self.launches = 0
        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        ctx.load_cert_chain(certfile, keyfile)
        self.ctx = ctx
        self.sock = socket.socket()
        self.sock.bind(("127.0.0.1", 0))
        self.sock.listen(8)
        self.port = self.sock.getsockname()[1]
        self.thread = threading.Thread(target=self.serve, daemon=True)
        self.thread.start()

    def close(self):
        self.sock.close()

    def serve(self):
        while True:
            try:
                raw, _ = self.sock.accept()
            except OSError:
                return
            threading.Thread(target=self.handle, args=(raw,), daemon=True).start()

    def frame(self, conn, ns, data, source="receiver-0"):
        conn.sendall(kt.encode_cast_message(source, "sender-0", ns, json.dumps(data)))

    def status(self, request_id):
        status = self.status_override if self.status_override is not None else {
            "applications": [dict(a) for a in self.apps], "volume": {"level": 0.5, "muted": False}}
        return {"type": "RECEIVER_STATUS", "requestId": request_id, "status": status}

    def handle(self, raw):
        try:
            conn = self.ctx.wrap_socket(raw, server_side=True)
        except (OSError, ssl.SSLError):
            raw.close()
            return
        buf = b""
        with conn:
            while True:
                try:
                    chunk = conn.recv(65536)
                except OSError:
                    return
                if not chunk:
                    return
                buf += chunk
                while len(buf) >= 4 and len(buf) >= 4 + struct.unpack(">I", buf[:4])[0]:
                    size = struct.unpack(">I", buf[:4])[0]
                    msg = kt.decode_cast_message(buf[4:4 + size])
                    buf = buf[4 + size:]
                    self.answer(conn, msg)

    def answer(self, conn, msg):
        data = json.loads(msg["payload"])
        self.messages.append((msg["namespace"], msg["dest"], data))
        if msg["namespace"] != kt.NS_RECEIVER:
            return
        rid = data.get("requestId")
        if data["type"] == "GET_STATUS":
            self.frame(conn, kt.NS_RECEIVER, self.status(rid))
        elif data["type"] == "LAUNCH":
            self.frame(conn, kt.NS_HEARTBEAT, {"type": "PING"})
            self.frame(conn, kt.NS_RECEIVER, self.status(0))  # stale: from before the launch
            if self.launch_error:
                self.frame(conn, kt.NS_RECEIVER, {"type": "LAUNCH_ERROR", "requestId": rid,
                                                  "reason": self.launch_error})
                return
            self.launches += 1
            n = self.launches
            self.apps = [{"appId": data["appId"], "isIdleScreen": False, "sessionId": "session-%d" % n,
                          "transportId": "transport-%d" % n, "displayName": "DashCast"}]
            self.frame(conn, kt.NS_RECEIVER, self.status(rid))
        elif data["type"] == "STOP":
            self.apps = [dict(self.BACKDROP)]
            self.frame(conn, kt.NS_RECEIVER, self.status(rid))

    def sent(self, ns=None):
        return [(n, d, m) for n, d, m in self.messages if ns is None or n == ns]


OPENSSL = shutil.which("openssl")


@unittest.skipUnless(OPENSSL, "openssl makes the fake receiver's certificate")
class CastProtocolTests(unittest.TestCase):
    """The stdlib Cast client against a fake receiver over real TLS on 127.0.0.1. No TV, no LAN."""

    @classmethod
    def setUpClass(cls):
        cls.certdir = tempfile.TemporaryDirectory()
        cls.cert = os.path.join(cls.certdir.name, "cert.pem")
        cls.key = os.path.join(cls.certdir.name, "key.pem")
        subprocess.run([OPENSSL, "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-keyout", cls.key,
                        "-out", cls.cert, "-days", "1", "-subj", "/CN=fake-receiver"],
                       check=True, capture_output=True)

    @classmethod
    def tearDownClass(cls):
        cls.certdir.cleanup()

    def setUp(self):
        self.rx = FakeReceiver(self.cert, self.key)
        self.addCleanup(self.rx.close)
        port = mock.patch.object(kt, "CAST_PORT", self.rx.port)
        port.start()
        self.addCleanup(port.stop)
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        Path(self.tmp.name, "boys-room.env").write_text("VIZIO_BOYS_ROOM_IP=127.0.0.1\nVIZIO_BOYS_ROOM_TOKEN=fake-token-value\n")
        self.tv = kt.Tv("boys-room", self.tmp.name)
        self.logs = []

    def test_cast_site_launches_dashcast_then_sends_the_url_to_its_transport(self):
        app = kt.cast_site("127.0.0.1", kt.BOARD_URL)
        self.assertEqual(app["appId"], kt.DASHCAST_APP_ID)
        sent = self.rx.sent()
        kinds = [(ns, dest, data.get("type")) for ns, dest, data in sent if ns != kt.NS_HEARTBEAT]
        self.assertEqual(kinds, [
            (kt.NS_CONNECTION, "receiver-0", "CONNECT"),
            (kt.NS_RECEIVER, "receiver-0", "LAUNCH"),
            (kt.NS_CONNECTION, "transport-1", "CONNECT"),
            (kt.NS_DASHCAST, "transport-1", None),
            (kt.NS_RECEIVER, "receiver-0", "GET_STATUS"),
        ])
        launch = self.rx.sent(kt.NS_RECEIVER)[0][2]
        self.assertEqual(launch["appId"], "84912283")
        page = self.rx.sent(kt.NS_DASHCAST)[0][2]
        self.assertEqual({k: page[k] for k in ("url", "force", "reload", "reload_time", "sessionId")},
                         {"url": kt.BOARD_URL, "force": True, "reload": False, "reload_time": 0,
                          "sessionId": "session-1"})
        self.assertIn((kt.NS_HEARTBEAT, "receiver-0", {"type": "PONG"}), sent)

    def test_cast_site_relaunches_a_running_dashcast_and_uses_the_new_transport(self):
        self.rx.apps = [{"appId": kt.DASHCAST_APP_ID, "isIdleScreen": False, "sessionId": "old",
                         "transportId": "old-transport"}]
        kt.cast_site("127.0.0.1", kt.BOARD_URL)
        self.assertEqual(self.rx.launches, 1)
        self.assertEqual([d for ns, d, _ in self.rx.sent(kt.NS_DASHCAST)], ["transport-1"])

    def test_launch_error_fails_the_cast_with_its_reason(self):
        self.rx.launch_error = "NOT_FOUND"
        with mock.patch.object(kt, "CAST_SETTLE_SECONDS", 0), mock.patch.object(kt, "CAST_RETRY_SECONDS", 0), \
                mock.patch.object(kt, "CAST_TRIES", 2):
            with self.assertRaises(kt.TvError) as ctx:
                self.tv.cast()
        self.assertIn("LAUNCH_ERROR NOT_FOUND", str(ctx.exception))
        self.assertEqual(len([m for ns, _, m in self.rx.sent(kt.NS_RECEIVER) if m["type"] == "LAUNCH"]), 2)
        self.assertEqual(self.rx.sent(kt.NS_DASHCAST), [])

    def test_tv_cast_info_and_stop_end_to_end(self):
        with mock.patch.object(kt, "CAST_SETTLE_SECONDS", 0):
            self.tv.cast()
        self.assertEqual(self.tv.cast_app(), kt.DASHCAST_APP_ID)
        self.assertTrue(self.tv.stop_cast(None, self.logs.append))
        stop = [m for ns, _, m in self.rx.sent(kt.NS_RECEIVER) if m["type"] == "STOP"]
        self.assertEqual([m.get("sessionId") for m in stop], ["session-1"])
        self.assertIsNone(self.tv.cast_app())
        self.assertIn("boys-room: cast stopped, receiver idle", self.logs)

    def test_castcheck_casts_reads_and_stops(self):
        with mock.patch.object(kt, "CAST_SETTLE_SECONDS", 0):
            self.tv.castcheck(None, self.logs.append, wait=0)
        types = [m["type"] for ns, _, m in self.rx.sent(kt.NS_RECEIVER)]
        self.assertEqual(types.count("LAUNCH"), 1)
        self.assertEqual(types.count("STOP"), 1)
        self.assertIn("boys-room: castcheck: app running 0s after the cast: 84912283", self.logs)

    def test_empty_status_is_unknown_and_the_stop_is_sent_anyway(self):
        self.rx.apps = [{"appId": kt.DASHCAST_APP_ID, "isIdleScreen": False, "sessionId": "s", "transportId": "t"}]
        self.rx.status_override = {}
        with self.assertRaises(kt.TvError) as ctx:
            self.tv.cast_app()
        self.assertIn("unknown", str(ctx.exception))
        with mock.patch.object(kt, "STOP_WAIT_SECONDS", 0):
            self.tv.stop_cast(None, self.logs.append)
        stops = [m for ns, _, m in self.rx.sent(kt.NS_RECEIVER) if m["type"] == "STOP"]
        self.assertEqual(len(stops), 1)
        self.assertNotIn("sessionId", stops[0])
        self.assertTrue(any("stopping anyway" in m for m in self.logs))

    def test_power_off_over_cast_stops_the_board_before_the_key(self):
        self.rx.apps = [{"appId": kt.DASHCAST_APP_ID, "isIdleScreen": False, "sessionId": "s", "transportId": "t"}]
        events = []
        with mock.patch.object(kt.time, "sleep"), \
                mock.patch.object(self.tv, "power_key", lambda state: events.append("key " + state)), \
                mock.patch.object(self.tv, "power_mode", lambda: "off"):
            real_stop = kt.stop_app
            with mock.patch.object(kt, "stop_app", lambda host: (events.append("stop"), real_stop(host))):
                self.tv.power_off_verified(None, self.logs.append)
        self.assertEqual(events, ["stop", "key off"])

    def test_receiver_that_is_not_listening_is_a_scrubbed_tv_error(self):
        closed = socket.socket()
        closed.bind(("127.0.0.1", 0))
        port = closed.getsockname()[1]
        closed.close()
        kt.CAST_PORT = port  # restored by the CAST_PORT patch from setUp
        with self.assertRaises(kt.TvError) as ctx:
            self.tv.cast_app()
        self.assertIn("refused", str(ctx.exception))
        self.assertNotIn("fake-token-value", str(ctx.exception))
        self.assertNotIn("127.0.0.1", str(ctx.exception))


class CastMessageTests(unittest.TestCase):
    def test_encoding_matches_the_protobuf_wire_format(self):
        frame = kt.encode_cast_message("s", "d", "n", "{}")
        self.assertEqual(frame, bytes.fromhex("00000011" "0800" "120173" "1a0164" "22016e" "2800" "32027b7d"))

    def test_round_trip_with_long_and_unicode_payloads(self):
        payload = json.dumps({"url": "https://example.invalid/" + "x" * 300, "note": "caf\u00e9"})
        frame = kt.encode_cast_message("sender-0", "transport-9", kt.NS_DASHCAST, payload)
        self.assertEqual(struct.unpack(">I", frame[:4])[0], len(frame) - 4)
        self.assertEqual(kt.decode_cast_message(frame[4:]), {"source": "sender-0", "dest": "transport-9",
                                                            "namespace": kt.NS_DASHCAST, "payload": payload})

    def test_unknown_fields_are_skipped_and_damage_is_an_error(self):
        body = kt.encode_cast_message("a", "b", "c", "{}")[4:] + bytes.fromhex("4801") + bytes.fromhex("5a0178")
        self.assertEqual(kt.decode_cast_message(body)["payload"], "{}")
        for bad in (bytes.fromhex("12"), bytes.fromhex("1205ab"), bytes.fromhex("0d00000000")):
            with self.assertRaises(kt.CastError):
                kt.decode_cast_message(bad)

    def test_running_app_reads_idle_apps_and_unknown(self):
        dash = {"appId": kt.DASHCAST_APP_ID, "sessionId": "s"}
        self.assertEqual(kt.running_app({"applications": [dash]}), dash)
        self.assertIsNone(kt.running_app({"applications": [{"appId": kt.BACKDROP_APP_ID}]}))
        self.assertIsNone(kt.running_app({"applications": [{"appId": "X", "isIdleScreen": True}]}))
        self.assertIsNone(kt.running_app({"volume": {"level": 0.2}}))
        for status in (None, {}, [], {"applications": "x"}, {"applications": [5]}, {"applications": [{}]}):
            with self.assertRaises(kt.CastError, msg=status):
                kt.running_app(status)


class CattOptInTests(unittest.TestCase):
    """catt is used only when KIDS_TV_CATT (or --catt) names it; otherwise casting is over Cast."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        tv_dir(self.tmp.name)

    def run_cast(self, env):
        calls = []
        with mock.patch.dict(os.environ, env), mock.patch.object(kt.time, "sleep"), \
                mock.patch.object(kt.subprocess, "run", return_value=mock.Mock(returncode=0, stdout="", stderr="")) as run, \
                mock.patch.object(kt, "cast_site", lambda host, url: calls.append(url)), \
                mock.patch("builtins.print"):
            if "KIDS_TV_CATT" not in env:
                os.environ.pop("KIDS_TV_CATT", None)
            rc = kt.main(["--config-dir", self.tmp.name, "--log", self.tmp.name + "/l.log",
                          "--state", self.tmp.name + "/s.json", "cast", "--tv", "boys-room"])
        return rc, calls, run

    def test_default_casts_over_cast_and_never_runs_catt(self):
        rc, calls, run = self.run_cast({})
        self.assertEqual(rc, 0)
        self.assertEqual(calls, [kt.BOARD_URL])
        self.assertFalse(run.called)

    def test_kids_tv_catt_routes_the_cast_to_catt(self):
        rc, calls, run = self.run_cast({"KIDS_TV_CATT": "/fake/catt"})
        self.assertEqual(rc, 0)
        self.assertEqual(calls, [])
        cmd = run.call_args[0][0]
        self.assertEqual(cmd[0], "/fake/catt")
        self.assertEqual(cmd[-2:], ["cast_site", kt.BOARD_URL])

    def test_catt_info_with_no_app_id_is_unknown_and_stops_anyway(self):
        tv = kt.Tv("boys-room", self.tmp.name)
        names, logs = [], []

        def catt(path, *args):
            names.append(" ".join(args))
            return mock.Mock(returncode=0, stdout="{}", stderr="")

        with mock.patch.object(tv, "_catt", catt), mock.patch.object(kt, "STOP_WAIT_SECONDS", 0):
            tv.stop_cast("/fake/catt", logs.append)
        self.assertIn("stop", names)
        self.assertTrue(any("catt info gave no app_id, stopping anyway" in m for m in logs))


class CastAlertTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.state = Path(self.tmp.name, "state.json")
        self.alert = Path(self.tmp.name, "kids-tv-alert.json")
        self.logs = []

    def alerts(self):
        return json.loads(self.alert.read_text())["alerts"] if self.alert.exists() else []

    def test_first_cast_failure_and_the_last_try_alert_once_each(self):
        rec = Recorder(fail={("cast", "girls-room")})
        for minute in range(0, 12):
            kt.tick(SCHEDULE, at(THU, 6, 0) + dt.timedelta(minutes=minute), self.state, rec.actions(),
                    self.logs.append, alert_path=self.alert)
        self.assertEqual(len([c for c in rec.calls if c == ("cast", "girls-room")]), kt.MAX_ATTEMPTS)
        got = [(a["tv"], a["step"]) for a in self.alerts()]
        self.assertEqual(got, [("girls-room", "cast"), ("girls-room", "cast-final")])
        self.assertTrue(self.alerts()[0]["error"].startswith("first try failed: girls-room: boom"))
        self.assertTrue(self.alerts()[1]["error"].startswith("gave up after 4 tries"))
        self.assertEqual(set(self.alerts()[0]), {"date", "tv", "step", "error", "at"})

    def test_a_cast_that_works_on_the_second_try_alerts_only_the_first_failure(self):
        rec = Recorder(fail={("cast", "boys-room")})
        kt.tick(SCHEDULE, at(THU, 6, 0), self.state, rec.actions(), self.logs.append, alert_path=self.alert)
        rec.fail.clear()
        kt.tick(SCHEDULE, at(THU, 6, 1), self.state, rec.actions(), self.logs.append, alert_path=self.alert)
        self.assertEqual([(a["tv"], a["step"]) for a in self.alerts()], [("boys-room", "cast")])


class NetcheckTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.alert = Path(self.tmp.name, "kids-tv-alert.json")
        self.logs = []
        self.targets = [("boys-room", "cast", "h1", 8009), ("boys-room", "smartcast", "h1", 7345),
                        ("girls-room", "cast", "h2", 8009), ("girls-room", "sonos", "h3", 1400)]

    def alerts(self):
        return json.loads(self.alert.read_text())["alerts"] if self.alert.exists() else []

    def run_check(self, results, **kw):
        return kt.netcheck(self.targets, self.alert, self.logs.append, at(THU, 6, 0),
                           check=lambda host, port: results(host, port), **kw)

    def test_all_reachable_writes_no_alert(self):
        self.assertEqual(self.run_check(lambda h, p: "ok"), 0)
        self.assertEqual(self.alerts(), [])
        self.assertTrue(self.logs[0].startswith("netcheck: boys-room cast:8009 ok"))
        self.assertEqual(self.logs[-1], "4 targets ok")

    def test_eight_ok_targets_log_eight_targets_ok(self):
        self.targets = [("boys-room", "cast", "h", 8009), ("boys-room", "cast-info", "h", 8008),
                        ("boys-room", "smartcast", "h", 7345), ("girls-room", "cast", "h", 8009),
                        ("girls-room", "cast-info", "h", 8008), ("girls-room", "smartcast", "h", 7345),
                        ("boys-room", "sonos", "h2", 1400), ("girls-room", "sonos", "h3", 1400)]
        self.assertEqual(self.run_check(lambda h, p: "ok"), 0)
        self.assertEqual(self.logs[-1], "8 targets ok")

    def test_every_connection_no_route_is_the_local_network_permission(self):
        self.assertEqual(self.run_check(lambda h, p: "no route"), 4)
        alerts = self.alerts()
        self.assertEqual([(a["tv"], a["step"]) for a in alerts], [("all", "netcheck")])
        self.assertTrue(alerts[0]["error"].startswith("Local Network permission blocked"))

    def test_some_devices_down_names_each_and_is_not_the_permission(self):
        self.assertEqual(self.run_check(lambda h, p: "ok" if h == "h1" else ("no route" if h == "h2" else "refused")), 2)
        alerts = self.alerts()
        self.assertEqual([(a["tv"], a["step"]) for a in alerts], [("girls-room", "netcheck")])
        self.assertEqual(alerts[0]["error"], "unreachable: cast:8009 no route, sonos:1400 refused")

    def test_settle_retries_until_the_network_is_up(self):
        clock = {"t": 0.0}
        tries = []

        def check(host, port):
            tries.append(clock["t"])
            return "ok" if clock["t"] >= 20 else "no route"

        with mock.patch.object(kt.time, "monotonic", lambda: clock["t"]), \
                mock.patch.object(kt.time, "sleep", lambda s: clock.__setitem__("t", clock["t"] + s)):
            failing = self.run_check(check, settle=60)
        self.assertEqual(failing, 0)
        self.assertEqual(self.alerts(), [])
        self.assertEqual(max(tries), 20)

    def test_probe_classifies_real_and_refused_sockets_and_no_route(self):
        server = socket.socket()
        server.bind(("127.0.0.1", 0))
        server.listen(1)
        self.addCleanup(server.close)
        self.assertEqual(kt.probe("127.0.0.1", server.getsockname()[1]), "ok")
        closed = socket.socket()
        closed.bind(("127.0.0.1", 0))
        port = closed.getsockname()[1]
        closed.close()
        self.assertEqual(kt.probe("127.0.0.1", port), "refused")
        import errno
        for code, want in ((errno.EHOSTUNREACH, "no route"), (errno.EHOSTDOWN, "host down"),
                           (errno.ENETUNREACH, "network unreachable")):
            with mock.patch.object(kt.socket, "create_connection", side_effect=OSError(code, os.strerror(code))):
                self.assertEqual(kt.probe("10.1.2.3", 8009), want)
        with mock.patch.object(kt.socket, "create_connection", side_effect=socket.timeout("timed out")):
            self.assertEqual(kt.probe("10.1.2.3", 8009), "timed out")

    def test_cli_netcheck_alerts_and_exits_1_without_printing_addresses(self):
        tv_dir(self.tmp.name)
        out = io.StringIO()
        with mock.patch.object(kt, "probe", lambda host, port: "no route"), mock.patch("sys.stdout", out):
            rc = kt.main(["--config-dir", self.tmp.name, "--log", self.tmp.name + "/l.log",
                          "--alert", str(self.alert), "netcheck"])
        self.assertEqual(rc, 1)
        self.assertEqual([(a["tv"], a["step"]) for a in self.alerts()], [("all", "netcheck")])
        text = Path(self.tmp.name, "l.log").read_text() + out.getvalue() + self.alert.read_text()
        self.assertNotIn(IP, text)
        self.assertIn("cast-info:8008", text)


class AlertsCommandTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.alert = Path(self.tmp.name, "kids-tv-alert.json")
        old = {"alerts": [{"date": "2026-10-29", "tv": "girls-room", "step": "on", "error": "boom",
                           "at": "2026-10-29T06:00:00-07:00"}]}
        self.alert.write_text(json.dumps(old, indent=1))
        kt.write_alert(self.alert, THU, "boys-room", "cast", "first try failed", at(THU, 6, 1), lambda m: None)

    def run_alerts(self, *extra):
        out = io.StringIO()
        with mock.patch("sys.stdout", out):
            rc = kt.main(["--log", self.tmp.name + "/l.log", "--alert", str(self.alert), "alerts"] + list(extra))
        return rc, out.getvalue()

    def test_lists_unacknowledged_with_ids_and_ack_never_rewrites_the_alert_file(self):
        rc, out = self.run_alerts("--json")
        self.assertEqual(rc, 0)
        shown = json.loads(out)["alerts"]
        self.assertEqual([a["id"] for a in shown], ["2026-10-29/girls-room/on", "2026-10-29/boys-room/cast"])
        before = self.alert.read_bytes()
        self.assertEqual(self.run_alerts("--ack", "2026-10-29/girls-room/on")[0], 0)
        self.assertEqual(self.alert.read_bytes(), before)
        self.assertTrue(Path(self.tmp.name, "kids-tv-alert-ack.json").exists())
        shown = json.loads(self.run_alerts("--json")[1])["alerts"]
        self.assertEqual([a["id"] for a in shown], ["2026-10-29/boys-room/cast"])
        everything = json.loads(self.run_alerts("--json", "--all")[1])["alerts"]
        self.assertEqual([bool(a["acked"]) for a in everything], [True, False])
        self.run_alerts("--ack-all")
        self.assertIn("no unacknowledged alerts", self.run_alerts()[1])

    def test_unknown_id_is_refused(self):
        with mock.patch("sys.stderr"):
            rc, _ = self.run_alerts("--ack", "2026-01-01/x/y")
        self.assertEqual(rc, 1)
        self.assertFalse(Path(self.tmp.name, "kids-tv-alert-ack.json").exists())

    def test_missing_alert_file_is_no_alerts(self):
        self.alert.unlink()
        self.assertEqual(self.run_alerts(), (0, "no unacknowledged alerts\n"))


class NetcheckPlistTests(unittest.TestCase):
    def test_netcheck_plist_runs_netcheck_once_at_load_with_apples_python(self):
        data = plistlib.loads((ROOT / "launchd" / "com.davidcasas.morningboard.kids-tv-netcheck.plist").read_bytes())
        self.assertEqual(data["ProgramArguments"][0], "/usr/bin/python3")
        self.assertEqual(data["ProgramArguments"][2:4], ["netcheck", "--settle"])
        self.assertTrue(data["RunAtLoad"])
        self.assertNotIn("StartInterval", data)
        self.assertNotIn("KeepAlive", data)

    def test_parser_default_is_no_catt(self):
        with mock.patch.dict(os.environ):
            os.environ.pop("KIDS_TV_CATT", None)
            self.assertIsNone(kt.build_parser().parse_args(["status"]).catt)


class RawReceiver:
    """A TLS server on 127.0.0.1 that sends fixed bytes after the handshake, then closes or goes quiet.
    With tls=False it accepts and never speaks, so the client's TLS handshake waits.

    It first reads the client's first `frames` messages: the CONNECT that
    CastChannel sends on opening, plus any request sent before the client
    reads (cast_info sends GET_STATUS, so 2). A socket closed with bytes still
    unread sends a TCP reset, not a FIN, and a reset makes the client's recv
    fail with ECONNRESET even when the bytes sent before it are already
    waiting; and a reset that lands while the client is still sending fails
    the send with EPIPE instead. Either way the error would depend on timing.
    With reset=True it closes with SO_LINGER 0, which always sends a reset, as
    a receiver dropping the connection does."""

    def __init__(self, certfile, keyfile, data=b"", close=True, tls=True, reset=False, frames=1):
        self.ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        self.ctx.load_cert_chain(certfile, keyfile)
        self.data, self.close_after, self.tls, self.reset, self.frames = data, close, tls, reset, frames
        self.done = threading.Event()
        self.sock = socket.socket()
        self.sock.bind(("127.0.0.1", 0))
        self.sock.listen(4)
        self.port = self.sock.getsockname()[1]
        threading.Thread(target=self.serve, daemon=True).start()

    def close(self):
        self.done.set()
        self.sock.close()

    def serve(self):
        try:
            raw, _ = self.sock.accept()
        except OSError:
            return
        try:
            conn = self.ctx.wrap_socket(raw, server_side=True) if self.tls else raw
            for _ in range(self.frames if self.tls else 0):
                self.read_exactly(conn, struct.unpack(">I", self.read_exactly(conn, 4))[0])
            conn.sendall(self.data)
            if not self.close_after:
                self.done.wait(10)
            if self.reset:
                conn.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, struct.pack("ii", 1, 0))
            conn.close()
        except OSError:
            raw.close()

    @staticmethod
    def read_exactly(conn, size):
        data = b""
        while len(data) < size:
            chunk = conn.recv(size - len(data))
            if not chunk:
                raise ConnectionError("client closed")
            data += chunk
        return data


@unittest.skipUnless(OPENSSL, "openssl makes the fake receiver's certificate")
class CastFrameAndDeadlineTests(unittest.TestCase):
    """Damaged frames are clean errors, and one deadline covers connect, handshake and reads."""

    setUpClass = classmethod(CastProtocolTests.setUpClass.__func__)
    tearDownClass = classmethod(CastProtocolTests.tearDownClass.__func__)

    def receiver(self, data=b"", close=True, tls=True, reset=False, frames=1):
        rx = RawReceiver(self.cert, self.key, data, close, tls, reset, frames)
        self.addCleanup(rx.close)
        return rx

    def recv_error(self, rx, timeout=2.0):
        start = time.monotonic()
        with self.assertRaises((kt.CastError, OSError)) as ctx:
            with kt.CastChannel("127.0.0.1", rx.port, timeout=timeout) as ch:
                ch.recv()
        return ctx.exception, time.monotonic() - start

    def test_partial_frame_then_close_is_a_connection_error(self):
        exc, _ = self.recv_error(self.receiver(struct.pack(">I", 100) + b"x" * 10))
        self.assertIsInstance(exc, ConnectionError)

    def test_partial_frame_then_reset_is_a_connection_reset(self):
        exc, _ = self.recv_error(self.receiver(struct.pack(">I", 100) + b"x" * 10, reset=True))
        self.assertIsInstance(exc, ConnectionResetError)

    def test_a_reset_mid_frame_fails_the_cast_read_like_a_bad_answer(self):
        """The channel raises the reset as it is (OSError); the Tv methods the tick and the
        manual commands call turn it into TvError, the same as a CastError, so it is logged,
        retried and alerted like any failed cast."""
        partial = struct.pack(">I", 100) + b"x" * 10
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        Path(tmp.name, "boys-room.env").write_text("VIZIO_BOYS_ROOM_IP=127.0.0.1\nVIZIO_BOYS_ROOM_TOKEN=fake-token-value\n")
        tv = kt.Tv("boys-room", tmp.name)
        with mock.patch.object(kt, "CAST_PORT", self.receiver(partial, reset=True, frames=2).port):
            with self.assertRaises(kt.TvError) as ctx:
                tv.cast_app()
        self.assertIn("cast status failed: ConnectionResetError", str(ctx.exception))
        with mock.patch.object(kt, "CAST_PORT", self.receiver(partial, reset=True, frames=2).port):
            self.assertIn("ConnectionResetError", tv._cast_once(None))

    def test_partial_frame_then_silence_times_out_at_the_deadline(self):
        exc, took = self.recv_error(self.receiver(struct.pack(">I", 100) + b"x" * 10, close=False), timeout=1.0)
        self.assertIsInstance(exc, socket.timeout)
        self.assertLess(took, 1.5)

    def test_oversized_frame_is_refused_before_reading_it(self):
        exc, _ = self.recv_error(self.receiver(struct.pack(">I", kt.CAST_MAX_MESSAGE + 1), close=False))
        self.assertIsInstance(exc, kt.CastError)
        self.assertIn("too large", str(exc))

    def test_garbage_frame_is_a_cast_error(self):
        exc, _ = self.recv_error(self.receiver(struct.pack(">I", 5) + b"\xff" * 5))
        self.assertIsInstance(exc, kt.CastError)

    def test_slow_connect_and_a_silent_handshake_share_one_deadline(self):
        rx = self.receiver(close=False, tls=False)
        real = socket.create_connection

        def slow_connect(*args, **kw):
            time.sleep(0.6)
            return real(*args, **kw)

        start = time.monotonic()
        with mock.patch.object(kt.socket, "create_connection", slow_connect):
            with self.assertRaises(socket.timeout):
                kt.CastChannel("127.0.0.1", rx.port, timeout=1.0)
        self.assertLess(time.monotonic() - start, 1.4)


class ManualStopTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        tv_dir(self.tmp.name)

    def run_stop(self, idle):
        out, err = io.StringIO(), io.StringIO()
        with mock.patch.object(kt.Tv, "stop_cast", lambda tv, catt, log: idle), \
                mock.patch("sys.stdout", out), mock.patch("sys.stderr", err):
            rc = kt.main(["--config-dir", self.tmp.name, "--log", self.tmp.name + "/l.log",
                          "--state", self.tmp.name + "/s.json", "stop", "--tv", "boys-room"])
        return rc, out.getvalue(), err.getvalue()

    def test_a_stop_that_never_reads_idle_fails_and_exits_1(self):
        rc, out, err = self.run_stop(False)
        self.assertEqual(rc, 1)
        self.assertNotIn("stop sent", out)
        self.assertIn("boys-room: stop failed", err)

    def test_a_stop_that_reads_idle_prints_stop_sent(self):
        rc, out, _ = self.run_stop(True)
        self.assertEqual(rc, 0)
        self.assertIn("boys-room: stop sent", out)


class CastcheckPlistTests(unittest.TestCase):
    def test_castcheck_plist_runs_castcheck_on_demand_with_apples_python(self):
        path = ROOT / "launchd" / "com.davidcasas.morningboard.kids-tv-castcheck.plist"
        data = plistlib.loads(path.read_bytes())
        self.assertEqual(data["Label"], "com.davidcasas.morningboard.kids-tv-castcheck")
        self.assertEqual(data["ProgramArguments"], ["/usr/bin/python3", "__REPO__/scripts/kids-tv.py",
                                                    "castcheck", "--tv", "all"])
        self.assertTrue(data["StandardOutPath"].startswith("__HOME__/"))
        self.assertTrue(data["StandardErrorPath"].startswith("__HOME__/"))
        for key in ("RunAtLoad", "StartInterval", "KeepAlive", "StartCalendarInterval"):
            self.assertNotIn(key, data)


class NetcheckTargetsTests(unittest.TestCase):
    def test_a_tv_with_a_bad_config_is_reported_not_probed(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        tv_dir(tmp.name, keys=("boys-room",))
        with mock.patch.object(kt, "sonos_config", None):
            targets = kt.netcheck_targets(tmp.name)
        self.assertEqual([t[:2] for t in targets], [("boys-room", "cast"), ("boys-room", "cast-info"),
                                                    ("boys-room", "smartcast"), ("girls-room", "config")])
        self.assertIsNone(targets[-1][2])
        probed, logs = [], []
        alert = Path(tmp.name, "alert.json")
        failing = kt.netcheck(targets, alert, logs.append, at(THU, 6, 0),
                              check=lambda host, port: probed.append(host) or "ok")
        self.assertEqual(failing, 1)
        self.assertEqual(probed, [IP] * 3)
        alerts = json.loads(alert.read_text())["alerts"]
        self.assertEqual([(a["tv"], a["step"]) for a in alerts], [("girls-room", "netcheck")])
        self.assertIn("config not checked", alerts[0]["error"])
        self.assertNotIn("t0ken", alert.read_text() + "".join(logs))


class _BoardResponse:
    """Local stand-in for a board HTTP response. No socket."""

    def __init__(self, status, body):
        self.status = status
        self.code = status
        self._body = body

    def read(self, n=-1):
        if n is None or n < 0:
            return self._body
        return self._body[:n]

    def close(self):
        return None


class HealthcheckTests(unittest.TestCase):
    """Fixture logs and state only. Nothing under the real home, and no network."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.dir = Path(self.tmp.name)
        self._env = {key: os.environ.get(key) for key in (
            "KIDS_TV_SKIP", "KIDS_TV_CONFIG", "KIDS_TV_RUN_DAYS", "KIDS_TV_ALERT",
            "KIDS_TV_TIMES", "KIDS_TV_SCHEDULE")}
        self.log = self.dir / "kids-tv-morning-board.log"
        self.net = self.dir / "kids-tv-helper-netcheck.log"
        self.state = self.dir / "kids-tv-state.json"
        self.alert = self.dir / "kids-tv-alert.json"
        self.status = self.dir / "status.json"
        self.ran = self.dir / "ran.json"
        self.config = self.dir / "config.json"
        self.config.write_text("{}\n")
        self.plist = self.dir / "job.plist"
        self.webhook = self.dir / "alert-webhook.env"
        self.vizio = self.dir / "vizio"
        self.vizio.mkdir()
        (self.vizio / "boys-room.env").write_text(
            "VIZIO_BOYS_ROOM_TOKEN=SECRETTOKEN\nVIZIO_BOYS_ROOM_IP=10.1.2.3\n")
        self.boot = "2026-10-01T00:00:00"
        self.write_plist(str(kt.HOME / "Applications/MorningBoardTVHelper.app/Contents/MacOS/kids-tv-helper"))
        self.addCleanup(lambda: kt.apply_sonos_config(None))

    def tearDown(self):
        for key, value in self._env.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value

    def write_plist(self, program):
        self.plist.write_bytes(plistlib.dumps({
            "Label": "com.davidcasas.morningboard.kids-tv",
            "ProgramArguments": [program, "scripts/kids-tv.py", "tick"],
        }))

    def write_run_days(self, now, run=True):
        path = self.dir / "run-days.json"
        days = every_day_runs(now.date() - dt.timedelta(days=1), 6)
        if not run:
            days[now.date().isoformat()] = False
        path.write_text(json.dumps(run_days_doc((now - dt.timedelta(hours=1)).isoformat(), days)))
        return path

    def write_log(self, *rows):
        self.log.write_text("".join(row if row.endswith("\n") else row + "\n" for row in rows), encoding="utf-8")

    def write_net(self, line):
        self.net.write_text(line if line.endswith("\n") else line + "\n", encoding="utf-8")

    def sonos(self):
        self.config.write_text(json.dumps({"sonos": {
            "backup": str(self.dir / "backup.json"),
            "rooms": {
                "boys-room": {"room": "Not A Real Room", "ip": "10.9.8.7", "alarm_id": "11"},
                "girls-room": {"room": "Not A Real Room Two", "ip": "10.9.8.8", "alarm_id": "12"},
            }}}))

    def write_webhook(self, key="fixture-webhook-key"):
        self.webhook.write_text("WEBHOOK_URL=https://alerts.example.test/hook\nWEBHOOK_KEY=%s\n" % key)
        os.chmod(self.webhook, 0o600)

    def _webhook_key(self):
        if not self.webhook.is_file():
            return ""
        for raw in self.webhook.read_text(encoding="utf-8").splitlines():
            line = raw.strip()
            if line.startswith("WEBHOOK_KEY="):
                return line.split("=", 1)[1].strip().strip("\"'")
        return ""

    def write_blip_alerts(self):
        self.alert.write_text(json.dumps({"alerts": [
            {"date": "2026-11-14", "tv": "all", "step": "netcheck",
             "error": "no route", "at": "2026-11-14T11:20:00-08:00"},
            {"date": "2026-11-14", "tv": "boys-room", "step": "sonos-sync",
             "error": "no route", "at": "2026-11-14T11:21:00-08:00"},
            {"date": "2026-11-14", "tv": "girls-room", "step": "sonos-sync",
             "error": "no route", "at": "2026-11-14T11:22:00-08:00"},
        ]}))

    def invoke(self, slot, now, urlopen=None, extra=(), board=None):
        args = ["--config", str(self.config), "--config-dir", str(self.vizio),
                "--log", str(self.log), "--state", str(self.state), "--alert", str(self.alert),
                "--run-days", str(self.dir / "run-days.json"),
                "healthcheck", "--now", now, "--status", str(self.status), "--ran", str(self.ran),
                "--webhook", str(self.webhook), "--netcheck-log", str(self.net),
                "--job-plist", str(self.plist), "--boot", self.boot]
        if slot:
            args.extend(["--slot", slot])
        args[:0] = list(extra)
        out, err = io.StringIO(), io.StringIO()

        def refuse(*_a, **_k):
            raise AssertionError("network")

        downstream = urlopen or refuse

        def opener(request, data=None, timeout=None):
            # A healthy board by default, so the other checks are not failed by a live port.
            if getattr(request, "full_url", "") == kt.BOARD_SCHEDULE_URL:
                if board is not None:
                    if timeout is None:
                        return board(request)
                    return board(request, timeout)
                return _BoardResponse(200, b'{"days":{"monday":{"enabled":true}}}')
            if timeout is None:
                return downstream(request)
            return downstream(request, timeout=timeout)

        with mock.patch("sys.stdout", out), mock.patch("sys.stderr", err), \
                mock.patch("urllib.request.urlopen", opener), \
                mock.patch.object(kt.socket, "create_connection", side_effect=AssertionError("tv")):
            rc = kt.main(args)
        blob = out.getvalue() + err.getvalue() + (self.status.read_text(encoding="utf-8") if self.status.exists() else "")
        logged = self.log.read_text(encoding="utf-8") if self.log.exists() else ""
        self.assertNotIn("SECRETTOKEN", blob)
        self.assertNotIn("10.9.8.7", blob)
        self.assertNotIn("10.1.2.3", blob)
        self.assertNotIn("Not A Real Room", blob)
        webhook_key = self._webhook_key()
        if webhook_key:
            self.assertNotIn(webhook_key, blob)
            self.assertNotIn(webhook_key, logged)
        status = json.loads(self.status.read_text(encoding="utf-8")) if self.status.exists() else None
        return rc, out.getvalue(), status

    def test_webhook_help_names_the_key(self):
        buf = io.StringIO()
        with self.assertRaises(SystemExit) as raised:
            with mock.patch("sys.stdout", buf):
                kt.build_parser().parse_args(["healthcheck", "--help"])
        self.assertEqual(raised.exception.code, 0)
        text = buf.getvalue()
        self.assertIn("--webhook", text)
        self.assertIn("WEBHOOK_KEY", text)
        self.assertIn("WEBHOOK_URL", text)
        self.assertNotIn("fixture-webhook-key", text)

    def test_defaults_stay_under_the_patched_home(self):
        args = kt.build_parser().parse_args(["healthcheck"])
        for path in (args.status, args.ran, args.webhook, args.netcheck_log, args.job_plist, args.log):
            self.assertTrue(str(path).startswith(str(kt.HOME)), path)

    def test_due_slots_follow_schedule_json_not_a_fixed_clock(self):
        sched = kt.load_schedule(ROOT / "schedule.json")
        os.environ["KIDS_TV_TIMES"] = str(self.dir / "no-times.json")
        os.environ["KIDS_TV_RUN_DAYS"] = str(self.dir / "run-days.json")
        friday_730 = dt.datetime(2026, 10, 30, 7, 30, tzinfo=LA)
        monday_730 = dt.datetime(2026, 10, 26, 7, 30, tzinfo=LA)
        self.write_run_days(friday_730)
        self.assertNotIn("morning-off", kt.morning_slots_due(friday_730, sched, []))
        self.assertIn("morning-on", kt.morning_slots_due(friday_730, sched, []))
        self.write_run_days(monday_730)
        self.assertEqual(kt.morning_slots_due(monday_730, sched, ["morning-on"]), ["morning-off"])
        self.assertNotIn("morning-off", kt.morning_slots_due(
            dt.datetime(2026, 10, 26, 7, 29, tzinfo=LA), sched, []))
        self.assertEqual(kt.morning_slots_due(dt.datetime(2026, 10, 26, 6, 9, tzinfo=LA), sched, []), [])
        self.assertEqual(kt.morning_slots_due(dt.datetime(2026, 10, 26, 6, 10, tzinfo=LA), sched, []), ["morning-on"])
        self.write_run_days(monday_730, run=False)
        self.assertEqual(kt.morning_slots_due(monday_730, sched, []), [])

    def test_friday_0730_does_not_run_the_off_check(self):
        self.write_run_days(dt.datetime(2026, 10, 30, 7, 30, tzinfo=LA))
        self.ran.write_text(json.dumps({"date": "2026-10-30", "slots": ["morning-on"]}))
        rc, out, status = self.invoke(None, "2026-10-30T07:30:00")
        self.assertEqual(rc, 0)
        self.assertIn("nothing due", out)
        self.assertIsNone(status)
        self.assertEqual(json.loads(self.ran.read_text(encoding="utf-8"))["slots"], ["morning-on"])

    def test_monday_0730_off_check_fails_when_the_tvs_are_still_on(self):
        self.write_run_days(dt.datetime(2026, 10, 26, 7, 30, tzinfo=LA))
        self.ran.write_text(json.dumps({"date": "2026-10-26", "slots": ["morning-on"]}))
        self.write_log("2026-10-26 07:29:00 boys-room: cast sent")
        self.write_net("2026-10-26 07:00:00 8 targets ok")
        rc, _out, status = self.invoke(None, "2026-10-26T07:30:00")
        self.assertEqual(rc, 1)
        self.assertEqual(status["result"], "fail")
        self.assertEqual(status["slot"], "morning-off")
        self.assertIn("did not go off", status["reason"])
        self.assertEqual(json.loads(self.ran.read_text(encoding="utf-8"))["slots"],
                         ["morning-on", "morning-off"])

    def test_monday_off_check_passes_and_runs_once(self):
        self.write_run_days(dt.datetime(2026, 10, 26, 7, 30, tzinfo=LA))
        self.ran.write_text(json.dumps({"date": "2026-10-26", "slots": ["morning-on"]}))
        self.write_log("2026-10-26 07:25:00 boys-room: power off sent",
                       "2026-10-26 07:25:01 girls-room: power off sent")
        self.write_net("2026-10-26 07:00:00 8 targets ok")
        rc, _out, status = self.invoke(None, "2026-10-26T07:30:00")
        self.assertEqual(rc, 0)
        self.assertEqual(status["result"], "pass")
        self.assertIn("Both TVs went off", status["reason"])
        self.write_log("2026-10-26 07:29:00 boys-room: cast sent")
        rc, out, status = self.invoke(None, "2026-10-26T07:35:00")
        self.assertEqual(rc, 0)
        self.assertIn("nothing due", out)
        self.assertEqual(status["result"], "pass")

    def test_times_override_moves_the_off_check_and_a_broken_file_is_not_a_failure(self):
        when = dt.datetime(2026, 10, 30, 7, 30, tzinfo=LA)
        self.write_run_days(when)
        self.ran.write_text(json.dumps({"date": "2026-10-30", "slots": ["morning-on"]}))
        times = self.dir / "times.json"
        times.write_text(json.dumps({"weekdays": {"friday": {"alarm": "06:30", "leaveBy": "07:00"}}}))
        self.write_log("2026-10-30 07:29:00 boys-room: cast sent")
        self.write_net("2026-10-30 07:00:00 8 targets ok")
        rc, _out, status = self.invoke(None, "2026-10-30T07:30:00", extra=("--times", str(times)))
        self.assertEqual(rc, 1)
        self.assertEqual(status["slot"], "morning-off")
        self.assertIn("did not go off", status["reason"])
        times.write_text("{")
        self.webhook.write_text("WEBHOOK_URL=https://alerts.example.test/hook\n")
        os.chmod(self.webhook, 0o600)
        posted = []

        class Resp:
            def read(self):
                return b""

            def __enter__(self):
                return self

            def __exit__(self, *_a):
                return False

        def urlopen(request, timeout=10):
            posted.append(request.full_url)
            return Resp()

        self.write_log("2026-10-30 07:55:00 ALERT: schedule: times override file is not valid JSON, so nothing runs")
        rc, out, status = self.invoke(None, "2026-10-30T08:00:00", urlopen=urlopen, extra=("--times", str(times)))
        self.assertEqual(rc, 0)
        self.assertEqual(status["result"], "pass")
        self.assertEqual(status["reason"], "not a run day, alert already sent")
        self.assertIn("not a run day, alert already sent", out)
        rc, out, status = self.invoke(None, "2026-10-30T08:05:00", urlopen=urlopen, extra=("--times", str(times)))
        self.assertEqual(rc, 0)
        self.assertEqual(status["reason"], "not a run day, alert already sent")
        self.assertEqual(posted, [])
        alerts = json.loads(self.alert.read_text(encoding="utf-8"))["alerts"]
        self.assertEqual([(a["date"], a["tv"], a["step"]) for a in alerts], [("2026-10-30", "schedule", "times")])
        self.write_run_days(dt.datetime(2026, 10, 29, 20, 45, tzinfo=LA))
        self.write_log("2026-10-29 20:44:00 ALERT: schedule: times override file is not valid JSON, so nothing runs")
        self.write_net("2026-10-29 20:00:00 8 targets ok")
        rc, _out, status = self.invoke("evening", "2026-10-29T20:45:00", urlopen=urlopen, extra=("--times", str(times)))
        self.assertEqual(rc, 0)
        self.assertEqual(status["result"], "pass")
        self.assertEqual(status["reason"], "not a run day, alert already sent")
        self.assertEqual(posted, [])
        alerts = json.loads(self.alert.read_text(encoding="utf-8"))["alerts"]
        self.assertEqual([(a["date"], a["tv"], a["step"]) for a in alerts],
                         [("2026-10-30", "schedule", "times")])

    def test_morning_on_pass_fail_not_a_run_day_and_sonos(self):
        self.write_run_days(dt.datetime(2026, 10, 29, 6, 20, tzinfo=LA))
        self.write_net("2026-10-29 06:00:00 8 targets ok")
        self.write_log("2026-10-29 06:18:00 boys-room: power on sent",
                       "2026-10-29 06:18:01 girls-room: power on sent",
                       "2026-10-29 06:19:00 boys-room: cast sent",
                       "2026-10-29 06:19:01 girls-room: cast sent")
        rc, _out, status = self.invoke("morning-on", "2026-10-29T06:20:00")
        self.assertEqual((rc, status["result"]), (0, "pass"))
        self.assertIn("Sonos is off", " ".join(status["evidence"]))
        self.sonos()
        self.write_log("2026-10-29 06:18:00 boys-room: power on sent",
                       "2026-10-29 06:18:01 girls-room: power on sent",
                       "2026-10-29 06:18:30 boys-room: sonos playing after alarm",
                       "2026-10-29 06:18:31 girls-room: sonos playing after alarm",
                       "2026-10-29 06:19:00 boys-room: cast sent",
                       "2026-10-29 06:19:01 girls-room: cast sent")
        rc, _out, status = self.invoke("morning-on", "2026-10-29T06:20:00")
        self.assertEqual(status["result"], "pass")
        self.assertIn("boys-room", status["reason"])
        self.assertIn("girls-room", status["reason"])
        self.write_log("2026-10-29 06:18:00 boys-room: power on sent",
                       "2026-10-29 06:19:00 boys-room: cast sent",
                       "2026-10-29 06:19:01 girls-room: cast sent")
        rc, _out, status = self.invoke("morning-on", "2026-10-29T06:20:00")
        self.assertEqual(rc, 1)
        self.assertIn("girls-room did not turn on", status["reason"])
        self.write_run_days(dt.datetime(2026, 10, 29, 6, 20, tzinfo=LA), run=False)
        self.config.write_text("{}\n")
        self.write_log("2026-10-29 06:19:30 fixture line")
        rc, _out, status = self.invoke("morning-on", "2026-10-29T06:20:00")
        self.assertEqual((rc, status["result"]), (0, "pass"))
        self.assertIn("not a run day", status["reason"])

    def test_morning_off_can_pass_from_the_state_file(self):
        self.write_run_days(dt.datetime(2026, 10, 29, 7, 30, tzinfo=LA))
        self.write_net("2026-10-29 07:00:00 8 targets ok")
        self.state.write_text(json.dumps({
            "date": "2026-10-29",
            "tvs": {"boys-room": {"off_done": "2026-10-29T07:20:00-07:00"},
                    "girls-room": {"off_done": "2026-10-29T07:21:00-07:00"}}}))
        self.write_log("2026-10-29 07:29:00 boys-room: cast uptime at off: 5 s")
        rc, _out, status = self.invoke("morning-off", "2026-10-29T07:30:00")
        self.assertEqual((rc, status["result"]), (0, "pass"))
        self.assertIn("state: boys-room off_done", " ".join(status["evidence"]))

    def test_stale_log_bad_netcheck_and_wrong_program_arguments(self):
        self.write_run_days(dt.datetime(2026, 10, 29, 6, 20, tzinfo=LA))
        self.write_net("2026-10-29 06:00:00 8 targets ok")
        self.write_log("2026-10-29 06:19:00 boys-room: power on sent",
                       "2026-10-29 06:19:01 girls-room: power on sent",
                       "2026-10-29 06:19:02 boys-room: cast sent",
                       "2026-10-29 06:19:03 girls-room: cast sent",
                       "2026-10-29 06:19:04 ERROR: No route to host")
        rc, _out, status = self.invoke("morning-on", "2026-10-29T06:20:00")
        self.assertIn("No route to host", status["reason"])
        self.write_log("2026-10-29 06:19:00 boys-room: power on sent",
                       "2026-10-29 06:19:01 girls-room: power on sent",
                       "2026-10-29 06:19:02 boys-room: cast sent",
                       "2026-10-29 06:19:03 girls-room: cast sent")
        self.write_net("2026-10-29 01:00:00 8 targets ok\n"
                       "2026-10-29 06:00:00 netcheck: boys-room cast:8009 no route\n")
        self.boot = "2026-10-29T05:00:00"
        rc, _out, status = self.invoke("morning-on", "2026-10-29T06:20:00")
        self.assertIn("does not say every target is ok", status["reason"])
        self.assertEqual(rc, 1)
        self.write_net("2026-10-29 01:00:00 1 targets ok\n2026-10-29 06:00:00 8 targets ok\n")
        self.write_plist("/usr/bin/python3")
        rc, _out, status = self.invoke("morning-on", "2026-10-29T06:20:00")
        self.assertIn("/usr/bin/python3", status["reason"])
        self.assertIn("kids-tv-helper", status["reason"])

    def test_evening_sonos_sync_pass_and_fail_and_sonos_off(self):
        self.sonos()
        self.write_run_days(dt.datetime(2026, 10, 29, 20, 45, tzinfo=LA))
        self.write_net("2026-10-29 20:00:00 8 targets ok")
        self.write_log(
            "2026-10-29 20:40:00 boys-room: sonos alarm for 2026-10-30: already on 06:30 ON_5",
            "2026-10-29 20:40:01 girls-room: sonos alarm for 2026-10-30: updated (ID 2), re-read: on 06:30 ON_5",
            "2026-10-29 20:44:00 boys-room: cast sent")
        rc, _out, status = self.invoke("evening", "2026-10-29T20:45:00")
        self.assertEqual((rc, status["result"]), (0, "pass"))
        self.assertIn("boys-room", status["reason"])
        self.assertIn("girls-room", status["reason"])
        self.write_log(
            "2026-10-29 20:40:00 boys-room: sonos alarm for 2026-10-30: already on 06:00 ON_5",
            "2026-10-29 20:40:01 girls-room: sonos alarm for 2026-10-30: already off",
            "2026-10-29 20:44:00 boys-room: cast sent")
        rc, _out, status = self.invoke("evening", "2026-10-29T20:45:00")
        self.assertEqual(rc, 1)
        self.assertIn("wanted on 06:30 ON_5", status["reason"])
        self.config.write_text("{}\n")
        rc, _out, status = self.invoke("evening", "2026-10-29T20:45:00")
        self.assertEqual(rc, 1)
        self.assertIn("not automated", status["reason"])
        self.write_run_days(dt.datetime(2026, 10, 31, 20, 45, tzinfo=LA))
        self.write_log("2026-10-31 20:44:00 boys-room: cast sent")
        self.write_net("2026-10-31 20:00:00 8 targets ok")
        rc, _out, status = self.invoke("evening", "2026-10-31T20:45:00")
        self.assertEqual((rc, status["result"]), (0, "pass"))
        self.assertIn("not a run day", " ".join(status["evidence"]))

    def test_clean_off_and_evening_do_not_need_a_log_from_the_last_10_minutes(self):
        self.write_run_days(dt.datetime(2026, 10, 26, 7, 30, tzinfo=LA))
        self.write_net("2026-10-26 07:00:00 6 targets ok")
        self.write_log("2026-10-26 07:14:00 boys-room: power off sent",
                       "2026-10-26 07:14:01 girls-room: power off sent")
        rc, _out, status = self.invoke("morning-off", "2026-10-26T07:30:00")
        self.assertEqual((rc, status["result"]), (0, "pass"))
        self.assertNotIn("10 minutes", status["reason"])
        self.sonos()
        for day, tomorrow, recurrence in (("2026-11-02", "2026-11-03", "ON_2"),
                                          ("2026-11-03", "2026-11-04", "ON_3")):
            when = dt.datetime.fromisoformat(day + "T20:45:00").replace(tzinfo=LA)
            self.write_run_days(when)
            self.write_net(day + " 20:00:00 6 targets ok")
            self.write_log(
                "%s 20:30:00 boys-room: sonos alarm for %s: already on 06:00 %s" % (day, tomorrow, recurrence),
                "%s 20:30:01 girls-room: sonos alarm for %s: already on 06:00 %s" % (day, tomorrow, recurrence))
            rc, _out, status = self.invoke("evening", day + "T20:45:00")
            self.assertEqual((rc, status["result"]), (0, "pass"), status)
            self.assertNotIn("10 minutes", status["reason"])

    def test_on_check_passes_a_clean_060140_log_at_0614_and_after_waking(self):
        self.sonos()
        self.write_net("2026-11-02 06:00:00 6 targets ok")
        self.write_log(
            "2026-11-02 06:00:20 boys-room: power on sent",
            "2026-11-02 06:00:40 girls-room: power on sent",
            "2026-11-02 06:01:00 boys-room: cast sent",
            "2026-11-02 06:01:10 girls-room: cast sent",
            "2026-11-02 06:01:20 boys-room: sonos playing after alarm",
            "2026-11-02 06:01:40 girls-room: sonos playing after alarm")
        for clock in ("2026-11-02T06:14:00", "2026-11-02T06:45:00"):
            self.write_run_days(dt.datetime.fromisoformat(clock).replace(tzinfo=LA))
            rc, _out, status = self.invoke("morning-on", clock)
            self.assertEqual((rc, status["result"]), (0, "pass"), status)
            self.assertNotIn("last written", status["reason"])

    def test_on_check_fails_when_nothing_was_logged_after_the_alarm(self):
        self.sonos()
        self.write_run_days(dt.datetime(2026, 11, 2, 6, 14, tzinfo=LA))
        self.write_net("2026-11-02 06:00:00 6 targets ok")
        self.write_log(
            "2026-11-01 06:01:40 boys-room: power on sent",
            "2026-11-01 06:01:41 girls-room: power on sent",
            "2026-11-02 05:59:50 boys-room: power on sent",
            "2026-11-02 05:59:51 girls-room: power on sent",
            "2026-11-02 05:59:52 boys-room: cast sent",
            "2026-11-02 05:59:53 girls-room: cast sent",
            "2026-11-02 05:59:54 boys-room: sonos playing after alarm",
            "2026-11-02 05:59:55 girls-room: sonos playing after alarm")
        rc, _out, status = self.invoke("morning-on", "2026-11-02T06:14:00")
        self.assertEqual(rc, 1)
        self.assertIn("did not turn on", status["reason"])
        self.assertNotIn("last written", status["reason"])

    def test_a_retry_that_recovers_passes_the_on_check(self):
        when = dt.datetime(2026, 10, 29, 6, 10, tzinfo=LA)
        self.write_run_days(when)
        self.write_net("2026-10-29 06:00:00 6 targets ok")
        self.write_log(
            "2026-10-29 06:00:30 boys-room: on failed, TV not answering, maybe restarting; "
            "retrying for up to 4 min: URLError(OSError): [Errno 65] No route to host",
            "2026-10-29 06:00:31 girls-room: power on sent",
            "2026-10-29 06:03:39 boys-room: power on sent",
            "2026-10-29 06:04:10 boys-room: cast failed, try 1 of 4: URLError(OSError): timed out",
            "2026-10-29 06:04:11 ALERT: boys-room: cast: first try failed: URLError(OSError): timed out",
            "2026-10-29 06:06:55 boys-room: cast sent",
            "2026-10-29 06:06:56 girls-room: cast sent")
        self.alert.write_text(json.dumps({"alerts": [{
            "date": "2026-10-29", "tv": "boys-room", "step": "cast",
            "error": "first try failed: URLError(OSError): timed out",
            "at": "2026-10-29T06:04:11-07:00"}]}))
        self.assertEqual(kt.morning_slots_due(when, kt.load_schedule(ROOT / "schedule.json"), []), ["morning-on"])
        rc, _out, status = self.invoke("morning-on", "2026-10-29T06:10:00")
        self.assertEqual((rc, status["result"]), (0, "pass"), status)
        self.assertNotIn("URLError", status["reason"])
        self.assertFalse((self.dir / "kids-tv-alert-ack.json").exists())

    def test_configured_room_name_never_appears_in_status_or_payload(self):
        self.sonos()
        self.write_run_days(dt.datetime(2026, 10, 29, 6, 10, tzinfo=LA))
        self.write_net("2026-10-29 06:00:00 6 targets ok")
        self.write_log("2026-10-29 06:08:00 boys-room: power on sent",
                       "2026-10-29 06:08:01 girls-room: power on sent",
                       "2026-10-29 06:08:02 boys-room: sonos playing after alarm",
                       "2026-10-29 06:08:03 girls-room: sonos playing after alarm",
                       "2026-10-29 06:08:04 boys-room: cast sent",
                       "2026-10-29 06:08:05 girls-room: cast sent")
        rc, _out, status = self.invoke("morning-on", "2026-10-29T06:10:00")
        self.assertEqual((rc, status["result"]), (0, "pass"))
        self.assertIn("boys-room and girls-room", status["reason"])
        self.write_webhook()
        posted = []

        class Resp:
            def read(self):
                return b""

            def __enter__(self):
                return self

            def __exit__(self, *_a):
                return False

        def urlopen(request, timeout=10):
            posted.append(json.loads(request.data.decode("utf-8")))
            self.assertEqual(request.get_header("Authorization"), "Bearer fixture-webhook-key")
            return Resp()

        self.write_log("2026-10-29 06:08:00 boys-room: power on sent",
                       "2026-10-29 06:08:01 girls-room: power on sent",
                       "2026-10-29 06:08:04 boys-room: cast sent",
                       "2026-10-29 06:08:05 girls-room: cast sent")
        rc, _out, status = self.invoke("morning-on", "2026-10-29T06:10:00", urlopen=urlopen)
        self.assertEqual(rc, 1)
        self.assertEqual(len(posted), 1)
        body = json.dumps(posted[0]) + json.dumps(status)
        self.assertNotIn("Not A Real Room", body)
        self.assertIn("boys-room", body)
        self.assertFalse((self.dir / "kids-tv-alert-ack.json").exists())

    def test_healthy_netcheck_leaves_sonos_sync_alerts_open(self):
        rooms = (("boys-room", "Room One"), ("girls-room", "Room Two"))
        self.write_run_days(dt.datetime(2026, 10, 29, 6, 20, tzinfo=LA))
        self.alert.write_text(json.dumps({"alerts": [{
            "date": "2026-10-29", "tv": "all", "step": "netcheck",
            "error": "no route", "at": "2026-10-29T05:00:00-07:00"}]}))
        self.write_net("2026-10-29 06:00:00 6 targets ok")
        self.write_log("2026-10-29 06:18:00 boys-room: power on sent",
                       "2026-10-29 06:18:01 girls-room: power on sent",
                       "2026-10-29 06:19:00 boys-room: cast sent",
                       "2026-10-29 06:19:01 girls-room: cast sent")
        rc, _out, status = self.invoke("morning-on", "2026-10-29T06:20:00")
        self.assertEqual((rc, status["result"]), (0, "pass"))
        saved = json.loads(self.alert.read_text(encoding="utf-8"))["alerts"]
        self.assertEqual(saved[0]["resolved"]["reason"], "later netcheck: 6 targets ok")

        self.write_run_days(dt.datetime(2026, 11, 14, 20, 45, tzinfo=LA))
        self.alert.write_text(json.dumps({"alerts": [
            {"date": "2026-11-14", "tv": "all", "step": "netcheck",
             "error": "no route", "at": "2026-11-14T11:20:00-08:00"},
            {"date": "2026-11-14", "tv": "boys-room", "step": "sonos-sync",
             "error": "timed out", "at": "2026-11-14T11:21:00-08:00"},
            {"date": "2026-11-14", "tv": "girls-room", "step": "sonos-sync",
             "error": "timed out", "at": "2026-11-14T11:22:00-08:00"},
        ]}))
        self.write_net("2026-11-14 11:51:00 8 targets ok\n")
        self.write_log(
            "2026-11-14 11:30:00 Room One: sonos alarm for 2026-11-15: already off",
            "2026-11-14 11:30:01 Room Two: sonos alarm for 2026-11-15: already off")
        self.invoke("evening", "2026-11-14T20:45:00")
        saved = json.loads(self.alert.read_text(encoding="utf-8"))["alerts"]
        by_alert = {(item["tv"], item["step"]): item for item in saved}
        self.assertEqual(by_alert[("all", "netcheck")]["resolved"], {
            "at": "2026-11-14T11:51:00-08:00", "reason": "later netcheck: 8 targets ok"})
        for key, name in rooms:
            item = by_alert[(key, "sonos-sync")]
            self.assertEqual(item["tv"], key)
            self.assertNotIn("resolved", item)
            self.assertNotIn(name, json.dumps(item))
        text = json.dumps(saved)
        self.assertNotIn("Room One", text)
        self.assertNotIn("Room Two", text)
        self.assertFalse((self.dir / "kids-tv-alert-ack.json").exists())

    def test_six_target_netcheck_is_healthy_without_sonos(self):
        self.write_run_days(dt.datetime(2026, 10, 29, 6, 20, tzinfo=LA))
        self.write_net("2026-10-29 06:00:00 6 targets ok")
        self.alert.write_text(json.dumps({"alerts": [{
            "date": "2026-10-29", "tv": "all", "step": "netcheck",
            "error": "no route", "at": "2026-10-29T05:00:00-07:00"}]}))
        self.write_log("2026-10-29 06:18:00 boys-room: power on sent",
                       "2026-10-29 06:18:01 girls-room: power on sent",
                       "2026-10-29 06:19:00 boys-room: cast sent",
                       "2026-10-29 06:19:01 girls-room: cast sent")
        rc, _out, status = self.invoke("morning-on", "2026-10-29T06:20:00")
        self.assertEqual((rc, status["result"]), (0, "pass"))
        self.assertIn("6 targets ok", " ".join(status["evidence"]))
        saved = json.loads(self.alert.read_text(encoding="utf-8"))["alerts"]
        self.assertEqual(len(saved), 1)
        self.assertEqual(saved[0]["error"], "no route")
        self.assertEqual(saved[0]["resolved"], {
            "at": "2026-10-29T06:00:00-07:00", "reason": "later netcheck: 6 targets ok"})
        self.assertFalse((self.dir / "kids-tv-alert-ack.json").exists())

    def test_webhook_posts_once_acks_delivered_ids_and_stays_quiet_without_one(self):
        self.write_run_days(dt.datetime(2026, 10, 29, 6, 20, tzinfo=LA))
        self.write_net("2026-10-29 06:00:00 8 targets ok")
        self.write_log("2026-10-29 06:00:00 boys-room: power on sent")
        self.write_webhook()
        posted = []

        class Resp:
            def read(self):
                return b""

            def __enter__(self):
                return self

            def __exit__(self, *_a):
                return False

        def urlopen(request, timeout=10):
            posted.append((request.full_url, json.loads(request.data.decode("utf-8")),
                           request.get_header("Authorization")))
            return Resp()

        rc, _out, status = self.invoke("morning-on", "2026-10-29T06:20:00", urlopen=urlopen)
        self.assertEqual(rc, 1)
        self.assertEqual(len(posted), 1)
        self.assertEqual(posted[0][0], "https://alerts.example.test/hook")
        self.assertEqual(posted[0][2], "Bearer fixture-webhook-key")
        self.assertNotIn("SECRETTOKEN", json.dumps(posted[0][1]))
        self.assertNotIn("fixture-webhook-key", json.dumps(posted[0][1]))
        rc, _out, status = self.invoke("morning-on", "2026-10-29T06:20:00", urlopen=urlopen)
        self.assertEqual(rc, 1)
        self.assertEqual(len(posted), 1)
        self.write_log("2026-10-29 06:00:00 ERROR: Local Network permission blocked")
        rc, _out, status = self.invoke("morning-on", "2026-10-29T06:20:00", urlopen=urlopen)
        self.assertEqual(len(posted), 2)
        self.assertIn("Local Network", status["reason"])

        self.alert.write_text(json.dumps({"alerts": [
            {"date": "2026-10-29", "tv": "boys-room", "step": "on", "error": "boom",
             "at": "2026-10-29T06:00:00-07:00"}]}))
        ack_path = self.dir / "kids-tv-alert-ack.json"
        ack_path.write_text('{"acked": {"leave-this": "2026-10-29T00:00:00-07:00"}}\n')
        rc, _out, status = self.invoke("morning-on", "2026-10-29T06:20:00", urlopen=urlopen)
        self.assertIn("2026-10-29/boys-room/on", status["reason"])
        self.assertEqual(len(posted), 3)
        self.assertTrue(all(item[2] == "Bearer fixture-webhook-key" for item in posted))
        self.assertEqual(json.loads(ack_path.read_text(encoding="utf-8"))["acked"],
                         {"leave-this": "2026-10-29T00:00:00-07:00"})

        def boom(request, timeout=10):
            raise urllib.error.URLError("down")

        self.alert.write_text(json.dumps({"alerts": [
            {"date": "2026-10-29", "tv": "girls-room", "step": "cast", "error": "boom",
             "at": "2026-10-29T06:05:00-07:00"}]}))
        ack_path.unlink()
        sent = self.status.parent / (self.status.stem + "-sent.json")
        if sent.exists():
            sent.unlink()
        rc, _out, status = self.invoke("morning-on", "2026-10-29T06:20:00", urlopen=boom)
        self.assertEqual(rc, 1)
        self.assertIn("URLError", status["reason"])
        self.assertNotIn("alerts.example.test", status["reason"] + " ".join(status["evidence"]))
        self.assertFalse((self.dir / "kids-tv-alert-ack.json").exists())

        self.webhook.unlink()
        sent = self.status.parent / (self.status.stem + "-sent.json")
        if sent.exists():
            sent.unlink()
        rc, _out, _status = self.invoke("morning-on", "2026-10-29T06:20:00")
        self.assertEqual(rc, 1)
        self.assertFalse((self.dir / "kids-tv-alert-ack.json").exists())

        self.webhook.write_text("WEBHOOK_URL=https://user:SECRETTOKEN@alerts.example.test/hook\n")
        os.chmod(self.webhook, 0o644)
        rc, _out, status = self.invoke("morning-on", "2026-10-29T06:20:00")
        self.assertEqual(rc, 1)
        self.assertIn("chmod 600", status["reason"])

    def test_a_blip_fails_until_a_later_netcheck_and_syncs_clear_it(self):
        self.sonos()
        when = dt.datetime(2026, 11, 14, 20, 45, tzinfo=LA)
        self.write_run_days(when)
        self.write_blip_alerts()
        self.write_net("2026-11-14 11:00:00 8 targets ok\n"
                       "2026-11-14 11:20:00 netcheck: boys-room cast:8009 no route\n")
        self.write_log(
            "2026-11-14 11:21:00 boys-room: sonos alarm for 2026-11-15 failed, try 1 of 4: timed out",
            "2026-11-14 11:22:00 girls-room: sonos alarm for 2026-11-15 failed, try 1 of 4: timed out")
        rc, _out, status = self.invoke("evening", "2026-11-14T20:45:00")
        self.assertEqual((rc, status["result"]), (1, "fail"))
        self.assertIn("2026-11-14/all/netcheck", status["reason"])
        self.assertIn("2026-11-14/boys-room/sonos-sync", status["reason"])
        self.assertIn("2026-11-14/girls-room/sonos-sync", status["reason"])
        open_alerts = json.loads(self.alert.read_text(encoding="utf-8"))["alerts"]
        self.assertEqual(len(open_alerts), 3)
        self.assertTrue(all("resolved" not in item for item in open_alerts))
        self.assertFalse((self.dir / "kids-tv-alert-ack.json").exists())

        self.write_net("2026-11-14 11:20:00 netcheck: boys-room cast:8009 no route\n"
                       "2026-11-14 11:51:00 8 targets ok\n")
        self.write_log(
            "2026-11-14 11:21:00 boys-room: sonos alarm for 2026-11-15 failed, try 1 of 4: timed out",
            "2026-11-14 11:22:00 girls-room: sonos alarm for 2026-11-15 failed, try 1 of 4: timed out",
            "2026-11-14 20:40:00 boys-room: sonos alarm for 2026-11-15: already off",
            "2026-11-14 20:40:01 girls-room: sonos alarm for 2026-11-15: already off")
        rc, _out, status = self.invoke("evening", "2026-11-14T20:45:00")
        self.assertEqual((rc, status["result"]), (0, "pass"), status)
        self.assertNotIn("unacknowledged", status["reason"])
        saved = json.loads(self.alert.read_text(encoding="utf-8"))["alerts"]
        self.assertEqual([(item["tv"], item["step"]) for item in saved],
                         [("all", "netcheck"), ("boys-room", "sonos-sync"), ("girls-room", "sonos-sync")])
        by_alert = {(item["tv"], item["step"]): item for item in saved}
        self.assertEqual(by_alert[("all", "netcheck")]["error"], "no route")
        self.assertEqual(by_alert[("all", "netcheck")]["resolved"], {
            "at": "2026-11-14T11:51:00-08:00", "reason": "later netcheck: 8 targets ok"})
        self.assertEqual(by_alert[("boys-room", "sonos-sync")]["resolved"], {
            "at": "2026-11-14T20:40:00-08:00", "reason": "later sonos sync for boys-room succeeded"})
        self.assertEqual(by_alert[("girls-room", "sonos-sync")]["resolved"], {
            "at": "2026-11-14T20:40:01-08:00", "reason": "later sonos sync for girls-room succeeded"})
        self.assertNotIn("Not A Real Room", json.dumps(saved))
        self.assertFalse((self.dir / "kids-tv-alert-ack.json").exists())

    def test_webhook_failure_logs_http_status_and_snippet_without_the_key(self):
        self.write_run_days(dt.datetime(2026, 10, 29, 6, 20, tzinfo=LA))
        self.write_net("2026-10-29 06:00:00 8 targets ok")
        self.write_log("2026-10-29 06:00:00 boys-room: power on sent")
        self.write_webhook()

        def boom(request, timeout=10):
            self.assertEqual(request.get_header("Authorization"), "Bearer fixture-webhook-key")
            self.assertNotIn("fixture-webhook-key", request.data.decode("utf-8"))
            raise urllib.error.HTTPError(
                request.full_url, 401, "Unauthorized", {},
                io.BytesIO(b"rejected fixture-webhook-key please retry"))

        rc, out, status = self.invoke("morning-on", "2026-10-29T06:20:00", urlopen=boom)
        self.assertEqual(rc, 1)
        note = out + "\n" + status["reason"] + "\n" + " ".join(status["evidence"])
        self.assertIn("HTTP 401", note)
        self.assertIn("please retry", note)
        self.assertNotIn("fixture-webhook-key", note)
        self.assertNotIn("alerts.example.test", status["reason"] + " ".join(status["evidence"]))
        self.assertNotIn("fixture-webhook-key", self.log.read_text(encoding="utf-8"))
        self.assertFalse((self.dir / "kids-tv-alert-ack.json").exists())

    def test_missing_webhook_key_is_logged_and_not_sent(self):
        self.write_run_days(dt.datetime(2026, 10, 29, 6, 20, tzinfo=LA))
        self.write_net("2026-10-29 06:00:00 8 targets ok")
        self.write_log("2026-10-29 06:00:00 boys-room: power on sent")
        self.webhook.write_text("WEBHOOK_URL=https://alerts.example.test/hook\n")
        os.chmod(self.webhook, 0o600)

        def urlopen(request, timeout=10):
            raise AssertionError("posted without a key")

        rc, out, status = self.invoke("morning-on", "2026-10-29T06:20:00", urlopen=urlopen)
        self.assertEqual(rc, 1)
        self.assertIn("webhook key missing", out)
        self.assertIn("webhook key missing", status["reason"])
        self.assertIn("webhook key missing", self.log.read_text(encoding="utf-8"))
        self.assertNotIn("alerts.example.test", out + status["reason"] + " ".join(status["evidence"]))
        self.assertFalse((self.dir / "kids-tv-alert-ack.json").exists())

    def test_board_schedule_check_accepts_only_a_200_schedule(self):
        self.assertEqual(kt.BOARD_SCHEDULE_URL, "http://127.0.0.1:8780/schedule.json")
        self.assertLessEqual(kt.BOARD_SCHEDULE_TIMEOUT, 5)

        def opener(status, body):
            def open_url(request, timeout=None):
                self.assertEqual(request.full_url, kt.BOARD_SCHEDULE_URL)
                self.assertEqual(timeout, kt.BOARD_SCHEDULE_TIMEOUT)
                return _BoardResponse(status, body)
            return open_url

        schedule = b'{"days":{"monday":{"enabled":true}}}'
        self.assertIsNone(kt.board_schedule_problem(opener(200, schedule)))

        def down(request, timeout=None):
            raise OSError("down")

        self.assertEqual(kt.board_schedule_problem(down), "the board is not answering")

        def http_error(request, timeout=None):
            raise urllib.error.HTTPError(request.full_url, 503, "no", {}, io.BytesIO(b""))

        self.assertEqual(kt.board_schedule_problem(http_error), "the board returned HTTP 503")
        self.assertEqual(kt.board_schedule_problem(opener(200, b"not-json")),
                         "the board did not return a schedule")
        self.assertEqual(kt.board_schedule_problem(opener(200, b"{}")),
                         "the board did not return a schedule")
        self.assertEqual(kt.board_schedule_problem(opener(200, b'{"days":{}}')),
                         "the board did not return a schedule")
        self.assertEqual(kt.board_schedule_problem(opener(404, schedule)),
                         "the board returned HTTP 404")

    def test_quiet_tick_reports_a_down_board_once_then_a_recovery(self):
        self.write_run_days(dt.datetime(2026, 10, 30, 7, 30, tzinfo=LA))
        self.ran.write_text(json.dumps({"date": "2026-10-30", "slots": ["morning-on"]}))
        self.write_webhook()
        posted = []

        class Resp:
            def read(self):
                return b""

            def __enter__(self):
                return self

            def __exit__(self, *_a):
                return False

        def urlopen(request, timeout=10):
            self.assertEqual(request.full_url, "https://alerts.example.test/hook")
            self.assertEqual(request.get_header("Authorization"), "Bearer fixture-webhook-key")
            self.assertNotIn("fixture-webhook-key", request.data.decode("utf-8"))
            posted.append(json.loads(request.data.decode("utf-8")))
            return Resp()

        def down(request, timeout=None):
            raise OSError("down")

        rc, out, status = self.invoke(None, "2026-10-30T07:30:00", urlopen=urlopen, board=down)
        self.assertEqual(rc, 1)
        self.assertNotIn("nothing due", out)
        self.assertEqual(status["result"], "fail")
        self.assertEqual(status["slot"], "board")
        self.assertIn("the board is not answering", status["reason"])
        self.assertEqual(len(posted), 1)
        self.assertEqual(posted[0]["slot"], "board")
        self.assertEqual(posted[0]["result"], "fail")
        self.assertNotIn("fixture-webhook-key", json.dumps(posted[0]))
        self.assertEqual(json.loads(self.ran.read_text(encoding="utf-8"))["slots"], ["morning-on"])

        rc, _out, status = self.invoke(None, "2026-10-30T07:35:00", urlopen=urlopen, board=down)
        self.assertEqual(rc, 1)
        self.assertEqual(status["result"], "fail")
        self.assertEqual(len(posted), 1)

        rc, out, status = self.invoke(None, "2026-10-30T07:40:00", urlopen=urlopen)
        self.assertEqual(rc, 0)
        self.assertIn("nothing due", out)
        self.assertEqual(status["result"], "pass")
        self.assertEqual(status["slot"], "board")
        self.assertEqual(status["reason"], "The board is answering.")
        self.assertEqual(len(posted), 1)
        self.assertFalse((self.dir / "status-sent.json").exists())

        rc, _out, status = self.invoke(None, "2026-10-30T07:45:00", urlopen=urlopen, board=down)
        self.assertEqual(rc, 1)
        self.assertEqual(status["result"], "fail")
        self.assertEqual(len(posted), 2)

    def test_a_passing_on_check_fails_when_the_board_is_down(self):
        self.write_run_days(dt.datetime(2026, 10, 29, 6, 20, tzinfo=LA))
        self.write_net("2026-10-29 06:00:00 8 targets ok")
        self.write_log("2026-10-29 06:18:00 boys-room: power on sent",
                       "2026-10-29 06:18:01 girls-room: power on sent",
                       "2026-10-29 06:19:00 boys-room: cast sent",
                       "2026-10-29 06:19:01 girls-room: cast sent")

        def down(request, timeout=None):
            raise OSError("down")

        rc, _out, status = self.invoke("morning-on", "2026-10-29T06:20:00", board=down)
        self.assertEqual(rc, 1)
        self.assertEqual(status["result"], "fail")
        self.assertEqual(status["slot"], "morning-on")
        self.assertIn("the board is not answering", status["reason"])
        self.assertNotIn("did not turn on", status["reason"])
        self.assertNotIn("did not cast", status["reason"])

    def test_healthcheck_plists_cover_the_interval_and_the_evening(self):
        morning = plistlib.loads((ROOT / "launchd" / "com.davidcasas.morningboard.kids-tv-healthcheck.plist").read_bytes())
        evening = plistlib.loads(
            (ROOT / "launchd" / "com.davidcasas.morningboard.kids-tv-healthcheck-evening.plist").read_bytes())
        self.assertEqual(morning["Label"], "com.davidcasas.morningboard.kids-tv-healthcheck")
        self.assertEqual(morning["ProgramArguments"],
                         ["/usr/bin/python3", "__REPO__/scripts/kids-tv.py", "healthcheck"])
        self.assertEqual(morning["StartInterval"], 300)
        self.assertNotIn("StartCalendarInterval", morning)
        self.assertNotIn("RunAtLoad", morning)
        self.assertEqual(evening["ProgramArguments"],
                         ["/usr/bin/python3", "__REPO__/scripts/kids-tv.py", "healthcheck", "--slot", "evening"])
        self.assertEqual(evening["StartCalendarInterval"], {"Hour": 20, "Minute": 45})
        self.assertNotIn("Weekday", evening["StartCalendarInterval"])
        self.assertNotIn("RunAtLoad", evening)


if __name__ == "__main__":
    unittest.main()
