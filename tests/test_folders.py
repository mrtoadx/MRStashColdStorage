"""The folder browser: the plugin's `folders` operation, and the window in a headless Chrome against a stand-in for
Stash that calls the real plugin code (skipped where there's no Chrome)."""
import http.server
import json
import os
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path[:0] = [HERE, ROOT]
import MRStashColdStorage as plugin  # noqa: E402
from browser import Browser, find_chrome  # noqa: E402


class Base(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.top = os.path.realpath(tmp.name)
        for d in ("lib/Beta", "lib/alpha/deep", "lib/.hidden", "lib/<b>x & ü", "empty"):
            os.makedirs(os.path.join(self.top, d))
        open(self.at("lib/file.mp4"), "w").close()

    def at(self, rel):
        return os.path.join(self.top, rel)


class ListTests(Base):
    def names(self, d):
        return [f["name"] for f in d["folders"]]

    def test_lists_only_folders(self):
        os.symlink(self.at("empty"), self.at("lib/link"))
        os.symlink(self.at("gone"), self.at("lib/broken"))
        d = plugin.list_folders(self.at("lib") + "/")
        self.assertEqual(self.names(d), ["<b>x & ü", "alpha", "Beta", "link", ".hidden"])
        self.assertEqual((d["path"], d["parent"], d["note"], d["more"]), (self.at("lib"), self.top, None, 0))
        self.assertEqual(d["folders"][1]["path"], self.at("lib/alpha"))

    def test_root_and_empty(self):
        for p in ("", None, "/"):
            d = plugin.list_folders(p)
            self.assertEqual((d["path"], d["parent"], d["note"]), ("/", None, None))
        self.assertEqual(plugin.list_folders(self.at("empty"))["folders"], [])

    def test_not_a_folder_opens_the_nearest_one_and_says_so(self):
        for rel, where in (("lib/gone/further", "lib"), ("lib/file.mp4", "lib"), ("lib/alp", "lib")):
            d = plugin.list_folders(self.at(rel))
            self.assertEqual(d["path"], self.at(where))
            self.assertIn(self.at(rel), d["note"])
        for bad in ("relative/path", "/a\0b", "/a\nb", "/" + "x" * 2000):
            d = plugin.list_folders(bad)
            self.assertEqual(d["path"], "/")
            self.assertTrue(d["note"])

    @unittest.skipIf(os.geteuid() == 0, "root may open everything")
    def test_forbidden(self):
        os.chmod(self.at("empty"), 0)
        self.addCleanup(os.chmod, self.at("empty"), 0o700)
        d = plugin.list_folders(self.at("empty"))
        self.assertEqual(d["path"], self.top)
        self.assertIn("isn't allowed", d["note"])

    def test_names_the_form_cant_hold_and_the_limit(self):
        os.mkdir(os.fsencode(self.at("empty")) + b"/bad\xff")
        os.mkdir(self.at("empty/new\nline"))
        os.mkdir(self.at("empty/a"))
        os.mkdir(self.at("empty/b"))
        self.assertEqual(self.names(plugin.list_folders(self.at("empty"))), ["a", "b"])
        with mock.patch.object(plugin, "MAX_FOLDERS", 1):
            d = plugin.list_folders(self.at("empty"))
        self.assertEqual((self.names(d), d["more"]), (["a"], 1))

    def test_as_stash_runs_it_without_asking_stash(self):
        # port 9 answers nothing: the listing must not need the settings
        sent = {"server_connection": {"Port": 9}, "args": {"mode": "folders", "path": self.at("lib")}}
        out = subprocess.run([sys.executable, os.path.join(ROOT, "MRStashColdStorage.py")], input=json.dumps(sent),
                             capture_output=True, text=True, timeout=30, check=True)
        self.assertEqual(json.loads(out.stdout)["output"]["path"], self.at("lib"))
        self.assertEqual(out.stderr, "")


@unittest.skipUnless(find_chrome(), "no Chrome")
class WindowTests(Base):
    def setUp(self):
        super().setUp()
        self.stash = {"local_dir": self.at("lib/alpha"), "storage_path": "/cold"}
        private = tempfile.TemporaryDirectory()
        self.addCleanup(private.cleanup)
        self.addCleanup(setattr, plugin, "PRIVATE_DIR", plugin.PRIVATE_DIR)
        plugin.PRIVATE_DIR = private.name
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
                name = self.path.strip("/")
                if name in ("MRStashColdStorage.js", "MRStashColdStorage.css"):
                    with open(os.path.join(ROOT, name), "rb") as f:
                        return self.reply("text/javascript" if name.endswith("js") else "text/css", f.read())
                if name:
                    return self.reply("text/plain", b"", 404)
                self.reply("text/html; charset=utf-8", b"<!doctype html><link rel=stylesheet href=/MRStashColdStorage.css>"
                           b"<nav class=navbar></nav><script src=/MRStashColdStorage.js></script>")

            def do_POST(self):
                q = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                if "runPluginOperation" in q["query"]:
                    a = q["variables"]["args"]
                    try:
                        data = {"runPluginOperation": plugin.list_folders(a["path"]) if a["mode"] == "folders" else
                                plugin.operate(a["mode"], a, dict(test.stash), test.stash.update)}
                    except plugin.coldstorage.ColdStorageError as e:
                        data = {"runPluginOperation": {"error": str(e)}}
                else:
                    data = {"configuration": {"general": {"stashes": [{"path": test.at("lib")}, {"path": test.at("empty")}]}}}
                self.reply("application/json", json.dumps({"data": data}).encode())

        server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.b = Browser(find_chrome())
        self.addCleanup(self.b.close)
        self.b.goto(f"http://127.0.0.1:{server.server_port}/")
        self.b.js("window.MRStashColdStorage.open(), window.confirm = () => true, 0")
        self.b.wait("document.querySelector('.mcs-folder')")

    def click(self, text, within="document"):
        self.b.js(f"[...{within}.querySelectorAll('button')].find(b => b.textContent.includes({json.dumps(text)})).click()")

    def pick(self, text):
        self.click(text, "document.querySelector('.mcs-pick')")

    def browse(self, button="Add folder"):
        self.click(button)
        self.b.wait("document.querySelector('.mcs-pick-row')")

    def listed(self):
        return [(f["name"], f["path"], f["on"]) for f in plugin.settings_to_cfg(self.stash)["folders"]]

    def wait_rows(self, n):
        self.b.wait(f"document.querySelectorAll('[data-folder]').length === {n}")

    def shown(self, path):
        self.b.wait(f"document.querySelector('.mcs-pick-path input').value === {json.dumps(path)}"
                    " && !document.querySelector('.mcs-pick-list[aria-busy]')")

    def type(self, path):
        self.b.js(f"document.querySelector('.mcs-pick-path input').value = {json.dumps(path)}")

    def esc(self):
        self.b.js("document.activeElement.dispatchEvent(new KeyboardEvent('keydown', {key: 'Escape', bubbles: true}))")

    def test_add_switch_move_and_remove(self):
        odd = self.at("lib/<b>x & ü")
        self.browse()
        self.shown(self.at("lib"))                   # starts at the first library folder
        self.assertEqual(self.b.js("document.querySelectorAll('.mcs-pick-list b').length"), 0)   # names are text
        self.pick("<b>x")
        self.shown(odd)
        self.assertEqual(len(self.listed()), 1)
        self.pick("Use this")
        self.wait_rows(2)                            # saved at once
        self.assertFalse(self.b.js("!!document.querySelector('.mcs-pick') || document.querySelector('.mcs-overlay').inert"))
        self.assertEqual(self.listed(), [("alpha", self.at("lib/alpha"), True), ("<b>x & ü", odd, True)])
        self.b.js("document.querySelector('[data-folder=alpha] input').click()")
        for _ in range(100):
            if not self.listed()[0][2]:
                break
            time.sleep(0.05)
        self.assertFalse(self.listed()[0][2])
        self.browse("Move")                          # the first row's
        self.shown(self.at("lib/alpha"))
        self.type(self.at("empty"))
        self.pick("Use this")
        self.b.wait(f"document.querySelector('[data-folder=alpha]').textContent.includes({json.dumps(self.at('empty'))})")
        self.assertEqual(self.listed()[0], ("alpha", self.at("empty"), False))
        self.click("Remove", "document.querySelector('[data-folder=alpha]')")
        self.wait_rows(1)
        self.assertEqual([f[0] for f in self.listed()], ["<b>x & ü"])

    def test_a_folder_inside_another_is_refused(self):
        self.browse()
        self.shown(self.at("lib"))
        self.pick("Use this")
        self.b.wait("document.querySelector('.mcs-folder-group .mcs-error')")
        self.assertIn("is inside", self.b.js("document.querySelector('.mcs-folder-group .mcs-error').textContent"))
        self.assertEqual(len(self.listed()), 1)

    def test_typed_path_is_opened_before_it_is_used(self):
        self.browse()
        self.shown(self.at("lib"))
        self.type(self.at("lib/nope"))
        self.pick("Use this")
        self.b.wait("document.querySelector('.mcs-pick-note').textContent.includes('nope')")
        self.assertEqual(len(self.listed()), 1)
        self.type(self.at("empty"))
        self.pick("Use this")
        self.b.wait("!document.querySelector('.mcs-pick')")
        self.wait_rows(2)

    def test_escape_closes_only_the_browser(self):
        self.browse()
        self.esc()
        self.assertEqual(self.b.js("document.querySelectorAll('.mcs-overlay').length"), 1)
        self.assertEqual(len(self.listed()), 1)
        self.esc()
        self.assertEqual(self.b.js("document.querySelectorAll('.mcs-overlay').length"), 0)

    def test_library_shortcuts(self):
        self.browse()
        self.shown(self.at("lib"))
        self.pick(self.at("empty"))
        self.shown(self.at("empty"))


if __name__ == "__main__":
    unittest.main()
