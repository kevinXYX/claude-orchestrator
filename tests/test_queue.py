import base64
import os
import sys
import tempfile
import unittest
from unittest.mock import patch

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, REPO)
import cco  # noqa: E402
import task_queue  # noqa: E402
import ui_server  # noqa: E402


class QueueBase(unittest.TestCase):
    def setUp(self):
        self.qtmp = tempfile.TemporaryDirectory()
        self.old_qfile, self.old_qdir = task_queue.QUEUE_FILE, task_queue.QUEUE_DIR
        task_queue.QUEUE_FILE = os.path.join(self.qtmp.name, "queue.json")
        task_queue.QUEUE_DIR = os.path.join(self.qtmp.name, "queue")
        self.runs_dir = tempfile.TemporaryDirectory()
        self.old_runs = ui_server.RUNS
        ui_server.RUNS = self.runs_dir.name
        self.orch_dir = tempfile.TemporaryDirectory()
        self.old_orch = cco.ORCH
        cco.ORCH = self.orch_dir.name
        self.old_procs = dict(ui_server.PROCS)
        ui_server.PROCS.clear()
        self.project = tempfile.TemporaryDirectory()

    def tearDown(self):
        task_queue.QUEUE_FILE, task_queue.QUEUE_DIR = self.old_qfile, self.old_qdir
        ui_server.RUNS = self.old_runs
        cco.ORCH = self.old_orch
        ui_server.PROCS.clear()
        ui_server.PROCS.update(self.old_procs)
        self.qtmp.cleanup()
        self.runs_dir.cleanup()
        self.orch_dir.cleanup()
        self.project.cleanup()

    def make_run(self, run_id, project_path, status, live=False):
        os.makedirs(os.path.join(self.runs_dir.name, run_id))
        meta = {"id": run_id, "project_path": project_path, "task": "x", "status": status, "created": "2026-01-01T00:00:00Z"}
        ui_server.save_meta(meta)
        if live:
            ui_server.PROCS[run_id] = object()
        return meta

    def add_item(self, **extra):
        body = {"project_path": self.project.name, "task": "Do it"}
        body.update(extra)
        return task_queue.add(body)


class TaskQueueModuleTest(QueueBase):
    def test_add_validates_project_path_and_task(self):
        with self.assertRaises(ValueError):
            task_queue.add({"project_path": os.path.join(self.project.name, "missing"), "task": "x"})
        with self.assertRaises(ValueError):
            task_queue.add({"project_path": self.project.name, "task": "   "})

    def test_add_returns_item_and_persists_it(self):
        item = self.add_item()
        self.assertEqual(item["status"], "queued")
        self.assertIsNone(item["error"])
        self.assertEqual(len(item["id"]), 12)
        self.assertEqual(task_queue.items(), [item])
        self.assertEqual(task_queue.items(self.project.name), [item])
        self.assertEqual(task_queue.items(os.path.join(self.project.name, "nope")), [])

    def test_remove_unknown_raises_keyerror(self):
        with self.assertRaises(KeyError):
            task_queue.remove("nope")

    def test_remove_deletes_item_and_its_dir(self):
        item = self.add_item()
        d = os.path.join(task_queue.QUEUE_DIR, item["id"])
        os.makedirs(d)
        task_queue.remove(item["id"])
        self.assertEqual(task_queue.items(), [])
        self.assertFalse(os.path.isdir(d))

    def test_move_first_by_minus_one_is_unchanged_by_one_swaps(self):
        a = self.add_item(task="A")
        b = self.add_item(task="B")
        task_queue.move(a["id"], -1)
        self.assertEqual([it["id"] for it in task_queue.items()], [a["id"], b["id"]])
        task_queue.move(a["id"], 1)
        self.assertEqual([it["id"] for it in task_queue.items()], [b["id"], a["id"]])

    def test_move_unknown_raises_keyerror(self):
        with self.assertRaises(KeyError):
            task_queue.move("nope", 1)

    def test_move_swaps_with_the_nearest_item_of_the_same_project_only(self):
        a1 = self.add_item(task="A1")
        other = tempfile.TemporaryDirectory()
        self.addCleanup(other.cleanup)
        b1 = task_queue.add({"project_path": other.name, "task": "B1"})
        a2 = self.add_item(task="A2")
        # order so far: A1, B1, A2 - moving A2 up should jump straight to A1, leaving B1 where it is
        task_queue.move(a2["id"], -1)
        self.assertEqual([it["id"] for it in task_queue.items()], [a2["id"], b1["id"], a1["id"]])
        # A2 is now the first item of its own project: moving it up again is a no-op
        task_queue.move(a2["id"], -1)
        self.assertEqual([it["id"] for it in task_queue.items()], [a2["id"], b1["id"], a1["id"]])

    def test_move_rejects_a_step_other_than_minus_one_or_one(self):
        a = self.add_item(task="A")
        with self.assertRaises(ValueError):
            task_queue.move(a["id"], "1")
        with self.assertRaises(ValueError):
            task_queue.move(a["id"], 2)


class UnreadableQueueTest(QueueBase):
    def test_writers_refuse_and_readers_see_empty_when_queue_json_is_corrupt(self):
        with open(task_queue.QUEUE_FILE, "w", encoding="utf-8") as f:
            f.write("{broken")
        self.assertEqual(task_queue.items(), [])
        with self.assertRaises(ValueError):
            task_queue.add({"project_path": self.project.name, "task": "x"})
        with open(task_queue.QUEUE_FILE, encoding="utf-8") as f:
            self.assertEqual(f.read(), "{broken")


class QueueTickTest(QueueBase):
    def test_empty_runs_under_usage_starts_the_item(self):
        self.add_item()
        with patch("ui_server.plan_limits.over", return_value=None), \
             patch("ui_server.start_run", return_value={"id": "r1", "project_path": self.project.name, "task": "Do it"}) as sr, \
             patch("ui_server.notify_run") as nr:
            ui_server.queue_tick()
        sr.assert_called_once()
        nr.assert_called_once_with({"id": "r1", "project_path": self.project.name, "task": "Do it"}, "queued-start")
        self.assertEqual(task_queue.items(), [])

    def test_blocked_by_awaiting_approval_run_in_same_project(self):
        self.add_item()
        self.make_run("aaaaaaaaaaaa", self.project.name, "awaiting-approval")
        with patch("ui_server.plan_limits.over", return_value=None), patch("ui_server.start_run") as sr:
            ui_server.queue_tick()
            sr.assert_not_called()
            state = ui_server.queue_state()
        self.assertEqual(state[0]["waiting"], "Waiting for run aaaaaaaaaaaa (awaiting-approval)")

    def test_blocked_by_queue_max_runs_limit(self):
        self.add_item()
        other = tempfile.TemporaryDirectory()
        self.addCleanup(other.cleanup)
        self.make_run("bbbbbbbbbbbb", other.name, "executing", live=True)
        ui_server.save_settings({"queue_max_runs": 1})
        with patch("ui_server.plan_limits.over", return_value=None), patch("ui_server.start_run") as sr:
            ui_server.queue_tick()
            sr.assert_not_called()
            state = ui_server.queue_state()
        self.assertEqual(state[0]["waiting"], "1 run(s) already running (limit 1)")

    def test_blocked_by_plan_usage(self):
        self.add_item()
        with patch("ui_server.plan_limits.over", return_value=("weekly", 96, None)), patch("ui_server.start_run") as sr:
            ui_server.queue_tick()
            sr.assert_not_called()
            state = ui_server.queue_state()
        self.assertTrue(state[0]["waiting"].startswith("Plan usage is at 96%"))

    def test_second_items_in_same_project_wait_behind_the_first(self):
        self.add_item(task="A1")
        self.add_item(task="A2")
        with patch("ui_server.plan_limits.over", return_value=None), patch("ui_server.start_run") as sr:
            sr.return_value = {"id": "r1", "project_path": self.project.name, "task": "A1"}
            with patch("ui_server.notify_run"):
                ui_server.queue_tick()
        remaining = task_queue.items()
        self.assertEqual(len(remaining), 1)
        self.assertEqual(remaining[0]["task"], "A2")

    def test_behind_an_earlier_task_reason(self):
        self.add_item(task="A1")
        self.add_item(task="A2")
        with patch("ui_server.plan_limits.over", return_value=None):
            state = ui_server.queue_state()
        self.assertEqual(state[0]["waiting"], "")
        self.assertEqual(state[1]["waiting"], "Behind an earlier task for this project")

    def test_a_second_eligible_item_shows_starts_right_after(self):
        self.add_item(task="A1")
        other = tempfile.TemporaryDirectory()
        self.addCleanup(other.cleanup)
        task_queue.add({"project_path": other.name, "task": "B1"})
        ui_server.save_settings({"queue_max_runs": 2})
        with patch("ui_server.plan_limits.over", return_value=None):
            state = ui_server.queue_state()
        self.assertEqual(state[0]["waiting"], "")
        self.assertEqual(state[1]["waiting"], "Starts after the next one")

    def test_other_projects_item_starts_while_first_project_is_busy(self):
        a1 = self.add_item(task="A1")
        a2 = self.add_item(task="A2")
        other = tempfile.TemporaryDirectory()
        self.addCleanup(other.cleanup)
        task_queue.add({"project_path": other.name, "task": "B"})
        self.make_run("cccccccccccc", self.project.name, "executing", live=True)
        ui_server.save_settings({"queue_max_runs": 2})
        with patch("ui_server.plan_limits.over", return_value=None), \
             patch("ui_server.start_run", return_value={"id": "r2", "project_path": other.name, "task": "B"}) as sr, \
             patch("ui_server.notify_run"):
            ui_server.queue_tick()
        sr.assert_called_once()
        self.assertEqual(sr.call_args[0][0]["project_path"], other.name)
        remaining = {it["id"] for it in task_queue.items()}
        self.assertEqual(remaining, {a1["id"], a2["id"]})

    def test_start_run_failure_marks_item_failed_and_is_skipped_next_tick(self):
        self.add_item()
        with patch("ui_server.plan_limits.over", return_value=None), \
             patch("ui_server.start_run", side_effect=ValueError("bad")), \
             patch("ui_server.notify_run") as nr:
            ui_server.queue_tick()
        items = task_queue.items()
        self.assertEqual(items[0]["status"], "failed")
        self.assertEqual(items[0]["error"], "bad")
        self.assertEqual(nr.call_args[0][1], "queued-failed")
        self.assertEqual(nr.call_args[0][0]["error"], "bad")
        with patch("ui_server.plan_limits.over", return_value=None), patch("ui_server.start_run") as sr:
            ui_server.queue_tick()
            sr.assert_not_called()
            state = ui_server.queue_state()
        self.assertEqual(state[0]["waiting"], "bad")

    def test_item_removed_mid_start_is_skipped_silently(self):
        item = self.add_item()
        task_queue.remove(item["id"])  # a concurrent removal between the scan and the start
        with patch("ui_server.start_run") as sr, patch("ui_server.notify_run") as nr:
            ui_server.start_queued_item(item)
        sr.assert_not_called()
        nr.assert_not_called()

    def test_image_round_trip_through_the_queue(self):
        png = b"\x89PNG\r\n\x1a\n" + b"\x00" * 32
        data_url = "data:image/png;base64," + base64.b64encode(png).decode()
        item = self.add_item(images=[{"name": "shot.png", "data": data_url}])
        self.assertEqual(len(item["attachments"]), 1)
        qdir = os.path.join(task_queue.QUEUE_DIR, item["id"])
        self.assertTrue(os.path.isdir(qdir))
        with patch("ui_server.plan_limits.over", return_value=None), patch("ui_server.launch") as launch, \
             patch("ui_server.notify_run"):
            ui_server.queue_tick()
        launch.assert_called_once()
        meta = launch.call_args[0][0]
        attach_dir = os.path.join(ui_server.RUNS, meta["id"], "attachments")
        self.assertEqual(os.listdir(attach_dir), ["1-shot.png"])  # not "1-1-shot.png"
        self.assertEqual(task_queue.items(), [])
        self.assertFalse(os.path.isdir(qdir))


class QueueEndpointsAndProjectViewsTest(QueueBase):
    def test_queue_add_remove_move_endpoints(self):
        item = ui_server.queue_add({"project_path": self.project.name, "task": "Do it"})
        self.assertEqual(item["status"], "queued")
        with self.assertRaises(KeyError):
            ui_server.queue_remove({"id": "nope"})
        ui_server.queue_remove({"id": item["id"]})
        self.assertEqual(task_queue.items(), [])

    def test_queue_counts_groups_by_project(self):
        self.add_item()
        self.add_item(task="second")
        other = tempfile.TemporaryDirectory()
        self.addCleanup(other.cleanup)
        task_queue.add({"project_path": other.name, "task": "third"})
        counts = ui_server.queue_counts()
        self.assertEqual(counts[ui_server.norm(self.project.name)], 2)
        self.assertEqual(counts[ui_server.norm(other.name)], 1)

    def test_list_projects_reports_queue_count(self):
        self.add_item()
        self.add_item(task="second")
        other = tempfile.TemporaryDirectory()
        self.addCleanup(other.cleanup)
        with patch("ui_server.plan_limits.over", return_value=None), \
             patch("ui_server.repo_folders", return_value=[self.project.name, other.name]):
            projects = ui_server.list_projects()["projects"]
        by_path = {ui_server.norm(p["path"]): p["queue_count"] for p in projects if p["name"].startswith("repo:")}
        self.assertEqual(by_path[ui_server.norm(self.project.name)], 2)
        self.assertEqual(by_path[ui_server.norm(other.name)], 0)

    def test_project_detail_includes_queue_for_its_project(self):
        self.add_item()
        with patch("ui_server.plan_limits.over", return_value=None), \
             patch("ui_server.repo_folders", return_value=[self.project.name]):
            detail = ui_server.project_detail("repo:" + self.project.name)
        self.assertEqual(len(detail["queue"]), 1)
        self.assertEqual(detail["queue"][0]["waiting"], "")

    def test_stop_run_without_live_process_marks_stopped(self):
        meta = self.make_run("dddddddddddd", self.project.name, "interrupted")
        out = ui_server.stop_run({"id": "dddddddddddd"})
        self.assertEqual(out["status"], "stopped")
        self.assertEqual(ui_server.load_meta("dddddddddddd")["status"], "stopped")

    def test_stop_run_missing_id_raises(self):
        with self.assertRaises(ValueError):
            ui_server.stop_run({"id": "ffffffffffff"})


if __name__ == "__main__":
    unittest.main()
