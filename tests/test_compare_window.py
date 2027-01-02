"""The Compare view in a headless Chrome, against a stand-in for Stash that runs the real plugin code on temp folders
(skipped where there's no Chrome)."""
import http.server
import json
import os
import shutil
import sys
import tempfile
import threading
import unittest
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path[:0] = [HERE, ROOT]
import coldstorage as cs  # noqa: E402
import MRStashColdStorage as plugin  # noqa: E402
from browser import Browser, find_chrome  # noqa: E402

T = 1_700_000_000


@unittest.skipUnless(find_chrome(), "no Chrome")
class CompareTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.top = os.path.realpath(tmp.name)
        self.local, self.store = os.path.join(self.top, "lib"), os.path.join(self.top, "cold")
        os.mkdir(self.local)
        os.mkdir(self.store)
        key = os.path.join(self.top, "key")
        with open(os.open(key, os.O_WRONLY | os.O_CREAT, 0o600), "wb") as f:
            f.write(b"k" * 32)
        self.stash = {"local_dir": self.local, "storage_path": self.store, "key_file": key}
        for target, name, value in ((plugin, "PRIVATE_DIR", os.path.join(self.top, "private")), (cs, "RESERVE_BYTES", 0),
                                    (plugin, "ASSETS_DIR", os.path.join(self.top, "assets")), (plugin, "log", lambda *a: None)):
            p = mock.patch.object(target, name, value)
            p.start()
            self.addCleanup(p.stop)
        self.jobs = []
        test = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def reply(self, kind, body, code=200):
                self.send_response(code)
                self.send_header("Content-Type", kind)
                self.end_headers()
                self.wfile.write(body)

            def do_GET(self):
                name = self.path.partition("?")[0].strip("/")
                if name.endswith(plugin.STATUS_FILE):
                    try:
                        with open(os.path.join(plugin.ASSETS_DIR, plugin.STATUS_FILE), "rb") as f:
                            return self.reply("application/json", f.read())
                    except FileNotFoundError:
                        return self.reply("text/plain", b"", 404)
                if name in ("MRStashColdStorage.js", "MRStashColdStorage.css"):
                    with open(os.path.join(ROOT, name), "rb") as f:
                        return self.reply("text/javascript" if name.endswith("js") else "text/css", f.read())
                if name:
                    return self.reply("text/plain", b"", 404)
                self.reply("text/html; charset=utf-8", b"<!doctype html><link rel=stylesheet href=/MRStashColdStorage.css>"
                           b"<nav class=navbar></nav><script src=/MRStashColdStorage.js></script>")

            def do_POST(self):
                q = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                v = q.get("variables") or {}
                if "runPluginOperation" in q["query"]:
                    try:
                        out = plugin.operate(v["args"]["mode"], v["args"], dict(test.stash), test.stash.update)
                    except cs.ColdStorageError as e:
                        out = {"error": str(e)}
                    data = {"runPluginOperation": out}
                elif "runPluginTask" in q["query"]:
                    args = v.get("args_map") or {"mode": plugin.MODES[v["task_name"]]}
                    test.jobs.append(args)
                    threading.Thread(target=test.task, args=(args["mode"], args)).start()
                    data = {"runPluginTask": "1"}
                else:
                    data = {"configuration": {"general": {"stashes": []}}}
                self.reply("application/json", json.dumps({"data": data}).encode())

        server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.url = f"http://127.0.0.1:{server.server_port}/"

    def task(self, mode, args=None):
        return plugin.run_task(mode, plugin.settings_to_cfg(self.stash), args=args)

    def put(self, rel, data):
        path = os.path.join(self.local, rel)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "wb") as f:
            f.write(data)
        os.utime(path, (T, T))

    def here(self):
        return sorted(os.path.relpath(os.path.join(d, n), self.local) for d, _, ns in os.walk(self.local)
                      for n in ns if n != cs.STATE_FILE)

    def open(self, fresh=True):
        self.b = Browser(find_chrome())
        self.addCleanup(self.b.close)
        self.b.goto(self.url)
        self.b.js("window.MRStashColdStorage.open(), 0")
        self.b.wait("[...document.querySelectorAll('button')].some(b => b.textContent === 'Compare' && !b.disabled)")
        self.b.js("[...document.querySelectorAll('button')].find(b => b.textContent === 'Compare').click()")
        self.b.wait("document.querySelector('.mcs-cmp-chip')")       # shows the last comparison, or makes the first one
        self.idle()
        if fresh:
            self.click("Compare now")
            self.b.wait("document.querySelector('.mcs-cmp-top button').disabled")
            self.idle()
            self.b.wait("document.querySelector('.mcs-cmp .mcs-result').textContent === ''")
            self.b.js("new Promise(r => setTimeout(r, 300))")       # the new page

    def idle(self):
        self.b.wait("![...document.querySelectorAll('.mcs-cmp-top button')][0].disabled")

    def click(self, text, within=".mcs-cmp"):
        self.b.js(f"[...document.querySelector({json.dumps(within)}).querySelectorAll('button')]"
                  f".find(b => b.textContent.startsWith({json.dumps(text)})).click()")

    def chip(self, state):
        self.b.js(f"document.querySelector('[data-state={state}]').click()")
        self.b.wait(f"document.querySelector('[data-state={state}]').getAttribute('aria-pressed') === 'true'")

    def chip_count(self, state):
        return self.b.js(f"(document.querySelector('[data-state={state}] b') || {{}}).textContent")

    def rows(self):
        return self.b.js("[...document.querySelectorAll('.mcs-cmp-path')].map(e => "
                         "[...e.childNodes].filter(n => n.className !== 'mcs-cmp-more').map(n => n.textContent).join(''))")

    def note(self):
        return self.b.js("document.querySelector('.mcs-cmp .mcs-result').textContent")

    def tick(self, n):
        self.b.js(f"[...document.querySelectorAll('.mcs-cmp-ask input')][{n}].click()")

    def yes_disabled(self):
        return self.b.js("document.querySelector('.mcs-cmp-ask .mcs-row button').disabled")

    def test_keep_restore_delete(self):
        for i in range(12):
            self.put(f"A/file {i:02d}.mp4", b"%02d" % i * 100)
        self.put("B/<b>x</b>.mp4", b"b" * 50)
        self.task("sync")
        for i in (1, 2, 3):
            os.unlink(os.path.join(self.local, f"A/file {i:02d}.mp4"))
        os.rename(os.path.join(self.local, "B"), os.path.join(self.local, "C"))
        self.open()
        self.assertEqual([self.chip_count(s) for s in ("differences", "deleted", "moved", "in_sync")], ["4", "3", "1", "9"])
        self.assertEqual(self.b.js("document.querySelectorAll('.mcs-cmp-rows b').length"), 0)     # names are text
        self.assertIn("lib/B/<b>x</b>.mp4 → lib/C/<b>x</b>.mp4", self.rows())
        self.chip("deleted")
        self.b.wait("document.querySelectorAll('.mcs-cmp-row').length === 3")

        def select(name):
            self.b.js(f"document.querySelector('[aria-label=\"Select lib/A/{name}.mp4\"]').click()")
        select("file 01")
        self.click("Keep in storage")
        self.b.wait("document.querySelector('.mcs-cmp .mcs-result').textContent.includes('1 file kept')")
        self.b.wait("document.querySelectorAll('.mcs-cmp-row').length === 2")
        self.assertEqual(self.chip_count("kept"), "1")
        select("file 02")
        self.click("Restore selected")
        self.b.wait("document.querySelector('.mcs-cmp-ask b')")
        self.click("Restore", ".mcs-cmp-ask")
        self.b.wait("document.querySelector('.mcs-cmp .mcs-result').textContent.includes('1 file restored')")
        self.b.wait("document.querySelectorAll('.mcs-cmp-row').length === 1")
        self.assertIn("A/file 02.mp4", self.here())
        self.click("Select all 1")
        self.click("Delete from storage")
        self.b.wait("document.querySelector('.mcs-cmp-ask b')")
        text = self.b.js("document.querySelector('.mcs-cmp-ask').textContent")
        self.assertIn("Delete 1 file (200 B)", text)
        self.assertIn("ONLY copy", text)
        self.assertTrue(self.yes_disabled())
        self.tick(0)
        self.assertFalse(self.yes_disabled())
        self.click("Delete 1 file", ".mcs-cmp-ask")
        self.b.wait("document.querySelector('.mcs-cmp .mcs-result').textContent.includes('1 file deleted')")
        self.b.wait("document.querySelector('.mcs-cmp-rows').textContent === 'Nothing here.'")
        stored = cs.Manifest(self.store, b"k" * 32).load().files
        self.assertNotIn("lib/A/file 03.mp4", stored)
        self.assertIn("lib/A/file 01.mp4", stored)
        # only tokens go through Stash's task arguments
        self.assertFalse([j for j in self.jobs if "file" in json.dumps(j)])

    def test_drive_warning_pages_and_search(self):
        for i in range(250):
            self.put(f"Drive/{i:03d}", b"%d" % i)
        self.put("Other/keep", b"k")
        self.task("sync")
        shutil.rmtree(os.path.join(self.local, "Drive"))
        self.put("Other/new", b"brand new")
        self.open()
        self.assertIn('folder "lib/Drive"', self.b.js("document.querySelector('.mcs-alert').textContent"))
        self.assertEqual(len(self.rows()), 100)
        self.click("Next")
        self.click("Next")
        self.b.wait("document.querySelectorAll('.mcs-cmp-row').length === 51")
        self.b.js("const s = document.querySelector('.mcs-cmp-tools input'); s.value = 'DRIVE/00'; s.dispatchEvent(new Event('input')), 0")
        self.b.wait("document.querySelectorAll('.mcs-cmp-row').length === 10")
        self.click("Select all 10")
        self.b.js("document.querySelector('.mcs-cmp-row input').click()")
        self.assertEqual(self.b.js("document.querySelector('.mcs-cmp-selected').textContent"), "9 files selected")
        self.click("Delete from storage")
        self.b.wait("document.querySelector('.mcs-cmp-ask .mcs-alert')")
        self.tick(0)
        self.assertTrue(self.yes_disabled(), "the drive has to be confirmed too")
        self.tick(1)
        self.assertFalse(self.yes_disabled())
        self.click("Delete 9 files", ".mcs-cmp-ask")
        self.b.wait("document.querySelector('.mcs-cmp .mcs-result').textContent.includes('9 files deleted')")
        self.assertEqual(len(cs.Manifest(self.store, b"k" * 32).load().files), 242)

    def test_no_history_and_phone(self):
        self.put("a", b"a")
        self.put("b", b"b")
        self.task("sync")
        os.unlink(os.path.join(self.local, cs.STATE_FILE))
        os.unlink(os.path.join(self.local, "a"))
        os.unlink(os.path.join(plugin.PRIVATE_DIR, plugin.REPORT_FILE))
        self.open(fresh=False)
        self.assertEqual((self.chip_count("deleted"), self.chip_count("unknown")), ("0", "1"))
        self.assertIn("no record of earlier syncs", self.b.js("document.querySelector('.mcs-cmp').textContent"))
        self.b.phone()
        self.assertLessEqual(self.b.js("document.querySelector('.mcs-cmp').scrollWidth - document.querySelector('.mcs-cmp').clientWidth"), 0)
        self.b.js("document.activeElement.dispatchEvent(new KeyboardEvent('keydown', {key: 'Escape', bubbles: true}))")
        self.assertEqual(self.b.js("document.querySelectorAll('.mcs-overlay').length"), 1)


if __name__ == "__main__":
    unittest.main()
