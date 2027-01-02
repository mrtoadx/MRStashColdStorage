"""The `folder_status` operation: each folder's sync status, as MRStashDeviceAuth hands it to the phone apps.
Temp folders and made-up names only."""
import json
import os
import subprocess
import sys
import unittest
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path[:0] = [HERE, os.path.join(HERE, "..")]
import colddelta as cd  # noqa: E402
import coldstorage as cs  # noqa: E402
import MRStashColdStorage as plugin  # noqa: E402
import test_multi  # noqa: E402

T = test_multi.T


class FolderStatusTests(test_multi.PluginEnv):
    def setUp(self):
        super().setUp()
        for name in "ab":
            self.put(f"{name}/1", name.encode(), T)
            self.op("folder", do="add", path=self.path(name))

    def sync(self, name="a"):
        return next(f["sync"] for f in self.op("folder_status")["folders"] if f["name"] == name)

    def states(self):
        return [f["sync"]["state"] for f in self.op("folder_status")["folders"]]

    def set_status(self, **kw):
        path = os.path.join(plugin.ASSETS_DIR, plugin.STATUS_FILE)
        with open(path, "w") as f:
            json.dump(dict({"state": "running", "mode": "sync", "started_at": T, "updated_at": T, "pid": os.getpid(),
                            "pid_start": plugin.process_start(os.getpid()), "done": 1, "total": 4, "message": "uploading a/2",
                            "folders": ["a"], "by_folder": {"a": {"done": 1, "total": 4}}}, **kw), f)

    def test_from_added_to_in_sync(self):
        d = self.op("folder_status")
        self.assertIsNone(d["run"])
        self.assertEqual(d["storage"], {"kind": "folder", "name": self.store, "configured": True})
        self.assertEqual(self.sync(), {"state": "not_checked", "progress": None, "checked_at": None, "counts": None,
                                       "last_sync": None, "last_run": None})
        self.task("preview")
        self.assertEqual(self.states(), ["pending", "pending"])
        self.assertEqual(self.sync()["counts"]["to_upload"], {"files": 1, "bytes": 1})
        self.assertIsNone(self.sync()["last_sync"], "a preview isn't a sync")
        self.task("upload", folders=["b"])
        self.assertEqual(self.states(), ["pending", "in_sync"])
        b = self.sync("b")
        self.assertEqual((b["last_sync"]["mode"], b["last_run"]["uploaded"], b["last_run"]["state"]), ("upload", 1, "done"))
        self.assertEqual(self.sync()["last_run"]["mode"], "preview", "b's upload wasn't about a")
        self.assertEqual(self.op("folder_status")["run"]["folders"], ["b"])
        self.task("sync")
        self.assertEqual(self.states(), ["in_sync"] * 2)
        last = self.sync()["last_sync"]
        self.task("check")
        self.assertEqual((self.op("folder_status")["run"]["folders"], self.sync()["last_sync"]), ([], last))

    def test_counts(self):
        for n in "2345":
            self.put(f"a/{n}", b"xx", T)
        self.task("sync")
        self.rm("a/1")                              # offloaded: nothing to do
        self.task("compare")
        self.assertEqual((self.sync()["state"], self.sync()["counts"]["storage_only"]["files"]), ("in_sync", 1))
        self.put("a/2", b"longer", T)               # same date, other size
        self.task("compare")
        self.assertEqual((self.sync()["state"], self.sync()["counts"]["attention"]["files"]), ("attention", 1))
        self.put("a/3", b"newer", T + 100)
        self.put("a/4", b"zz", T - 100)
        self.mv("a/5", "a/sub/5")
        self.task("compare")
        s = self.sync()
        self.assertEqual((s["state"], {k: c["files"] for k, c in s["counts"].items()}), ("pending", {
            "in_sync": 0, "to_upload": 1, "to_download": 1, "moved": 1, "storage_only": 1, "attention": 1}))

    def test_file_errors_belong_to_their_folder(self):
        real = cs.Syncer.upload

        def upload(syncer, rel, lo):
            if rel == "a/1":
                raise OSError("made-up read error")
            return real(syncer, rel, lo)
        with mock.patch.object(cs.Syncer, "upload", upload):
            self.assertEqual(self.task("sync")[0], 1)
        self.assertEqual(self.states(), ["error", "in_sync"])
        a = self.sync()
        self.assertEqual((a["last_run"]["state"], a["last_run"]["errors"], a["last_run"]["error_detail"], a["last_sync"]),
                         ("done_with_errors", 1, [["a/1", "made-up read error"]], None))
        self.assertEqual(a["counts"]["to_upload"]["files"], 1)
        self.task("sync")
        self.assertEqual((self.sync()["state"], self.sync()["last_run"]["errors"]), ("in_sync", 0))

    def test_a_run_that_ends_early_isnt_a_sync_of_the_rest(self):
        def upload(syncer, rel, lo):
            raise cs.ColdStorageError("not enough room in the storage")
        with mock.patch.object(cs.Syncer, "upload", upload):
            self.task("sync")
        self.assertEqual(self.states(), ["error", "error"])
        b = self.sync("b")
        self.assertEqual((b["last_sync"], b["last_run"]["errors"]), (None, 0))
        self.assertIn("stopped before", b["last_run"]["error"])

    def test_a_run_that_fails_as_a_whole(self):
        self.task("sync")
        before = self.sync()
        with mock.patch.object(cs, "run", side_effect=cs.ColdStorageError("the NAS doesn't answer")):
            self.assertEqual(self.task("sync", folders=["a"])[0], 1)
        a = self.sync()
        self.assertEqual((a["state"], a["last_run"]["error"]), ("error", "the NAS doesn't answer"))
        self.assertEqual((a["last_sync"], a["counts"]), (before["last_sync"], before["counts"]))
        self.assertEqual(self.states(), ["error", "in_sync"])

    def test_running_and_interrupted(self):
        self.task("sync")
        self.set_status()
        self.assertEqual(self.states(), ["running", "in_sync"])
        self.assertEqual(self.sync()["progress"], {"done": 1, "total": 4})
        run = self.op("folder_status")["run"]
        self.assertEqual((run["state"], run["done"], run["total"], run["folders"]), ("running", 1, 4, ["a"]))
        self.assertNotIn("by_folder", run)
        p = subprocess.Popen([sys.executable, "-c", ""])
        p.wait()
        for gone in ({"pid": p.pid}, {"pid_start": 1}, {"pid_start": None}):
            self.set_status(**gone)
            self.assertEqual((self.sync()["state"], self.sync()["last_run"]["state"]), ("error", "interrupted"), gone)
            self.assertEqual(self.op("folder_status")["run"]["state"], "interrupted")
        self.task("sync")
        self.assertEqual(self.states(), ["in_sync"] * 2)

    def test_progress_per_folder_while_it_runs(self):
        self.put("b/2", b"2", T)
        seen, real = [], cs.Syncer.upload

        def upload(syncer, rel, lo):
            plugin_state = plugin.folder_status(plugin.settings_to_cfg(self.raw))
            seen.append([(f["sync"]["state"], f["sync"]["progress"]) for f in plugin_state["folders"]])
            return real(syncer, rel, lo)
        with mock.patch.object(cs.Syncer, "upload", upload):
            self.task("sync")
        self.assertEqual(seen[0], [("running", {"done": 0, "total": 1}), ("running", {"done": 0, "total": 2})],
                         "known before the first file is done")
        seen.clear()
        for rel in ("a/3", "b/3", "b/4"):
            self.put(rel, rel.encode(), T)
        with mock.patch.object(cs.Syncer, "upload", upload), \
                mock.patch.object(plugin.Status, "write", lambda s, force=False, w=plugin.Status.write: w(s, True)):
            self.task("sync")
        self.assertEqual(seen[-1], [("running", {"done": 1, "total": 1}), ("running", {"done": 1, "total": 2})])

    def test_drive_not_there_or_empty(self):
        self.task("sync")
        last = self.sync()["last_sync"]
        os.rename(self.path("a"), self.path("off"))
        self.assertEqual(self.states(), ["offline", "in_sync"])
        self.task("sync")
        os.mkdir(self.path("a"))
        self.assertEqual(self.sync()["state"], "error")
        self.task("sync")
        self.assertEqual(self.states(), ["empty", "in_sync"])
        self.assertEqual(self.sync()["last_sync"], last)
        self.task("download", folders=["a"])
        self.assertEqual((self.sync()["state"], self.sync()["last_run"]["downloaded"]), ("in_sync", 1))

    def test_moved_folder_and_another_storage(self):
        self.task("sync")
        last = self.sync()["last_sync"]
        os.rename(self.path("a"), self.path("d"))
        d = self.op("folder", do="path", name="a", path=self.path("d"))
        self.assertEqual((d["folders"][0]["sync"]["state"], d["folders"][0]["sync"]["last_sync"]), ("not_checked", last))
        self.task("compare")
        self.assertEqual((self.sync()["state"], self.sync()["last_sync"]), ("in_sync", last))
        self.raw["storage_path"] = self.path("other store")
        self.assertEqual((self.states(), self.sync()["last_sync"]), (["not_checked"] * 2, None))

    def test_verify_counts_damage_and_status_file_stays_small(self):
        self.task("sync")
        st = cd.read_json(os.path.join(plugin.ASSETS_DIR, plugin.STATUS_FILE))
        self.assertNotIn("per_folder", st["summary"])
        for root, _, files in os.walk(os.path.join(self.store, "objects")):
            for f in files:
                with open(os.path.join(root, f), "wb") as o:
                    o.write(b"broken")
        self.task("verify")
        self.assertEqual(self.op("folder_status")["run"]["damaged"], 2)

    def test_nothing_secret_in_the_answer(self):
        self.raw.update(nas_path=r"\\nas\cold", nas_user="made-up-user")
        os.makedirs(plugin.PRIVATE_DIR, exist_ok=True)
        plugin.write_private(plugin.PASSWORD_FILE, b"made-up-password")
        d = self.op("folder_status")
        self.assertEqual(d["storage"], {"kind": "nas", "name": r"\\nas\cold", "configured": True})
        for secret in ("made-up-user", "made-up-password", self.key_file):
            self.assertNotIn(secret, json.dumps(d))
        os.unlink(plugin.private_path(plugin.PASSWORD_FILE))
        self.assertFalse(self.op("folder_status")["storage"]["configured"])

    def test_switch_needs_on_or_off(self):
        for args in ({}, {"on": "true"}, {"on": 1}):
            with self.assertRaisesRegex(cs.ColdStorageError, "on or off"):
                self.op("folder", do="switch", name="a", **args)
        self.assertFalse(self.op("folder", do="switch", name="a", on=False)["folders"][0]["on"])
        self.task("sync")
        self.assertEqual(self.sync()["last_sync"], None)
        self.assertEqual(self.sync()["state"], "pending", "looked at, not synced")


if __name__ == "__main__":
    unittest.main()
