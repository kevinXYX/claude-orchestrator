import base64
import io
import json
import os
import re
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import ANY, patch

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, REPO)
import cco  # noqa: E402
import notify  # noqa: E402
import ui_server  # noqa: E402


def decoded_script(cmd):
    encoded = cmd[cmd.index("-EncodedCommand") + 1]
    return base64.b64decode(encoded).decode("utf-16-le")


def decoded_xml(cmd):
    """The toast XML travels inside the script only as a base64 blob; pull it back out for assertions."""
    script = decoded_script(cmd)
    m = re.search(r"FromBase64String\('([A-Za-z0-9+/=]+)'\)", script)
    return base64.b64decode(m.group(1)).decode("utf-8")


class ToastTest(unittest.TestCase):
    def setUp(self):
        self.old_notify = os.environ.pop("CCO_NOTIFY", None)

    def tearDown(self):
        if self.old_notify is not None:
            os.environ["CCO_NOTIFY"] = self.old_notify

    def test_escapes_xml_and_launches_detached_powershell(self):
        with patch("notify.subprocess.Popen") as popen:
            self.assertTrue(notify.toast("a&b", "<x>"))
        popen.assert_called_once()
        args, kwargs = popen.call_args
        cmd = args[0]
        self.assertEqual(cmd[0], "powershell.exe")
        self.assertEqual(cmd[1:4], ["-NoProfile", "-NonInteractive", "-EncodedCommand"])
        self.assertEqual(kwargs["creationflags"], subprocess.CREATE_NO_WINDOW)
        self.assertEqual(kwargs["stdout"], subprocess.DEVNULL)
        self.assertEqual(kwargs["stderr"], subprocess.DEVNULL)
        xml = decoded_xml(cmd)
        self.assertIn("a&amp;b", xml)
        self.assertIn("&lt;x&gt;", xml)

    def test_off_switch_returns_false_without_launching(self):
        os.environ["CCO_NOTIFY"] = "off"
        with patch("notify.subprocess.Popen") as popen:
            self.assertFalse(notify.toast("t", "b"))
        popen.assert_not_called()

    def test_popen_failure_is_swallowed(self):
        with patch("notify.subprocess.Popen", side_effect=OSError("no toast service")):
            self.assertFalse(notify.toast("t", "b"))

    def test_non_windows_is_a_noop(self):
        with patch("notify.os.name", "posix"), patch("notify.subprocess.Popen") as popen:
            self.assertFalse(notify.toast("t", "b"))
        popen.assert_not_called()

    def test_url_adds_protocol_activation(self):
        with patch("notify.subprocess.Popen") as popen:
            notify.toast("t", "b", url="http://127.0.0.1:8765/#r=abc")
        xml = decoded_xml(popen.call_args[0][0])
        self.assertIn('activationType="protocol"', xml)
        self.assertIn("http://127.0.0.1:8765/#r=abc", xml)

    def test_titles_and_bodies_are_truncated(self):
        with patch("notify.subprocess.Popen") as popen:
            notify.toast("t" * 200, "b" * 500)
        xml = decoded_xml(popen.call_args[0][0])
        self.assertIn("t" * 80, xml)
        self.assertNotIn("t" * 81, xml)
        self.assertIn("b" * 200, xml)
        self.assertNotIn("b" * 201, xml)

    def test_smart_quotes_and_injection_text_never_appear_raw(self):
        # U+2019 etc. are single-quote delimiters to Windows PowerShell 5.1; a naive quoted literal
        # would let this close the string and run the injected command.
        title = "don’t forget"
        injection = "x’; Write-Output INJECTED; ’y"
        with patch("notify.subprocess.Popen") as popen:
            self.assertTrue(notify.toast(title, injection))
        script = decoded_script(popen.call_args[0][0])
        self.assertNotIn(title, script)
        self.assertNotIn(injection, script)
        self.assertNotIn("INJECTED", script)
        xml = decoded_xml(popen.call_args[0][0])
        self.assertIn(title, xml)
        self.assertIn("INJECTED", xml)  # present, but only as inert XML text content

    def test_control_characters_are_stripped(self):
        with patch("notify.subprocess.Popen") as popen:
            notify.toast("a\x01b\x1fc", "d\x00e")
        xml = decoded_xml(popen.call_args[0][0])
        self.assertIn("<text>abc</text>", xml)
        self.assertIn("<text>de</text>", xml)


class SettingsTest(unittest.TestCase):
    def setUp(self):
        self.orch_dir = tempfile.TemporaryDirectory()
        self.old_orch = cco.ORCH
        cco.ORCH = self.orch_dir.name

    def tearDown(self):
        cco.ORCH = self.old_orch
        self.orch_dir.cleanup()

    def test_defaults_when_nothing_saved(self):
        self.assertEqual(ui_server.settings(), {"notifications": True, "commit_steps": True, "queue_max_runs": 1,
                                                "presentation": False})

    def test_rejects_bad_values(self):
        with self.assertRaises(ValueError):
            ui_server.save_settings({"queue_max_runs": 5})
        with self.assertRaises(ValueError):
            ui_server.save_settings({"notifications": "yes"})
        with self.assertRaises(ValueError):
            ui_server.save_settings({"queue_max_runs": True})

    def test_merges_and_preserves_other_keys(self):
        with open(os.path.join(self.orch_dir.name, "config.json"), "w", encoding="utf-8") as f:
            json.dump({"roles": {"coder": {"model": "opus", "effort": "high"}}}, f)
        out = ui_server.save_settings({"notifications": False})
        self.assertEqual(out, {"notifications": False, "commit_steps": True, "queue_max_runs": 1, "presentation": False})
        with open(os.path.join(self.orch_dir.name, "config.json"), encoding="utf-8") as f:
            cfg = json.load(f)
        self.assertEqual(cfg["roles"]["coder"]["model"], "opus")
        self.assertFalse(cfg["notifications"])
        self.assertEqual(ui_server.settings()["notifications"], False)


class NotifyRunTest(unittest.TestCase):
    def setUp(self):
        self.orch_dir = tempfile.TemporaryDirectory()
        self.old_orch = cco.ORCH
        cco.ORCH = self.orch_dir.name
        self.old_port = ui_server.PORT
        ui_server.PORT = 8765

    def tearDown(self):
        cco.ORCH = self.old_orch
        ui_server.PORT = self.old_port
        self.orch_dir.cleanup()

    def meta(self, **extra):
        m = {"id": "abcdef123456", "project_path": os.path.join("C:", "p", "myproj"), "task": "Fix the login page\nmore"}
        m.update(extra)
        return m

    def test_awaiting_approval_label_and_url(self):
        with patch("ui_server.notify.toast") as toast:
            ui_server.notify_run(self.meta(), "awaiting-approval")
        toast.assert_called_once_with("myproj: Plan ready for approval", "Fix the login page",
                                      f"http://127.0.0.1:{ui_server.PORT}/#r=abcdef123456")

    def test_done_label_includes_cost_when_present(self):
        with patch("ui_server.notify.toast") as toast:
            ui_server.notify_run(self.meta(cost_total=12.3), "done")
        self.assertEqual(toast.call_args[0][0], "myproj: Finished ($12.30)")

    def test_done_label_omits_cost_when_missing(self):
        with patch("ui_server.notify.toast") as toast:
            ui_server.notify_run(self.meta(), "done")
        self.assertEqual(toast.call_args[0][0], "myproj: Finished")

    def test_failed_label(self):
        with patch("ui_server.notify.toast") as toast:
            ui_server.notify_run(self.meta(), "failed")
        self.assertEqual(toast.call_args[0][0], "myproj: Failed")

    def test_paused_label_includes_reason(self):
        with patch("ui_server.notify.toast") as toast:
            ui_server.notify_run(self.meta(paused_reason="weekly limit at 97%"), "paused")
        self.assertEqual(toast.call_args[0][0], "myproj: Paused: weekly limit at 97%")

    def test_queue_events(self):
        with patch("ui_server.notify.toast") as toast:
            ui_server.notify_run(self.meta(), "queued-start")
        self.assertEqual(toast.call_args[0][0], "myproj: Started a queued task")
        with patch("ui_server.notify.toast") as toast:
            ui_server.notify_run(self.meta(error="bad"), "queued-failed")
        self.assertEqual(toast.call_args[0][0], "myproj: Couldn't start a queued task: bad")

    def test_nothing_sent_when_notifications_off(self):
        ui_server.save_settings({"notifications": False})
        with patch("ui_server.notify.toast") as toast:
            ui_server.notify_run(self.meta(), "done")
        toast.assert_not_called()

    def test_never_raises_even_if_toast_blows_up(self):
        with patch("ui_server.notify.toast", side_effect=RuntimeError("boom")):
            ui_server.notify_run(self.meta(), "done")  # must not raise


class FakeProc:
    def __init__(self, lines=(), returncode=0):
        self.stdout = list(lines)
        self.returncode = returncode

    def wait(self):
        pass


class PumpNotifyTest(unittest.TestCase):
    def setUp(self):
        self.runs_dir = tempfile.TemporaryDirectory()
        self.old_runs = ui_server.RUNS
        ui_server.RUNS = self.runs_dir.name

    def tearDown(self):
        ui_server.RUNS = self.old_runs
        self.runs_dir.cleanup()

    def make_run(self, run_id, **extra):
        os.makedirs(os.path.join(self.runs_dir.name, run_id))
        meta = {"id": run_id, "project_path": os.path.join("C:", "p", "proj"), "task": "Do the thing",
                "phase": "plan", "messages": []}
        meta.update(extra)
        ui_server.save_meta(meta)

    def test_plan_phase_finish_notifies_once(self):
        self.make_run("abcdef123456")
        with patch("ui_server.notify_run") as nr:
            ui_server.pump("abcdef123456", FakeProc(), io.BytesIO(), io.BytesIO())
        nr.assert_called_once_with(ANY, "awaiting-approval")

    def test_stopping_run_sends_nothing(self):
        self.make_run("abcdef123457", stopping=True)
        with patch("ui_server.notify_run") as nr:
            ui_server.pump("abcdef123457", FakeProc(), io.BytesIO(), io.BytesIO())
        nr.assert_not_called()

    def test_failed_run_notifies(self):
        self.make_run("abcdef123458", phase="execute")
        with patch("ui_server.notify_run") as nr:
            ui_server.pump("abcdef123458", FakeProc(returncode=1), io.BytesIO(), io.BytesIO())
        nr.assert_called_once_with(ANY, "failed")

    def test_done_run_notifies(self):
        self.make_run("abcdef123459", phase="execute")
        with patch("ui_server.notify_run") as nr:
            ui_server.pump("abcdef123459", FakeProc(), io.BytesIO(), io.BytesIO())
        nr.assert_called_once_with(ANY, "done")

    def test_cut_off_stderr_marks_interrupted_and_notifies(self):
        self.make_run("abcdef12345d", phase="execute")
        with open(os.path.join(self.runs_dir.name, "abcdef12345d", "stderr.log"), "wb") as f:
            f.write(b"Background tasks still running after 600s; terminating.\n")
        with patch("ui_server.notify_run") as nr:
            ui_server.pump("abcdef12345d", FakeProc(), io.BytesIO(), io.BytesIO())
        nr.assert_called_once_with(ANY, "interrupted")
        meta = ui_server.load_meta("abcdef12345d")
        self.assertEqual(meta["status"], "interrupted")
        self.assertIn("Continue", meta["ended_reason"])

    def with_pause_marker(self, sid):
        pause_dir = tempfile.TemporaryDirectory()
        os.makedirs(pause_dir.name, exist_ok=True)
        open(os.path.join(pause_dir.name, sid), "w").close()
        old = ui_server.PAUSE_DIR
        ui_server.PAUSE_DIR = pause_dir.name

        def restore():
            ui_server.PAUSE_DIR = old
            pause_dir.cleanup()
        return restore

    def test_paused_with_reason_notifies(self):
        sid = "8706ada0-1f34-4ade-b9fa-57a4d1d6f6a2"
        restore = self.with_pause_marker(sid)
        try:
            self.make_run("abcdef12345a", phase="execute", session_id=sid, paused_reason="weekly limit at 97%")
            with patch("ui_server.notify_run") as nr:
                ui_server.pump("abcdef12345a", FakeProc(), io.BytesIO(), io.BytesIO())
            nr.assert_called_once_with(ANY, "paused")
        finally:
            restore()

    def test_paused_without_reason_does_not_notify(self):
        sid = "8706ada0-1f34-4ade-b9fa-57a4d1d6f6a2"
        restore = self.with_pause_marker(sid)
        try:
            self.make_run("abcdef12345b", phase="execute", session_id=sid)
            with patch("ui_server.notify_run") as nr:
                ui_server.pump("abcdef12345b", FakeProc(), io.BytesIO(), io.BytesIO())
            nr.assert_not_called()
        finally:
            restore()


if __name__ == "__main__":
    unittest.main()
