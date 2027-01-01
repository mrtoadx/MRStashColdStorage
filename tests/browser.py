"""A headless Chrome driven over the DevTools protocol on a pipe (--remote-debugging-pipe), standard library only.

Copied from GenHub's tests. `find_chrome()` looks at $COLDSTORAGE_CHROME, then
Playwright's downloaded browsers, then chromium / google-chrome on PATH; the tests skip when there is none.
"""

import fcntl
import glob
import json
import os
import shutil
import subprocess
import tempfile
import time


def find_chrome():
    env = os.environ.get("COLDSTORAGE_CHROME")
    if env:
        return env if os.path.exists(env) else None
    home = os.path.expanduser("~/.cache/ms-playwright")
    for pat in ("chromium_headless_shell-*/*/chrome-headless-shell", "chromium-*/chrome-linux*/chrome"):
        hits = sorted(glob.glob(os.path.join(home, pat)))
        if hits:
            return hits[-1]
    for name in ("chromium", "chromium-browser", "google-chrome", "google-chrome-stable"):
        p = shutil.which(name)
        if p:
            return p
    return None


def _high(fd):
    """The fd moved to 10 or above, so the child's dup2 onto 3 and 4 can't clobber it."""
    new = fcntl.fcntl(fd, fcntl.F_DUPFD_CLOEXEC, 10)
    os.close(fd)
    return new


class Browser:
    def __init__(self, binary, flags=()):
        self.profile = tempfile.TemporaryDirectory()
        to_chrome_r, self._w = map(_high, os.pipe())
        self._r, from_chrome_w = map(_high, os.pipe())

        def fds():   # Chrome reads commands on fd 3 and writes replies on fd 4
            os.dup2(to_chrome_r, 3)
            os.dup2(from_chrome_w, 4)

        self.proc = subprocess.Popen(
            [binary, "--headless", "--remote-debugging-pipe", "--no-sandbox", "--disable-gpu", "--no-first-run",
             "--no-default-browser-check", "--disable-extensions", f"--user-data-dir={self.profile.name}",
             # task #1169: a fresh profile asks the desktop keyring (DBus org.freedesktop.secrets) for its cookie key
             # before the first request, and a locked or absent keyring stalls every page load
             "--password-store=basic",
             *flags, "about:blank"],
            preexec_fn=fds, pass_fds=(3, 4),   # kept after preexec_fn has made them
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        os.close(to_chrome_r)
        os.close(from_chrome_w)
        self._buf = b""
        self._id = 0
        self.session = None
        tid = self.call("Target.createTarget", url="about:blank")["targetId"]
        self.session = self.call("Target.attachToTarget", targetId=tid, flatten=True)["sessionId"]
        self.call("Page.enable")
        self.call("Runtime.enable")

    def _read(self):
        while b"\0" not in self._buf:
            chunk = os.read(self._r, 1 << 16)
            if not chunk:
                raise RuntimeError("Chrome closed the pipe")
            self._buf += chunk
        msg, self._buf = self._buf.split(b"\0", 1)
        return json.loads(msg)

    def call(self, method, **params):
        self._id += 1
        msg = {"id": self._id, "method": method, "params": params}
        if self.session and not method.startswith("Target."):
            msg["sessionId"] = self.session
        os.write(self._w, json.dumps(msg).encode() + b"\0")
        while True:
            m = self._read()
            if m.get("id") == self._id:
                if "error" in m:
                    raise RuntimeError(f"{method}: {m['error']}")
                return m.get("result", {})

    def js(self, expr):
        r = self.call("Runtime.evaluate", expression=expr, returnByValue=True, awaitPromise=True)
        if "exceptionDetails" in r:
            raise RuntimeError(f"{expr[:80]}: {r['exceptionDetails']}")
        return r["result"].get("value")

    def phone(self, width=375, height=667, touch=True):
        self.call("Emulation.setDeviceMetricsOverride", width=width, height=height, deviceScaleFactor=2, mobile=True)
        self.call("Emulation.setTouchEmulationEnabled", enabled=touch, **({"maxTouchPoints": 5} if touch else {}))

    def goto(self, url):
        self.call("Page.navigate", url=url)
        self.wait("document.readyState === 'complete'")

    def wait(self, expr, timeout=10):
        end = time.time() + timeout
        while time.time() < end:
            if self.js(f"!!({expr})"):
                return
            time.sleep(0.05)
        raise AssertionError(f"timed out waiting for {expr}")

    def close(self):
        try:
            self.proc.terminate()
            self.proc.wait(5)
        except Exception:
            self.proc.kill()
        os.close(self._w)
        os.close(self._r)
        self.profile.cleanup()
