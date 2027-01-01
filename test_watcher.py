import ctypes
import json
import runpy
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

w = runpy.run_path(str(Path(__file__).with_name("deepseek_watcher.pyw")))["main"].__globals__
cfg = w["DEFAULT_CONFIG"]
send_toast = w["send_toast"]


def page(items):
    data = [None, None, None, {"initialData": {"active_changes": items}}]
    return 'self.__next_f.push([1,' + json.dumps("1:" + json.dumps(data)) + '])</script>'


class WatcherTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        root = Path(folder.name)
        self.config = root / "config.json"
        self.pages = {
            cfg["sitemap_url"]: "<root><loc>https://example.org/news/a</loc></root>",
            cfg["updates_url"]: "<h3>Old</h3>",
            cfg["status_url"]: page([]),
        }
        self.toast = Mock(return_value=True)
        self.patch = patch.dict(w, CONFIG_PATH=self.config, STATE_PATH=root / "state.json",
                                ICON_PATH=root / "icon.png", create_badge_icon=Mock(),
                                fetch_text=lambda url, timeout: self.pages[url],
                                send_toast=self.toast, logger=Mock())
        self.patch.start()
        self.addCleanup(self.patch.stop)
        self.watcher = w["DeepSeekWatcher"]()
        self.check = self.watcher.check_once
        self.assertFalse(self.check()["errors"])
        self.toast.assert_not_called()

    def test_pending_survives_restart_and_disappearance(self):
        self.pages[cfg["updates_url"]] = "<h3>New</h3>"
        self.pages[cfg["status_url"]] = page([{"id": 1, "status": "investigating"}])
        self.toast.return_value = False
        self.assertEqual(len(self.check()["errors"]), 2)
        state = w["load_state"]()
        self.assertFalse(state["notified_incidents"])
        self.assertEqual(len(state["pending_events"]), 1)
        self.pages[cfg["status_url"]] = page([])
        self.toast.return_value = True
        restarted = w["DeepSeekWatcher"]()
        self.assertFalse(restarted.check_once()["errors"])
        restarted.check_once()
        self.assertEqual(self.toast.call_count, 4)
        self.assertIn("1", w["load_state"]()["notified_incidents"])

    def test_bad_summary_preserves_degradation(self):
        self.pages[cfg["status_url"]] = page([{"name": "API", "status": "down"}])
        self.check()
        for bad in (None, {}, "", [None], [{}], [{"id": 1, "status": 0}]):
            with self.subTest(bad=bad):
                self.pages[cfg["status_url"]] = page(bad)
                self.assertEqual(self.check()["service_status"], "检查失败")
                self.assertTrue(self.watcher.service_degraded)

    def test_failure_notification_retries(self):
        self.config.write_text('{"alert_after_consecutive_failures":1}')
        self.pages[cfg["status_url"]] = page(None)
        self.toast.side_effect = [False, True, False, True]
        self.check()
        self.assertFalse(self.watcher.failure_alert_sent)
        self.check()
        self.check()
        self.assertEqual(self.toast.call_count, 2)
        self.pages[cfg["status_url"]] = page([])
        self.check()
        self.check()
        self.assertFalse(w["load_state"]()["failure_alert_sent"])

    def test_title_retry_and_filter(self):
        self.config.write_text(json.dumps({"keyword_filter": [" V5 ", "", 5], "update_title": "自定义"}))
        url = "https://example.org/news/b"
        self.pages[cfg["sitemap_url"]] = f"<root><loc>{url}</loc></root>"
        self.pages[url] = ""
        self.assertTrue(self.check()["errors"])
        self.assertNotIn(url, w["load_state"]()["news_urls"])
        self.pages[url] = "<h1>DeepSeek v5</h1>"
        self.check()
        self.check()
        self.toast.assert_called_once()
        self.assertEqual(self.toast.call_args.kwargs["title"], "自定义")

    def test_config(self):
        for key in cfg:
            for bad in (None, {}, 1.2, " ", False if key != "notify_on_startup" else "false"):
                self.config.write_text(json.dumps({key: bad}))
                self.assertEqual(w["load_config"]()[key], cfg[key])
        self.config.write_text('{"request_timeout_seconds":-1,"status_url":"https://["}')
        self.assertEqual(w["load_config"]()["request_timeout_seconds"], 5)
        self.assertEqual(w["load_config"]()["status_url"], cfg["status_url"])

    def test_parallel_unchanged(self):
        barrier = threading.Barrier(3, timeout=3)

        def fetch(url, timeout):
            barrier.wait()
            return self.pages[url]

        with patch.dict(w, fetch_text=fetch, save_state=Mock()):
            self.assertFalse(self.check()["errors"])
            w["save_state"].assert_not_called()

    def test_write_retry(self):
        self.pages[cfg["updates_url"]] = "<h3>New</h3>"
        with patch.dict(w, save_state=Mock(side_effect=OSError("full"))):
            self.assertTrue(self.check()["errors"])
        self.assertFalse(self.check()["errors"])
        self.assertIn("New", w["load_state"]()["updates"])
        self.toast.assert_called_once()

    def test_toast_fallback(self):
        tray = Mock()
        with patch("subprocess.run", side_effect=OSError("failed")):
            self.assertFalse(send_toast("title", "message"))
            self.assertTrue(send_toast("title", "message", tray_fallback=tray))
            tray.notify.assert_called_once_with("message", "title")
            tray.notify.side_effect = OSError("failed")
            self.assertFalse(send_toast("title", "message", tray_fallback=tray))

    def test_mutex(self):
        with patch.dict(w, MUTEX_NAME="Local\\lskbl-test-" + self.config.parent.name):
            handle = w["acquire_single_instance_mutex"]()
            self.assertTrue(handle)
            try:
                with patch.object(sys, "argv", ["watcher", "--check-once"]), patch.dict(
                    w, install_crash_hooks=Mock(), DeepSeekWatcher=Mock()
                ), patch("builtins.print"), self.assertRaises(SystemExit) as result:
                    w["main"]()
                self.assertEqual(result.exception.code, 2)
            finally:
                ctypes.windll.kernel32.CloseHandle(ctypes.c_void_p(handle))


if __name__ == "__main__":
    unittest.main()
