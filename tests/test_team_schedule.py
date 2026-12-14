"""S14 (spec A): bot team schedules, retries, alerts, the daily spend cap and the schedule config in ui_server.
Nothing here starts claude: the scheduler gets a fake start, and the real start_team_run runs with launch patched."""
import contextlib
import io
import json
import os
import sys
import threading
import time
import unittest
from datetime import date, datetime, time as dtime, timedelta, timezone
from unittest.mock import patch
from zoneinfo import ZoneInfo

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import test_team_dashboard as dash  # noqa: E402  (TeamBase: temp runs folder, config and demo database)

ui_server = dash.ui_server
RUN, RUN2, RUN3 = dash.RUN, dash.RUN2, dash.RUN3
UTC = timezone.utc
BRIS = ZoneInfo("Australia/Brisbane")
SWEEP = {"id": "morning-sweep", "name": "Morning pipeline sweep", "job": "sweep", "days": "mon-fri", "time": "08:30",
         "tz": "Australia/Brisbane", "enabled": True}
BRIEF = {"id": "daily-briefing", "name": "Founder's daily briefing", "job": "briefing", "days": "mon-fri",
         "time": "07:45", "tz": "Australia/Brisbane", "enabled": False}
NEW_KEYS = ("daily_budget_usd", "grace_minutes", "catchup_hours", "retry_delay_seconds", "max_attempts", "scheduler",
            "schedules")
CAP_MSG = "Daily bot team budget used: US$5.02 of US$5.00 today. Raise team.daily_budget_usd or wait until tomorrow."


def bris(day, hour, minute, second=0):
    """A time in Brisbane in December 2026 (14 Dec 2026 is a Monday)."""
    return datetime(2026, 12, day, hour, minute, second, tzinfo=BRIS)


MON_SLOT, TUE_SLOT = bris(14, 8, 30), bris(15, 8, 30)


def utc_iso(dt):
    return dt.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


class SlotTest(unittest.TestCase):
    def test_a_weekend_has_no_slots(self):
        slots = ui_server.slots_between(SWEEP, bris(11, 9, 0), bris(14, 9, 0))  # Fri 09:00 .. Mon 09:00
        self.assertEqual(slots, [datetime(2026, 12, 13, 22, 30, tzinfo=UTC)])  # Mon 08:30 Brisbane
        self.assertEqual(slots[0].utcoffset(), timedelta(0))

    def test_after_is_open_and_until_is_closed(self):
        self.assertEqual(ui_server.slots_between(SWEEP, MON_SLOT, TUE_SLOT), [TUE_SLOT])
        self.assertEqual(ui_server.slots_between(SWEEP, MON_SLOT, TUE_SLOT - timedelta(seconds=1)), [])
        self.assertEqual(ui_server.slots_between(SWEEP, TUE_SLOT, MON_SLOT), [])

    def test_a_comma_list_of_days(self):
        s = dict(SWEEP, days="tue, thu ,SAT", time="19:05")
        slots = ui_server.slots_between(s, bris(14, 0, 0), bris(21, 0, 0))
        self.assertEqual(slots, [bris(15, 19, 5), bris(17, 19, 5), bris(19, 19, 5)])

    def test_times_are_read_in_the_schedule_time_zone_across_a_dst_change(self):
        syd = ZoneInfo("Australia/Sydney")  # daylight saving starts on Sunday 4 Oct 2026
        s = dict(SWEEP, tz="Australia/Sydney")
        slots = ui_server.slots_between(s, datetime(2026, 10, 2, 0, 0, tzinfo=syd), datetime(2026, 10, 6, 0, 0, tzinfo=syd))
        self.assertEqual(slots, [datetime(2026, 10, 1, 22, 30, tzinfo=UTC), datetime(2026, 10, 4, 21, 30, tzinfo=UTC)])

    def test_latest_slot(self):
        self.assertEqual(ui_server.latest_slot(SWEEP, bris(14, 10, 0)), MON_SLOT)
        self.assertEqual(ui_server.latest_slot(SWEEP, MON_SLOT), MON_SLOT)
        self.assertEqual(ui_server.latest_slot(SWEEP, bris(13, 12, 0)), bris(11, 8, 30))  # Sunday: Friday's

    def test_naive_datetimes_are_refused(self):
        with self.assertRaises(ValueError):
            ui_server.slots_between(SWEEP, datetime(2026, 12, 11, 9, 0), bris(14, 9, 0))
        with self.assertRaises(ValueError):
            ui_server.latest_slot(SWEEP, datetime(2026, 12, 14, 9, 0))
        with self.assertRaises(ValueError):
            ui_server.scheduler_tick(now=datetime(2026, 12, 14, 9, 0), start=lambda *a, **k: None)


class Quiet(dash.TeamBase):
    """TeamBase with toasts and the once-only config warnings isolated per test."""

    def setUp(self):
        super().setUp()
        for p in (patch.object(ui_server.notify, "toast"), patch.object(ui_server, "_schedule_warned", set())):
            p.start()
            self.addCleanup(p.stop)
        self.toast = ui_server.notify.toast


class ScheduleConfigTest(Quiet):
    def test_defaults(self):
        self.config = {}
        cfg = ui_server.team_config()
        self.assertEqual({k: cfg[k] for k in NEW_KEYS[:-1]},
                         {"daily_budget_usd": 5.0, "grace_minutes": 15, "catchup_hours": 6, "retry_delay_seconds": 120,
                          "max_attempts": 2, "scheduler": True})
        self.assertEqual(cfg["schedules"], [BRIEF, dict(SWEEP, enabled=False)])

    def test_repo_config_json_has_the_same_values(self):
        with open(os.path.join(dash.REPO, "config.json"), encoding="utf-8") as f:
            block = json.load(f)["team"]
        for key in NEW_KEYS:
            self.assertEqual(block[key], ui_server.TEAM_DEFAULTS[key], key)

    def test_the_result_is_a_copy(self):
        self.config = {}
        ui_server.team_config()["schedules"][0]["enabled"] = True
        self.assertFalse(ui_server.team_config()["schedules"][0]["enabled"])
        self.assertFalse(ui_server.TEAM_DEFAULTS["schedules"][0]["enabled"])

    def test_values_from_the_block(self):
        nameless = {k: v for k, v in SWEEP.items() if k != "name"}
        self.config = {"team": {"daily_budget_usd": 7, "grace_minutes": 5, "catchup_hours": 2, "retry_delay_seconds": 0,
                                "max_attempts": 3, "scheduler": False,
                                "schedules": [dict(SWEEP, days=" MON,wed ", tz="Asia/Manila"), dict(nameless, id="x-2")]}}
        cfg = ui_server.team_config()
        self.assertEqual({k: cfg[k] for k in NEW_KEYS[:-1]},
                         {"daily_budget_usd": 7.0, "grace_minutes": 5, "catchup_hours": 2, "retry_delay_seconds": 0,
                          "max_attempts": 3, "scheduler": False})
        self.assertEqual(cfg["schedules"], [dict(SWEEP, days="mon,wed", tz="Asia/Manila"),
                                            dict(nameless, id="x-2", name="x-2")])
        self.config = {"team": {"schedules": []}}  # an empty list means no schedules
        self.assertEqual(ui_server.team_config()["schedules"], [])

    def test_bad_values_keep_the_defaults(self):
        with self.assertLogs("cco.ui", "WARNING"):
            for bad in ("x", -1, None, True, float("nan"), float("inf")):
                self.config = {"team": {"daily_budget_usd": bad, "grace_minutes": bad, "catchup_hours": bad,
                                        "retry_delay_seconds": bad, "max_attempts": bad, "scheduler": "yes"}}
                cfg = ui_server.team_config()
                self.assertEqual({k: cfg[k] for k in NEW_KEYS[:-1]},
                                 {k: ui_server.TEAM_DEFAULTS[k] for k in NEW_KEYS[:-1]}, bad)
            for bad in (0, 1.5, 99):
                self.config = {"team": {"max_attempts": bad, "daily_budget_usd": 0}}
                self.assertEqual((ui_server.team_config()["max_attempts"], ui_server.team_config()["daily_budget_usd"]),
                                 (2, 5.0))

    def test_out_of_range_values_fall_back_with_a_warning(self):
        self.config = {"team": {"grace_minutes": 1441, "catchup_hours": 1e308, "retry_delay_seconds": 86401,
                                "max_attempts": 6, "daily_budget_usd": -2}}
        with self.assertLogs("cco.ui", "WARNING") as logs:
            cfg = ui_server.team_config()
        self.assertEqual({k: cfg[k] for k in NEW_KEYS[:-2]}, {k: ui_server.TEAM_DEFAULTS[k] for k in NEW_KEYS[:-2]})
        self.assertEqual(len(logs.output), 5)
        self.assertTrue(any("grace_minutes" in line and "1440" in line for line in logs.output), logs.output)

    def test_the_upper_limits_are_allowed(self):
        self.config = {"team": {"grace_minutes": 1440, "catchup_hours": 168, "retry_delay_seconds": 86400,
                                "max_attempts": 5}}
        with self.assertNoLogs("cco.ui", "WARNING"):
            cfg = ui_server.team_config()
        self.assertEqual((cfg["grace_minutes"], cfg["catchup_hours"], cfg["retry_delay_seconds"], cfg["max_attempts"]),
                         (1440, 168, 86400, 5))

    def test_bad_schedule_entries_are_skipped_with_a_warning(self):
        good = dict(SWEEP, id="ok-1")
        bad = [dict(SWEEP, id="d", days="weekdays"), dict(SWEEP, id="d2", days=""), dict(SWEEP, id="t1", time="8:30"),
               dict(SWEEP, id="t2", time="24:00"), dict(SWEEP, id="z", tz="Mars/Olympus"), dict(SWEEP, id="z2", tz=5),
               dict(SWEEP, id="j", job="payroll"), "not a dict", dict(SWEEP, id=""), dict(SWEEP, id="has space"),
               dict(SWEEP, id="ok-1"), dict(SWEEP, id="e", enabled="yes"),
               {k: v for k, v in SWEEP.items() if k != "time"}]
        self.config = {"team": {"schedules": [good] + bad}}
        with self.assertLogs("cco.ui", "WARNING") as logs:
            cfg = ui_server.team_config()
        self.assertEqual(cfg["schedules"], [good])
        self.assertEqual(len(logs.output), len(bad))
        with self.assertNoLogs("cco.ui", "WARNING"):  # warned once, not on every poll
            ui_server.team_config()

    def test_schedules_that_are_not_a_list_keep_the_defaults(self):
        self.config = {"team": {"schedules": {"id": "x"}}}
        with self.assertLogs("cco.ui", "WARNING"):
            self.assertEqual([s["id"] for s in ui_server.team_config()["schedules"]], ["daily-briefing", "morning-sweep"])


class DailyCapTest(Quiet):
    def setUp(self):
        super().setUp()
        p = patch.object(ui_server, "launch")
        self.launch = p.start()
        self.addCleanup(p.stop)

    def run_on(self, run_id, when, cost, kind="team"):
        return self.make_run(run_id, kind=kind, created=ui_server.iso(when.timestamp()), cost_total=cost)

    def test_spend_counts_team_runs_by_the_local_date_they_started(self):
        today, now = date.today(), datetime.now().astimezone()
        self.run_on(RUN, datetime.combine(today, dtime(0, 5)).astimezone(), 2.6)  # just after local midnight
        self.run_on(RUN2, now, 2.6)
        self.run_on(RUN3, datetime.combine(today, dtime(0, 0)).astimezone() - timedelta(minutes=1), 3.0)  # yesterday
        self.run_on("abcdef12345a", now, 10.0, kind=None)  # a plan run
        self.make_run("abcdef12345b", created="junk", cost_total=1.0)
        self.make_run("abcdef12345c", created=ui_server.iso(time.time()))  # no cost yet
        self.make_run("abcdef12345d", created=ui_server.iso(time.time()), cost_total="lots")
        self.assertAlmostEqual(ui_server.daily_team_spend(), 5.2)
        self.assertAlmostEqual(ui_server.daily_team_spend(today - timedelta(days=1)), 3.0)

    def test_a_start_is_refused_once_the_cap_is_reached(self):
        now = datetime.now().astimezone()
        self.run_on(RUN, now, 2.6)
        self.run_on(RUN2, now, 2.42)
        with self.assertRaises(ValueError) as cm:
            ui_server.start_run({"kind": "team"})
        self.assertEqual(str(cm.exception), CAP_MSG)
        self.assertEqual(sorted(os.listdir(ui_server.RUNS)), [RUN, RUN2])  # nothing was created
        self.assertFalse(os.path.exists(self.db))
        self.launch.assert_not_called()
        with self.assertRaisesRegex(ValueError, "Daily bot team budget used"):  # scheduled starts too
            ui_server.start_team_run({"job": "briefing"}, trigger="scheduled", schedule_id="daily-briefing")

    def test_two_runs_of_2_60_block_the_third(self):
        now = datetime.now().astimezone()
        self.run_on(RUN, now, 2.6)
        self.run_on(RUN2, now, 2.6)
        with self.assertRaisesRegex(ValueError, r"US\$5\.20 of US\$5\.00 today"):
            ui_server.start_run({"kind": "team"})

    def test_yesterdays_runs_do_not_count(self):
        yesterday = datetime.now().astimezone() - timedelta(days=1)
        self.run_on(RUN, yesterday, 2.6)
        self.run_on(RUN2, yesterday, 2.6)
        self.run_on(RUN3, datetime.now().astimezone(), 2.39)
        self.assertEqual(ui_server.start_run({"kind": "team"})["kind"], "team")
        self.launch.assert_called_once()

    def test_a_finished_run_without_a_cost_is_read_from_its_events(self):
        created = ui_server.iso(time.time())
        self.make_run(RUN, created=created, events=[  # no cost_total: the largest result total counts
            {"type": "system"}, {"type": "result", "total_cost_usd": 0.4}, "junk",
            {"type": "assistant", "total_cost_usd": 9.0}, {"type": "result", "total_cost_usd": 0.9},
            {"type": "result", "total_cost_usd": 0.7}])
        self.make_run(RUN2, created=created, cost_total=0, events=[{"type": "result", "total_cost_usd": 1.1}])
        self.make_run(RUN3, created=created, cost_total=0.5, events=[{"type": "result", "total_cost_usd": 3.0}])
        self.make_run("abcdef12345a", created=created, events=[{"type": "result", "total_cost_usd": "lots"}])
        self.assertAlmostEqual(ui_server.daily_team_spend(), 0.9 + 1.1 + 0.5)

    def test_continue_and_messages_are_capped_too(self):
        now = datetime.now().astimezone()
        self.run_on(RUN, now, 4.0)
        self.make_run(RUN2, created=ui_server.iso(now.timestamp()), cost_total=1.2, session_id=dash.SID)  # budget left
        before = ui_server.load_meta(RUN2)
        with self.assertRaisesRegex(ValueError, r"Daily bot team budget used: US\$5\.20 of US\$5\.00 today"):
            ui_server.message_run({"id": RUN2, "text": "Carry on."})
        with self.assertRaisesRegex(ValueError, "Daily bot team budget used"):
            ui_server.resume({"run_id": RUN2})
        self.assertEqual(ui_server.load_meta(RUN2), before)
        self.launch.assert_not_called()
        self.config = {"team": {"daily_budget_usd": 6}}
        ui_server.resume({"run_id": RUN2})
        self.launch.assert_called_once()

    def test_unpausing_a_live_run_is_not_capped(self):
        self.make_run(RUN, created=ui_server.iso(time.time()), cost_total=1.9, status="pausing", session_id=dash.SID,
                      status_before_pause="executing")
        self.run_on(RUN2, datetime.now().astimezone(), 4.0)
        ui_server.PROCS[RUN] = object()
        self.assertFalse(ui_server.resume({"run_id": RUN})["paused"])
        self.assertEqual(ui_server.load_meta(RUN)["status"], "executing")
        self.launch.assert_not_called()

    def test_the_cap_comes_from_config(self):
        now = datetime.now().astimezone()
        self.run_on(RUN, now, 2.6)
        self.run_on(RUN2, now, 2.6)
        self.config = {"team": {"daily_budget_usd": 6}}
        ui_server.start_run({"kind": "team"})
        self.config = {"team": {"daily_budget_usd": 5.2}}  # spend equal to the cap is refused
        with self.assertRaisesRegex(ValueError, r"US\$5\.20 of US\$5\.20 today"):
            ui_server.start_run({"kind": "team"})


class SchedBase(Quiet):
    """A scheduler with a fake start: every start makes a running team run (its process is a placeholder)."""

    def setUp(self):
        super().setUp()
        self.config = {"team": {"approver_name": "Test Approver", "schedules": [dict(SWEEP)]}}
        self.started, self.refuse = [], None

    def fake_start(self, body, trigger="manual", schedule_id=None):
        if self.refuse:
            raise ValueError(self.refuse)
        rid = "5c4ed0000%03d" % (len(self.started) + 1)
        self.make_run(rid, status="executing", created=ui_server.iso(time.time()),
                      team={"budget_usd": 2.0, "db": self.db, "job": body["job"], "trigger": trigger,
                            "schedule_id": schedule_id})
        ui_server.PROCS[rid] = object()
        self.started.append({"job": body["job"], "trigger": trigger, "schedule_id": schedule_id, "id": rid})
        return {"id": rid}

    def finish(self, run_id, status):
        meta = ui_server.load_meta(run_id)
        meta["status"] = status
        ui_server.save_meta(meta)
        ui_server.PROCS.pop(run_id, None)

    def tick(self, now):
        ui_server.scheduler_tick(now=now, start=self.fake_start)

    def path(self):
        return ui_server.schedule_state_path()

    def write_state(self, schedules=None, alerts=None, alerted_runs=()):
        os.makedirs(os.path.dirname(self.path()), exist_ok=True)
        with open(self.path(), "w", encoding="utf-8") as f:
            json.dump({"schedules": schedules or {}, "alerts": alerts or [], "alerted_runs": list(alerted_runs)}, f)

    def state(self):
        state, problem = ui_server.load_schedule_state(self.path())
        self.assertIsNone(problem)
        return state

    def sched(self, sid="morning-sweep"):
        return self.state()["schedules"][sid]

    def alerts(self):
        return [a["text"] for a in self.state()["alerts"]]


class SchedulerTickTest(SchedBase):
    def test_a_first_tick_never_fires_a_past_slot(self):
        self.tick(MON_SLOT + timedelta(minutes=5))  # enabled in config, no state yet
        self.tick(MON_SLOT + timedelta(minutes=5, seconds=30))
        self.assertEqual(self.started, [])
        self.assertEqual(self.sched()["last_slot"], utc_iso(MON_SLOT))
        self.tick(TUE_SLOT + timedelta(minutes=1))
        self.assertEqual([s["trigger"] for s in self.started], ["scheduled"])

    def test_a_due_slot_fires_once(self):
        self.write_state({"morning-sweep": {"last_slot": utc_iso(MON_SLOT)}})
        self.tick(TUE_SLOT + timedelta(minutes=5))
        self.tick(TUE_SLOT + timedelta(minutes=5, seconds=30))
        (s,) = self.started
        self.assertEqual((s["job"], s["trigger"], s["schedule_id"]), ("sweep", "scheduled", "morning-sweep"))
        st = self.sched()
        self.assertEqual((st["last_slot"], st["last_run"], st["attempt"]), (utc_iso(TUE_SLOT), s["id"], 1))
        (h,) = st["history"]
        self.assertEqual({k: h[k] for k in ("slot", "run_id", "trigger", "status")},
                         {"slot": utc_iso(TUE_SLOT), "run_id": s["id"], "trigger": "scheduled", "status": "started"})
        self.assertEqual(self.alerts(), [])
        self.finish(s["id"], "done")
        self.tick(TUE_SLOT + timedelta(minutes=10))  # the run finishing changes nothing
        self.assertEqual(len(self.started), 1)

    def test_a_late_slot_within_catchup_hours_runs_and_alerts(self):
        self.write_state({"morning-sweep": {"last_slot": utc_iso(MON_SLOT)}})
        self.tick(TUE_SLOT + timedelta(hours=2))
        self.assertEqual([s["trigger"] for s in self.started], ["catch-up"])
        self.assertEqual(self.alerts(), ["Ran late: Morning pipeline sweep was due at 08:30 Brisbane Tue 15 Dec, "
                                         "started at 10:30 Brisbane."])
        self.assertEqual(self.state()["alerts"][0]["level"], "warning")
        self.toast.assert_called_once()

    def test_a_slot_older_than_catchup_hours_is_missed(self):
        self.write_state({"morning-sweep": {"last_slot": utc_iso(MON_SLOT)}})
        self.tick(TUE_SLOT + timedelta(hours=8))
        self.tick(TUE_SLOT + timedelta(hours=8, seconds=30))
        self.assertEqual(self.started, [])
        self.assertEqual(self.alerts(), ["Missed 1 run(s) of Morning pipeline sweep (last due 08:30 Brisbane Tue 15 Dec); "
                                         "the dashboard was not running."])
        st = self.sched()
        self.assertEqual((st["last_slot"], st["last_run"]), (utc_iso(TUE_SLOT), None))
        self.assertEqual(st["history"][-1]["status"], "missed")

    def test_older_due_slots_are_missed_once_and_the_newest_runs(self):
        self.write_state({"morning-sweep": {"last_slot": utc_iso(bris(10, 8, 30))}})  # Thursday
        self.tick(MON_SLOT + timedelta(minutes=2))
        self.tick(MON_SLOT + timedelta(minutes=2, seconds=30))
        self.assertEqual([s["trigger"] for s in self.started], ["scheduled"])
        self.assertEqual(self.alerts(), ["Missed 1 run(s) of Morning pipeline sweep (last due 08:30 Brisbane Fri 11 Dec); "
                                         "the dashboard was not running."])
        self.assertEqual(self.sched()["last_slot"], utc_iso(MON_SLOT))

    def test_a_running_team_run_is_waited_for_within_grace_then_refused(self):
        self.write_state({"morning-sweep": {"last_slot": utc_iso(MON_SLOT)}})
        self.make_run(RUN, status="executing")
        ui_server.PROCS[RUN] = object()
        before = self.state()
        self.tick(TUE_SLOT + timedelta(minutes=10))
        self.assertEqual(self.state(), before)  # waiting: no state change
        self.tick(TUE_SLOT + timedelta(minutes=20))
        self.assertEqual(self.started, [])
        st = self.sched()
        self.assertEqual(st["last_slot"], utc_iso(TUE_SLOT))
        self.assertEqual(st["history"][-1]["status"], f"refused: A bot team run is already running: {RUN}")
        (alert,) = self.state()["alerts"]
        self.assertEqual(alert["level"], "error")
        self.assertEqual(alert["text"], "Morning pipeline sweep did not run (due 08:30 Brisbane Tue 15 Dec): "
                                        f"A bot team run is already running: {RUN}")

    def test_two_schedules_due_together_run_one_after_the_other(self):
        self.config["team"]["schedules"] = [dict(SWEEP), dict(BRIEF, time="08:30", enabled=True)]
        self.write_state({"morning-sweep": {"last_slot": utc_iso(MON_SLOT)},
                          "daily-briefing": {"last_slot": utc_iso(MON_SLOT)}})
        self.tick(TUE_SLOT + timedelta(minutes=1))
        self.assertEqual([s["job"] for s in self.started], ["sweep"])
        self.assertEqual(self.sched("daily-briefing")["last_slot"], utc_iso(MON_SLOT))  # still waiting
        self.finish(self.started[0]["id"], "done")
        self.tick(TUE_SLOT + timedelta(minutes=9))
        self.assertEqual([(s["job"], s["trigger"]) for s in self.started], [("sweep", "scheduled"), ("briefing", "scheduled")])
        self.assertEqual(self.alerts(), [])

    def test_a_refused_start_is_recorded_and_alerted_once(self):
        self.write_state({"morning-sweep": {"last_slot": utc_iso(MON_SLOT)}})
        self.refuse = CAP_MSG
        self.tick(TUE_SLOT + timedelta(minutes=5))
        self.tick(TUE_SLOT + timedelta(minutes=5, seconds=30))
        self.assertEqual(self.started, [])
        st = self.sched()
        self.assertEqual(st["history"][-1]["status"], "refused: " + CAP_MSG)
        self.assertEqual((st["last_slot"], st["last_run"]), (utc_iso(TUE_SLOT), None))
        self.assertEqual(self.alerts(), [f"Morning pipeline sweep did not run (due 08:30 Brisbane Tue 15 Dec): {CAP_MSG}"])

    def test_disabled_schedules_do_nothing_and_the_state_override_wins(self):
        self.config["team"]["schedules"] = [dict(SWEEP, enabled=False)]
        self.write_state({"morning-sweep": {"last_slot": utc_iso(MON_SLOT)}})
        self.tick(TUE_SLOT + timedelta(minutes=1))
        self.assertEqual(self.started, [])
        self.write_state({"morning-sweep": {"last_slot": utc_iso(MON_SLOT), "enabled": True}})
        self.tick(TUE_SLOT + timedelta(minutes=2))
        self.assertEqual(len(self.started), 1)
        self.finish(self.started[0]["id"], "done")
        self.config["team"]["schedules"] = [dict(SWEEP, enabled=True)]
        self.write_state({"morning-sweep": {"last_slot": utc_iso(MON_SLOT), "enabled": False}})
        self.tick(TUE_SLOT + timedelta(minutes=3))
        self.assertEqual(len(self.started), 1)

    def test_a_last_slot_in_the_future_is_reset_without_firing(self):
        self.write_state({"morning-sweep": {"last_slot": utc_iso(bris(16, 8, 30))}})  # Wednesday; it is Tuesday
        self.tick(TUE_SLOT + timedelta(minutes=5))
        self.tick(TUE_SLOT + timedelta(minutes=6))
        self.assertEqual(self.started, [])
        st = self.sched()
        self.assertEqual(st["last_slot"], utc_iso(TUE_SLOT))
        (h,) = st["history"]
        self.assertEqual((h["slot"], h["run_id"], h["status"]), (utc_iso(TUE_SLOT), None, "reset"))
        self.assertIn("later than now", h["note"])
        self.tick(bris(16, 8, 31))
        self.assertEqual([s["trigger"] for s in self.started], ["scheduled"])

    def test_a_huge_catchup_value_cannot_break_a_tick(self):
        self.write_state({"morning-sweep": {"last_slot": utc_iso(MON_SLOT)}})
        self.config["team"]["catchup_hours"] = 1e308
        with self.assertLogs("cco.ui", "WARNING"):
            self.tick(TUE_SLOT + timedelta(hours=8))
        self.assertEqual(self.started, [])  # the default 6 hours: missed
        self.assertTrue(self.alerts()[0].startswith("Missed 1 run(s)"))

    def test_junk_in_a_schedule_entry_is_cleaned_not_fatal(self):
        self.write_state({"morning-sweep": {"last_slot": "yesterday", "attempt": "x", "history": "no", "last_run": 5}})
        self.tick(TUE_SLOT + timedelta(minutes=5))
        self.assertEqual(self.started, [])  # no usable last_slot: start from the latest slot, fire nothing
        self.assertEqual(self.sched()["last_slot"], utc_iso(TUE_SLOT))

    def test_one_broken_schedule_does_not_stop_the_others(self):
        self.config["team"]["schedules"] = [dict(BRIEF, time="08:30", enabled=True), dict(SWEEP)]
        self.write_state({"morning-sweep": {"last_slot": utc_iso(MON_SLOT)},
                          "daily-briefing": {"last_slot": utc_iso(MON_SLOT)}})
        real = ui_server.slots_between

        def flaky(schedule, *a):
            if schedule["id"] == "daily-briefing":
                raise RuntimeError("boom")
            return real(schedule, *a)
        with patch.object(ui_server, "slots_between", flaky), self.assertLogs("cco.ui", "ERROR"):
            self.tick(TUE_SLOT + timedelta(minutes=1))
        self.assertEqual([s["job"] for s in self.started], ["sweep"])


class RetryTest(SchedBase):
    def fire(self):
        self.write_state({"morning-sweep": {"last_slot": utc_iso(MON_SLOT)}})
        self.tick(TUE_SLOT + timedelta(minutes=5))
        return self.started[0]["id"]

    def test_a_failed_scheduled_run_is_retried_once_then_a_person_is_alerted(self):
        first = self.fire()
        self.finish(first, "failed")
        t0 = TUE_SLOT + timedelta(minutes=30)
        self.tick(t0)  # first seen: the retry delay starts now
        self.tick(t0 + timedelta(seconds=60))
        self.assertEqual(len(self.started), 1)
        self.tick(t0 + timedelta(seconds=130))
        self.assertEqual(len(self.started), 2)
        retry = self.started[1]
        self.assertEqual((retry["job"], retry["trigger"], retry["schedule_id"]), ("sweep", "retry", "morning-sweep"))
        st = self.sched()
        self.assertEqual((st["attempt"], st["last_run"], st["last_slot"]), (2, retry["id"], utc_iso(TUE_SLOT)))
        self.assertEqual({k: st["history"][-1][k] for k in ("slot", "run_id", "trigger", "status")},
                         {"slot": utc_iso(TUE_SLOT), "run_id": retry["id"], "trigger": "retry", "status": "started"})
        self.finish(retry["id"], "failed")
        t1 = t0 + timedelta(minutes=10)
        for k in range(4):
            self.tick(t1 + timedelta(seconds=200 * k))
        self.assertEqual(len(self.started), 2)  # no third run
        texts = self.alerts()
        self.assertEqual(texts.count("Morning pipeline sweep failed twice (failed). A person needs to look at run "
                                     f"{retry['id']}."), 1)
        self.assertIn(f"Bot team run {first} (morning sweep, scheduled) failed.", texts)
        self.assertIn(f"Bot team run {retry['id']} (morning sweep, retry) failed.", texts)
        self.assertEqual(len(texts), 3)

    def test_an_interrupted_run_is_retried(self):
        first = self.fire()
        self.finish(first, "executing")  # its process is gone: the dashboard restarted while it ran
        t0 = TUE_SLOT + timedelta(minutes=30)
        self.tick(t0)
        self.tick(t0 + timedelta(seconds=120))
        self.assertEqual([s["trigger"] for s in self.started], ["scheduled", "retry"])
        self.assertIn(f"Bot team run {first} (morning sweep, scheduled) was interrupted.", self.alerts())

    def test_stopped_done_and_awaiting_runs_are_not_retried(self):
        for status in ("stopped", "done", "awaiting-approval", "paused"):
            with self.subTest(status=status):
                self.started.clear()
                first = self.fire()
                self.finish(first, status)
                for k in range(3):
                    self.tick(TUE_SLOT + timedelta(minutes=30, seconds=200 * k))
                self.assertEqual(len(self.started), 1)
                self.assertEqual(self.alerts(), [])

    def test_the_retry_waits_while_another_team_run_is_running(self):
        first = self.fire()
        self.finish(first, "failed")
        self.make_run(RUN, status="executing")
        ui_server.PROCS[RUN] = object()
        t0 = TUE_SLOT + timedelta(minutes=30)
        self.tick(t0)
        self.tick(t0 + timedelta(seconds=300))
        self.assertEqual(len(self.started), 1)
        self.finish(RUN, "done")
        self.tick(t0 + timedelta(seconds=330))
        self.assertEqual([s["trigger"] for s in self.started], ["scheduled", "retry"])

    def test_a_refused_retry_is_alerted_and_not_tried_again(self):
        first = self.fire()
        self.finish(first, "failed")
        self.refuse = CAP_MSG
        t0 = TUE_SLOT + timedelta(minutes=30)
        for k in range(4):
            self.tick(t0 + timedelta(seconds=130 * k))
        self.assertEqual(len(self.started), 1)
        self.assertEqual(self.sched()["history"][-1]["status"], "refused: " + CAP_MSG)
        texts = self.alerts()
        self.assertEqual(texts.count(f"Morning pipeline sweep could not be retried after run {first} failed: {CAP_MSG}"), 1)
        self.assertEqual(len(texts), 2)  # that one, and the run's own failure

    def test_retry_delay_and_max_attempts_come_from_config(self):
        self.config["team"].update(retry_delay_seconds=0, max_attempts=3)
        first = self.fire()
        self.finish(first, "failed")
        self.tick(TUE_SLOT + timedelta(minutes=30))
        self.finish(self.started[-1]["id"], "failed")
        self.tick(TUE_SLOT + timedelta(minutes=31))
        self.finish(self.started[-1]["id"], "failed")
        self.tick(TUE_SLOT + timedelta(minutes=32))
        self.assertEqual([s["trigger"] for s in self.started], ["scheduled", "retry", "retry"])
        self.assertIn(f"Morning pipeline sweep failed 3 times (failed). A person needs to look at run "
                      f"{self.started[-1]['id']}.", self.alerts())


class FailureAlertTest(SchedBase):
    def setUp(self):
        super().setUp()
        self.config["team"]["schedules"] = []

    def test_a_failed_manual_run_raises_one_alert(self):
        self.write_state()
        self.make_run(RUN, status="failed", team={"budget_usd": 2.0, "db": self.db, "job": "briefing", "trigger": "manual"})
        self.make_run(RUN2, kind=None, status="failed")  # a plan run is not the team's business
        self.tick(MON_SLOT)
        self.tick(MON_SLOT + timedelta(seconds=30))
        self.assertEqual(self.alerts(), [f"Bot team run {RUN} (daily briefing, manual) failed."])
        self.assertEqual(self.state()["alerted_runs"], [RUN])
        self.toast.assert_called_once()
        title, body, url = self.toast.call_args[0]
        self.assertEqual((title, body), ("Bot team alert", f"Bot team run {RUN} (daily briefing, manual) failed."))
        self.assertTrue(url.endswith("/#team"))

    def test_a_run_pump_already_toasted_is_alerted_but_not_toasted_again(self):
        self.write_state()
        self.make_run(RUN, status="failed", finished="2026-12-14T00:00:00Z")
        self.make_run(RUN2, status="interrupted", finished="2026-12-14T00:00:00Z", ended_reason="cut off")
        self.tick(MON_SLOT)
        self.assertEqual(len(self.alerts()), 2)
        self.toast.assert_not_called()

    def test_a_new_state_file_does_not_alert_old_failures(self):
        self.make_run(RUN, status="failed")
        self.make_run(RUN2, status="executing")  # interrupted by a dashboard restart long ago
        self.tick(MON_SLOT)
        self.assertEqual(self.alerts(), [])
        self.make_run(RUN3, status="failed")
        self.tick(MON_SLOT + timedelta(seconds=30))
        self.assertEqual(self.alerts(), [f"Bot team run {RUN3} (morning sweep) failed."])

    def test_a_run_that_fails_again_after_a_continue_alerts_again(self):
        self.write_state()
        self.make_run(RUN, status="failed")
        self.tick(MON_SLOT)
        self.make_run(RUN, status="executing")
        ui_server.PROCS[RUN] = object()
        self.tick(MON_SLOT + timedelta(seconds=30))
        self.finish(RUN, "failed")
        self.tick(MON_SLOT + timedelta(seconds=60))
        self.assertEqual(len(self.alerts()), 2)

    def test_toasts_follow_the_notifications_setting_and_never_raise(self):
        self.write_state()
        self.config["notifications"] = False
        self.make_run(RUN, status="failed")
        self.tick(MON_SLOT)
        self.toast.assert_not_called()
        self.config["notifications"] = True
        self.toast.side_effect = OSError("no toasts here")
        self.make_run(RUN2, status="failed")
        self.tick(MON_SLOT + timedelta(seconds=30))
        self.assertEqual(self.toast.call_count, 1)
        self.assertEqual(len(self.alerts()), 2)  # both recorded


class StateFileTest(SchedBase):
    def test_state_lives_beside_the_team_database(self):
        self.assertEqual(self.path(), os.path.join(os.path.dirname(self.db), "schedule_state.json"))
        self.tick(MON_SLOT)
        self.assertTrue(os.path.isfile(self.path()))
        self.assertEqual(os.listdir(os.path.dirname(self.path())), ["schedule_state.json"])  # no temp file left
        self.assertFalse(os.path.exists(os.path.join(dash.REPO, "schedule_state.json")))

    def test_a_corrupt_state_file_starts_fresh_with_one_alert(self):
        for junk in ("{not json", "[1, 2]", '{"schedules": [], "alerts": []}', '{"alerts": 5}'):
            with self.subTest(junk=junk):
                os.makedirs(os.path.dirname(self.path()), exist_ok=True)
                with open(self.path(), "w", encoding="utf-8") as f:
                    f.write(junk)
                self.tick(TUE_SLOT + timedelta(minutes=5))
                self.tick(TUE_SLOT + timedelta(minutes=5, seconds=30))
                self.assertEqual(self.started, [])  # a fresh state never fires a past slot
                (alert,) = self.state()["alerts"]
                self.assertIn("could not be read", alert["text"])
                self.assertEqual(alert["level"], "error")
                with open(self.path() + ".corrupt", encoding="utf-8") as f:
                    self.assertEqual(f.read(), junk)  # kept for a person to look at

    def test_the_dashboard_view_also_resets_a_corrupt_file(self):
        os.makedirs(os.path.dirname(self.path()), exist_ok=True)
        with open(self.path(), "w", encoding="utf-8") as f:
            f.write("{oops")
        (alert,) = ui_server.team_state()["alerts"]
        self.assertIn("could not be read", alert["text"])
        self.assertEqual(len(ui_server.team_state()["alerts"]), 1)

    def test_history_and_alerts_are_capped(self):
        hist = [{"slot": None, "run_id": None, "trigger": "scheduled", "status": "missed", "at": "x", "note": str(i)}
                for i in range(30)]
        alerts = [{"id": i, "ts": "t", "level": "info", "text": str(i), "acked": False} for i in range(1, 61)]
        self.write_state({"morning-sweep": {"history": hist}}, alerts)
        state = self.state()
        self.assertEqual([h["note"] for h in state["schedules"]["morning-sweep"]["history"]], [str(i) for i in range(10, 30)])
        self.assertEqual([a["id"] for a in state["alerts"]], list(range(11, 61)))
        alert = ui_server._add_alert(state, MON_SLOT, "info", "next")
        self.assertEqual((alert["id"], len(state["alerts"]), state["alerts"][0]["id"]), (61, 50, 12))

    def test_enable_sets_the_last_slot_so_a_past_slot_never_fires(self):
        self.config["team"]["schedules"] = [dict(SWEEP, enabled=False)]
        self.write_state({"morning-sweep": {"last_slot": utc_iso(bris(10, 8, 30))}})  # long ago
        out = ui_server.team_schedule_set({"id": "morning-sweep", "enabled": True}, now=bris(14, 10, 0))
        self.assertTrue(out["schedules"][0]["enabled"])
        st = self.sched()
        self.assertEqual((st["enabled"], st["last_slot"]), (True, utc_iso(MON_SLOT)))
        self.tick(bris(14, 10, 0, 30))
        self.assertEqual(self.started, [])
        self.tick(TUE_SLOT + timedelta(minutes=1))
        self.assertEqual([s["trigger"] for s in self.started], ["scheduled"])
        ui_server.team_schedule_set({"id": "morning-sweep", "enabled": False}, now=bris(15, 10, 0))
        self.tick(bris(16, 8, 31))
        self.assertEqual(len(self.started), 1)
        self.assertFalse(self.sched()["enabled"])

    def test_schedule_set_validates(self):
        with self.assertRaises(KeyError):
            ui_server.team_schedule_set({"id": "nope", "enabled": True})
        for body in ({"id": "morning-sweep", "enabled": "yes"}, {"enabled": True}, {"id": 5, "enabled": True}):
            with self.assertRaises(ValueError, msg=body):
                ui_server.team_schedule_set(body)
        self.assertFalse(os.path.exists(self.path()))

    def test_schedule_view_labels(self):
        cfg = ui_server.team_config()
        state = self.state() if os.path.exists(self.path()) else ui_server.load_schedule_state(self.path())[0]
        now = bris(14, 10, 0)
        (view,) = ui_server.team_schedules_view(cfg, state, {}, now, local_tz=ZoneInfo("Asia/Manila"))
        self.assertEqual((view["next_due"], view["next_due_label"]), ("2026-12-15T06:30:00+08:00",
                                                                     "Tue 08:30 Brisbane (06:30 your time)"))
        (view,) = ui_server.team_schedules_view(cfg, state, {}, now, local_tz=BRIS)
        self.assertEqual(view["next_due_label"], "Tue 08:30 Brisbane")
        (view,) = ui_server.team_schedules_view(cfg, state, {}, now, local_tz=ZoneInfo("America/New_York"))
        self.assertEqual(view["next_due_label"], "Tue 08:30 Brisbane (Mon 17:30 your time)")
        self.assertEqual((view["last"], view["history"], view["enabled"]), (None, [], True))

    def test_schedule_view_shows_the_live_status_newest_first(self):
        self.write_state({"morning-sweep": {"last_slot": utc_iso(MON_SLOT)}})
        self.tick(TUE_SLOT + timedelta(minutes=5))
        rid = self.started[0]["id"]
        self.finish(rid, "failed")
        self.tick(TUE_SLOT + timedelta(minutes=6))
        self.tick(TUE_SLOT + timedelta(minutes=9))
        runs = {m["id"]: m for m in ui_server.team_runs()}
        (view,) = ui_server.team_schedules_view(ui_server.team_config(), self.state(), runs, TUE_SLOT)
        self.assertEqual([(h["trigger"], h["status"]) for h in view["history"]], [("retry", "executing"), ("scheduled", "failed")])
        self.assertEqual({k: view["last"][k] for k in ("run_id", "trigger", "status")},
                         {"run_id": self.started[1]["id"], "trigger": "retry", "status": "executing"})


class Stop(Exception):
    pass


class LoopTest(Quiet):
    def lock(self):
        held = ui_server.acquire_scheduler_lock(ui_server.scheduler_lock_path())
        self.assertIsNotNone(held)
        return held

    def test_the_loop_survives_a_failing_tick(self):
        with patch.object(ui_server, "scheduler_tick", side_effect=[RuntimeError("boom"), None]) as tick, \
                patch.object(ui_server.time, "sleep", side_effect=[None, Stop()]) as sleep, \
                self.assertLogs("cco.ui", "ERROR"):
            with self.assertRaises(Stop):
                ui_server.scheduler_loop()
        self.assertEqual(tick.call_count, 2)
        sleep.assert_called_with(30)
        ui_server.release_scheduler_lock(self.lock())  # the loop let go of its lock when it ended

    def test_the_lock_sits_beside_the_state_file(self):
        self.assertEqual(ui_server.scheduler_lock_path(), os.path.join(os.path.dirname(self.db), "scheduler.lock"))

    def test_only_one_holder_of_the_scheduler_lock(self):
        path = ui_server.scheduler_lock_path()
        first = self.lock()
        try:
            self.assertIsNone(ui_server.acquire_scheduler_lock(path))  # a second handle, as another dashboard would have
        finally:
            ui_server.release_scheduler_lock(first)
        ui_server.release_scheduler_lock(self.lock())

    def test_without_the_lock_the_loop_never_ticks_and_says_so_once(self):
        other = self.lock()  # another dashboard runs the schedules
        self.addCleanup(ui_server.release_scheduler_lock, other)
        with patch.object(ui_server, "scheduler_tick") as tick, \
                patch.object(ui_server.time, "sleep", side_effect=[None, None, Stop()]), \
                self.assertLogs("cco.ui", "WARNING") as logs:
            with self.assertRaises(Stop):
                ui_server.scheduler_loop()
        tick.assert_not_called()
        self.assertEqual(len(logs.output), 1)

    def test_the_loop_takes_over_when_the_other_dashboard_stops(self):
        other, naps = self.lock(), []

        def sleep(_):
            naps.append(1)
            if len(naps) == 1:
                ui_server.release_scheduler_lock(other)
            if len(naps) == 3:
                raise Stop()
        with patch.object(ui_server, "scheduler_tick") as tick, patch.object(ui_server.time, "sleep", sleep), \
                self.assertLogs("cco.ui", "WARNING"):
            with self.assertRaises(Stop):
                ui_server.scheduler_loop()
        self.assertEqual(tick.call_count, 2)
        ui_server.release_scheduler_lock(self.lock())

    def test_serve_starts_the_scheduler_only_when_it_is_on(self):
        class FakeServer:
            def __init__(self, *a):
                pass

            def serve_forever(self):
                pass
        for on in (True, False):
            self.config = {"team": {"scheduler": on}}
            targets = []

            class FakeThread:
                def __init__(self, target=None, daemon=None, **kw):
                    targets.append(target)

                def start(self):
                    pass
            with patch.object(ui_server.threading, "Thread", FakeThread), patch.object(ui_server, "Server", FakeServer), \
                    patch.object(ui_server, "already_running", return_value=False), \
                    patch.object(ui_server, "PORT", ui_server.PORT), contextlib.redirect_stdout(io.StringIO()):
                ui_server.serve(port=0, open_browser=False)
            self.assertIn(ui_server.queue_loop, targets)
            self.assertEqual(ui_server.scheduler_loop in targets, on)

    def test_importing_does_not_start_the_scheduler(self):
        self.assertFalse([t for t in threading.enumerate() if "scheduler_loop" in t.name])


if __name__ == "__main__":
    unittest.main()
