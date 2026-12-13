import base64
import json
import os
import subprocess
import sys
import tempfile
import unittest

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, REPO)
import ui_server  # noqa: E402

PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 64
SID = "8706ada0-1f34-4ade-b9fa-57a4d1d6f6a2"


def data_url(raw, mime="image/png"):
    return f"data:{mime};base64," + base64.b64encode(raw).decode()


class PauseGateTest(unittest.TestCase):
    def run_gate(self, home, payload):
        env = dict(os.environ, CCO_HOME=home)
        p = subprocess.run([sys.executable, os.path.join(REPO, "hooks", "pause_gate.py")], input=payload.encode(),
                           capture_output=True, env=env, timeout=30)
        return p.returncode, p.stderr.decode()

    def test_blocks_only_paused_sessions(self):
        with tempfile.TemporaryDirectory() as home:
            payload = json.dumps({"session_id": SID, "tool_name": "Agent"})
            self.assertEqual(self.run_gate(home, payload)[0], 0)
            os.makedirs(os.path.join(home, "pause"))
            open(os.path.join(home, "pause", SID), "w").close()
            code, err = self.run_gate(home, payload)
            self.assertEqual(code, 2)
            self.assertIn("Paused by the user", err)
            self.assertEqual(self.run_gate(home, json.dumps({"session_id": "../../etc"}))[0], 0)
            self.assertEqual(self.run_gate(home, "not json")[0], 0)


class ImagesTest(unittest.TestCase):
    def test_accepts_real_images_and_rejects_others(self):
        jpg = b"\xff\xd8\xff\xe0" + b"\x00" * 32
        out = ui_server.decode_images([{"name": "mock up.png", "data": data_url(PNG)}, {"name": "x.jpg", "data": data_url(jpg, "image/jpeg")}])
        self.assertEqual([(s, e) for s, e, _ in out], [("mock-up", ".png"), ("x", ".jpg")])
        with self.assertRaisesRegex(ValueError, "isn't a PNG"):
            ui_server.decode_images([{"name": "evil.png", "data": data_url(b"MZ\x90\x00 not an image")}])
        with self.assertRaisesRegex(ValueError, "couldn't be read"):
            ui_server.decode_images([{"name": "bad", "data": "data:image/png;base64,@@@"}])
        with self.assertRaisesRegex(ValueError, "at most"):
            ui_server.decode_images([{"name": "a", "data": data_url(PNG)}] * 11)

    def test_saved_images_reach_the_prompt_and_command(self):
        with tempfile.TemporaryDirectory() as runs:
            old = ui_server.RUNS
            ui_server.RUNS = runs
            try:
                os.makedirs(os.path.join(runs, "abcdef123456"))
                paths = ui_server.write_images("abcdef123456", ui_server.decode_images([{"name": "shot.png", "data": data_url(PNG)}]))
                self.assertTrue(paths[0].endswith(os.path.join("attachments", "1-shot.png")))
                prompt = ui_server.with_images("Fix the header.", paths)
                self.assertIn(paths[0], prompt)
                self.assertIn("Read tool", prompt)
                meta = {"id": "abcdef123456", "permission_mode": "auto", "planner": {"model": "opus", "effort": "high"}}
                cmd = ui_server.build_cmd(meta, prompt, resume=SID)
                self.assertEqual(cmd[cmd.index("--add-dir") + 1], os.path.dirname(paths[0]))
                self.assertEqual(cmd[cmd.index("--model") + 1], "opus")
                self.assertEqual(cmd[cmd.index("--effort") + 1], "high")
                self.assertEqual(cmd[-2:], ["--resume", SID])
            finally:
                ui_server.RUNS = old


class ActivityTest(unittest.TestCase):
    def test_tracks_edits_tokens_and_failures(self):
        edit = {"type": "tool_use", "id": "toolu_1", "name": "Edit",
                "input": {"file_path": "C:/p/stats.py", "old_string": "a = 1\n", "new_string": "a = 2\n"}}
        usage = {"input_tokens": 10, "cache_read_input_tokens": 1000, "output_tokens": 50,
                 "cache_creation_input_tokens": 200, "cache_creation": {"ephemeral_5m_input_tokens": 200, "ephemeral_1h_input_tokens": 0}}
        lines = [
            {"type": "assistant", "timestamp": "2026-10-05T05:00:00.000Z",
             "message": {"id": "m1", "model": "claude-sonnet-5", "usage": usage, "content": [edit]}},
            {"type": "user", "timestamp": "2026-10-05T05:00:01.000Z",
             "message": {"content": [{"type": "tool_result", "tool_use_id": "toolu_1", "is_error": True, "content": "old_string not found"}]}},
        ]
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "agent-a1.jsonl")
            with open(path, "w", encoding="utf-8") as f:
                f.write("\n".join(json.dumps(x) for x in lines) + "\n")
            st = ui_server.update_track(path, "a1")
            ev = st["events"][0]
            self.assertEqual((ev["kind"], ev["file"], ev["diff"][0]["new"]), ("edit", "C:/p/stats.py", "a = 2\n"))
            self.assertIn("not found", ev["error"])
            self.assertEqual(st["tok"], {"in": 10, "write5m": 200, "write1h": 0, "read": 1000, "out": 50})
            self.assertAlmostEqual(st["cost"], (10 * 2 + 200 * 2.5 + 1000 * 0.2 + 50 * 10) / 1e6)
            with open(path, "a", encoding="utf-8") as f:  # only new bytes are parsed on the next poll
                f.write(json.dumps({"type": "assistant", "timestamp": "2026-10-05T05:01:00.000Z",
                                    "message": {"id": "m2", "model": "claude-sonnet-5", "stop_reason": "end_turn",
                                                "content": [{"type": "text", "text": "done"}]}}) + "\n")
            st = ui_server.update_track(path, "a1")
            self.assertEqual(len(st["events"]), 2)
            self.assertTrue(st["finished"])


class CutOffTest(unittest.TestCase):
    def test_only_this_launchs_stderr_counts(self):
        old = ui_server.RUNS
        with tempfile.TemporaryDirectory() as runs:
            ui_server.RUNS = runs
            try:
                rid = "abcdef123456"
                os.makedirs(os.path.join(runs, rid))
                with open(os.path.join(runs, rid, "stderr.log"), "wb") as f:
                    f.write(b"Background tasks still running after 600s; terminating.\n")
                start = os.path.getsize(os.path.join(runs, rid, "stderr.log"))
                self.assertTrue(ui_server.cut_off(rid, 0))
                self.assertFalse(ui_server.cut_off(rid, start))
                self.assertFalse(ui_server.cut_off("0123456789ab", 0))
            finally:
                ui_server.RUNS = old


if __name__ == "__main__":
    unittest.main()
