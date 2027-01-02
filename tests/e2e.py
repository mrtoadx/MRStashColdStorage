"""End to end: a throwaway Stash container with made-up clips and a private Samba share, driven through the Cold Storage
window in headless Chrome.

python3 tests/e2e.py [--image stash-demo:local] [--shots DIR]      (about a minute; needs Docker, smbd and Chrome)

Three library folders go into one share. Nothing outside temp folders and the container is touched.
"""
import argparse
import base64
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path[:0] = [HERE, os.path.join(HERE, "..")]
import test_nas  # noqa: E402
from browser import Browser, find_chrome  # noqa: E402

ap = argparse.ArgumentParser()
ap.add_argument("--image", default="stash-demo:local")
ap.add_argument("--shots")
ap.add_argument("--port", type=int, default=29878)
A = ap.parse_args()
NAME, BASE = f"coldstorage-e2e-{A.port}", f"http://127.0.0.1:{A.port}"
W = tempfile.mkdtemp(prefix="coldstorage-e2e-", dir=os.path.expanduser("~/.cache"))
PLUGIN = f"{W}/cfg/plugins/MRStashColdStorage"
fails = []


def ok(cond, what, got=""):
    print(("PASS " if cond else "FAIL ") + what + ("" if cond else f"   got: {got}"), flush=True)
    if not cond:
        fails.append(what)


def gql(q, v=None):
    r = urllib.request.Request(BASE + "/graphql", json.dumps({"query": q, "variables": v or {}}).encode(), {"Content-Type": "application/json"})
    d = json.load(urllib.request.urlopen(r, timeout=120))
    if d.get("errors"):
        raise RuntimeError(d["errors"][0]["message"])
    return d["data"]


def idle(secs=60):
    for _ in range(secs * 5):
        if not gql("{jobQueue{id}}")["jobQueue"]:
            return
        time.sleep(0.2)
    raise RuntimeError("jobs didn't finish")


def up():
    for d in ("cfg/plugins/MRStashColdStorage", "library", "Likes", "Saved"):
        os.makedirs(f"{W}/{d}")
    src = os.path.dirname(HERE)
    for f in os.listdir(src):
        if f.endswith((".py", ".js", ".css", ".yml")):
            shutil.copy(f"{src}/{f}", PLUGIN)
    binds = [x for d in ("library", "Likes", "Saved") for x in ("-v", f"{W}/{d}:/media/{d}")]
    subprocess.run(["docker", "run", "-d", "--name", NAME, "--user", f"{os.getuid()}:{os.getgid()}", "-e", "HOME=/cfg", "-e", "USER=stash",
                    "--network", "host", "-v", f"{W}/cfg:/cfg", *binds, "--entrypoint", "stash", A.image, "--nobrowser",
                    "--host", "127.0.0.1", "--port", str(A.port), "-c", "/cfg/config.yml"], check=True, stdout=subprocess.DEVNULL)
    for _ in range(80):
        try:
            gql("{systemStatus{status}}")
            break
        except OSError:
            time.sleep(0.25)
    gql("mutation($i:SetupInput!){setup(input:$i)}", {"i": {
        "configLocation": "/cfg/config.yml", "databaseFile": "/cfg/db.sqlite", "generatedLocation": "/cfg/generated", "cacheLocation": "/cfg/cache",
        "blobsLocation": "/cfg/blobs", "storeBlobsInDatabase": False,
        "stashes": [{"path": f"/media/{x}", "excludeVideo": False, "excludeImage": False} for x in ("library", "Likes", "Saved")]}})
    gql("mutation{reloadPlugins}")


def scenes():
    return {s["id"]: s for s in gql("{findScenes(filter:{per_page:-1}){scenes{id title tags{name} files{id path}}}}")["findScenes"]["scenes"]}


class Window:
    def __init__(self, b):
        self.b = b

    def click(self, text, within=".mcs-overlay:last-of-type"):
        """The button with this label (or aria-label); waits until it can be clicked."""
        find = (f"[...document.querySelectorAll({json.dumps(within + ' button')})].find(b => !b.disabled && "
                f"(b.getAttribute('aria-label') === {json.dumps(text)} || b.textContent.trim() === {json.dumps(text)}))")
        self.b.wait(find, 20)
        self.b.js(find + ".click()")

    def add(self, path):
        self.click("Add folder…", ".mcs-folder-group")
        self.b.wait("document.querySelector('.mcs-pick-row')", 20)
        self.b.js("(() => { const i = document.querySelector('.mcs-pick input'); i.value = %s; i.dispatchEvent(new Event('input', {bubbles: true})); })()" % json.dumps(path))
        self.click("Use this folder", ".mcs-pick")
        self.b.wait(f"document.querySelector('[data-folder={json.dumps(os.path.basename(path))}]')", 20)

    def run(self, text, within=".mcs-overlay"):
        """Click a button that starts a task; the summary once that task has ended."""
        path = f"{PLUGIN}/assets/coldstorage_status.json"
        before = os.stat(path).st_mtime_ns if os.path.exists(path) else 0
        self.click(text, within)
        for _ in range(300):
            time.sleep(0.2)
            if os.path.exists(path) and os.stat(path).st_mtime_ns != before:
                with open(path) as f:
                    status = json.load(f)
                if status["state"] != "running":
                    idle()
                    if status["state"] != "done":
                        print("status:", json.dumps(status)[:1500])
                    return dict(status.get("summary") or {}, status=status.get("error") or status["state"])
        raise RuntimeError(f"{text} didn't run")

    def shot(self, name):
        if A.shots:
            os.makedirs(A.shots, exist_ok=True)
            time.sleep(0.6)
            with open(f"{A.shots}/{name}.png", "wb") as f:
                f.write(base64.b64decode(self.b.call("Page.captureScreenshot", format="png")["data"]))


def main(nas, b):
    up()
    clip = lambda p, hue: f"mkdir -p \"$(dirname '{p}')\"; ffmpeg -v error -y -f lavfi -i testsrc2=s=320x180:d=2:r=10,hue=h={hue} -c:v libx264 '{p}' </dev/null; "
    subprocess.run(["docker", "exec", NAME, "sh", "-c", clip("/media/library/one.mp4", 10) + clip("/media/Likes/42 _Tag.mp4", 50)
                    + clip("/media/Likes/43.mp4", 90) + clip("/media/Saved/44.mp4", 130)
                    + "echo '{\"n\": 1}' > '/media/Likes/42 _Tag.json'; echo half > /media/Saved/45.mp4.part"], check=True)
    gql("mutation{metadataScan(input:{})}")
    idle()
    ids = {s["files"][0]["path"]: i for i, s in scenes().items()}
    ok(len(ids) == 4, "Stash found the clips", ids)
    tag = gql('mutation{tagCreate(input:{name:"Kept"}){id}}')["tagCreate"]["id"]
    moved, cold = ids["/media/Likes/42 _Tag.mp4"], ids["/media/Likes/43.mp4"]
    for i in (moved, cold):
        gql("mutation($i:SceneUpdateInput!){sceneUpdate(input:$i){id}}", {"i": {"id": i, "title": f"Title {i}", "tag_ids": [tag]}})

    w = Window(b)
    b.goto(BASE + "/settings?tab=plugins")
    b.wait("document.querySelector('#mcs-nav-btn')", 30)
    b.js("window.confirm = () => true; document.querySelector('#mcs-nav-btn').click(), 0")
    b.wait("document.querySelector('.mcs-form input')", 20)
    b.js("(() => { const i = [...document.querySelectorAll('.mcs-setup > .mcs-form input')]; %s.forEach((v, n) => { i[n].value = v; "
         "i[n].dispatchEvent(new Event('input', {bubbles: true})); }); })()" % json.dumps([nas.path, nas.user, test_nas.PASSWORD]))
    w.click("Save and test", ".mcs-setup")
    b.wait("document.querySelector('.mcs-recovery:not([hidden])')", 20)
    time.sleep(1)
    b.js("(() => { const b = document.querySelector('.mcs-recovery button:last-of-type'); if (b) b.click(); })()")
    for name in ("library", "Likes", "Saved"):
        w.add(f"/media/{name}")
    ok(b.js("document.querySelectorAll('[data-folder]').length") == 3, "three folders are listed")
    s = w.run("Back up Likes")
    ok((s["uploaded"], [f["name"] for f in s["folders"]]) == (3, ["Likes"]), "one folder backed up by itself", s)
    s = w.run("Back up all")
    ok((s["uploaded"], s["unfinished"], s["errors"]) == (2, 1, []), "the others follow; the .part file is left out", s)

    gql("mutation($i:MoveFilesInput!){moveFiles(input:$i)}", {"i": {"ids": [scenes()[moved]["files"][0]["id"]],
        "destination_folder": "/media/Saved", "destination_basename": "42.mp4"}})
    os.unlink(f"{W}/Likes/42 _Tag.json")
    time.sleep(2.5)
    with open(f"{W}/Saved/42.json", "w") as f:
        f.write('{"n": 2, "title": "synced"}')
    s = w.run("Sync now")
    ok((s["moved"], s["edited"], s["uploaded"]) == (1, 1, 1), "renamed into another folder, sidecar rewritten: only the sidecar is uploaded", s)
    os.unlink(f"{W}/Likes/43.mp4")
    os.unlink(f"{W}/library/one.mp4")
    s = w.run("Sync now")
    ok((s["kept_cold"], s["downloaded"]) == (2, 0), "nothing is brought back by a sync", s)
    b.wait("document.querySelector('[data-folder=Saved]').textContent.includes('3 files, ')", 10)   # the open window follows
    ok(True, "the window shows the new counts and sizes by itself")
    w.shot("window-desktop")
    s = w.run("Restore Likes")
    idle()
    ok((s["downloaded"], s.get("scan_started")) == (1, True), "one folder restored", s)
    ok(os.path.exists(f"{W}/Likes/43.mp4") and not os.path.exists(f"{W}/library/one.mp4"), "only that folder's file is back")
    now = scenes()
    ok(now[cold]["files"][0]["path"] == "/media/Likes/43.mp4" and now[moved]["files"][0]["path"] == "/media/Saved/42.mp4"
       and all([t["name"] for t in now[i]["tags"]] == ["Kept"] for i in (moved, cold)) and len(now) == 4, "same scenes, same tags", now)
    s = w.run("Verify")
    ok(s["damaged"] == [], "every stored file is intact", s)
    w.click("Compare", ".mcs-overlay")
    time.sleep(2)
    w.shot("compare-desktop")
    b.call("Emulation.setDeviceMetricsOverride", width=390, height=844, deviceScaleFactor=2, mobile=True)
    b.goto(BASE + "/settings?tab=plugins")
    b.wait("document.querySelector('#mcs-nav-btn')", 30)
    b.js("document.querySelector('#mcs-nav-btn').click(), 0")
    b.wait("document.querySelectorAll('[data-folder]').length === 3", 20)
    ok(b.js("document.documentElement.scrollWidth <= innerWidth && [...document.querySelectorAll('.mcs-folder')].every(e => e.scrollWidth <= e.clientWidth + 1)"), "the list fits a phone")
    b.js("document.querySelector('.mcs-folder-group').scrollIntoView(), 0")
    w.shot("window-phone")


if __name__ == "__main__":
    nas = test_nas.SambaTests()
    b = None
    try:
        nas.setUp()
        b = Browser(find_chrome(), ["--window-size=1200,1400"])
        main(nas, b)
    except Exception as e:  # noqa: BLE001 - print what the page shows, then clean up
        ok(False, f"{type(e).__name__}: {e}", b and b.js("document.querySelector('.mcs-overlay')?.innerText.slice(0, 1500)"))
        if b:
            Window(b).shot("failed")
    finally:
        if b:
            b.close()
        if fails:
            print(subprocess.run(["docker", "logs", "--tail", "15", NAME], capture_output=True, text=True).stderr[-3000:])
        subprocess.run(["docker", "rm", "-f", NAME], capture_output=True)
        nas.doCleanups()
        shutil.rmtree(W, ignore_errors=True)
    print(f"{len(fails)} failed" if fails else "all passed")
    sys.exit(bool(fails))
