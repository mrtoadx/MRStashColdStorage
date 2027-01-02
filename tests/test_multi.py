"""Several folders in one storage: the list, moves between them, and what Sanitize, Organize and a metadata sync do to files.
Temp folders and made-up names only."""
import json
import os
import shutil
import sys
import unittest
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path[:0] = [HERE, os.path.join(HERE, "..")]
import colddelta as cd  # noqa: E402
import coldstorage as cs  # noqa: E402
import MRStashColdStorage as plugin  # noqa: E402
import test_delta  # noqa: E402
from test_coldstorage import KEY, quiet  # noqa: E402

T = 1_700_000_000


class Env(test_delta.Env):
    """Folders a, b and c below the library folder; paths as in the storage: "a/x.mp4"."""

    def setUp(self):
        super().setUp()
        self.folders = []
        for name in "abc":
            os.mkdir(self.path(name))
            self.folders.append({"name": name, "path": self.path(name), "on": True})

    def cfg(self, **kw):
        return super().cfg(**dict({"folders": self.folders}, **kw))

    def fill(self):
        for name in "abc":
            for i in range(3):
                self.put(f"{name}/{i}.mp4", name.encode() * (100 + i), T)
        return self.run_mode("sync")

    def done(self, s):
        return s["uploaded"], s["downloaded"], s["moved"]


class FolderTests(Env):
    def test_one_storage_and_a_state_file_each(self):
        s = self.fill()
        self.assertEqual(self.done(s), (9, 0, 0))
        self.assertEqual([(f["name"], f["files"]) for f in s["stored_folders"]], [("a", 3), ("b", 3), ("c", 3)])
        self.assertEqual(len(self.manifest()), 9)
        state = cd.read_json(self.path(f"b/{cd.STATE_FILE}"))
        self.assertEqual(state["in_sync"], ["0.mp4", "1.mp4", "2.mp4"])
        self.assertEqual(self.run_mode("sync")["same"], 9)

    def test_back_up_and_restore_one(self):
        s = None
        for name in "ab":
            self.put(f"{name}/x", name.encode(), T)
        s = self.run_mode("upload", only=["b"])
        self.assertEqual((list(self.manifest()), [f["name"] for f in s["folders"]]), (["b/x"], ["b"]))
        self.run_mode("upload")
        self.rm("a/x", "b/x")
        self.assertEqual(self.run_mode("sync")["kept_cold"], 2)
        self.assertEqual(self.run_mode("download", only=["a"])["downloaded_to"], ["a"])
        self.assertEqual((self.here("a/x"), self.here("b/x")), (True, False))
        for only in (["nope"], [""]):
            with self.assertRaisesRegex(cs.ColdStorageError, "no folder"):
                self.run_mode("upload", only=only)

    def test_switched_off(self):
        self.folders[0]["on"] = False
        self.fill()
        self.assertEqual({r[0] for r in self.manifest()}, {"b", "c"})
        self.assertEqual(self.run_mode("upload", only=["a"])["uploaded"], 3)
        for f in self.folders:
            f["on"] = False
        with self.assertRaisesRegex(cs.ColdStorageError, "switched off"):
            self.run_mode("sync")
        self.assertEqual(self.compare().counts()["in_sync"]["files"], 9)

    def test_a_folder_that_isnt_there_doesnt_stop_the_others(self):
        self.fill()
        before = self.manifest()
        os.rename(self.path("a"), self.path("a") + ".off")
        self.put("b/new", b"n", T)
        for mode in ("sync", "upload", "download", "sync"):
            s = self.run_mode(mode)
            self.assertEqual(len(s["offline_folders"]), 1)
        self.assertEqual({r: e for r, e in self.manifest().items() if r[0] == "a"}, {r: e for r, e in before.items() if r[0] == "a"})
        self.assertIn("b/new", self.manifest())
        self.assertEqual(self.states()["a/0.mp4"], "blocked")
        self.assertFalse(os.path.exists(self.path("a")))
        with self.assertRaisesRegex(cs.ColdStorageError, "doesn't exist"):
            self.run_mode("sync", only=["a"])
        os.rename(self.path("a") + ".off", self.path("a"))
        self.assertEqual(self.run_mode("sync")["same"], 10)

    def test_an_empty_mount_point_is_never_filled_by_a_sync(self):
        self.fill()
        shutil.move(self.path("a"), self.tmp.name)
        os.mkdir(self.path("a"))
        for _ in range(3):
            s = self.run_mode("sync")
            self.assertEqual((s["downloaded"], s["empty_folders"]), (0, [os.path.realpath(self.path("a"))]))
            self.assertEqual(os.listdir(self.path("a")), [])
        self.assertEqual(self.run_mode("download", only=["a"])["downloaded"], 3)
        self.assertEqual(self.run_mode("sync")["same"], 9)

    def test_warnings_are_per_folder(self):
        for i in range(12):
            self.put(f"a/{i}", b"a%d" % i, T)
        self.fill()
        self.rm(*[f"a/{i}" for i in range(12)], "b/0.mp4")
        report = self.compare()
        self.assertEqual([(w["kind"], w["root"]) for w in report.data["warnings"]], [("share", "a")])
        self.assertEqual(self.act("delete", "b/0.mp4", report=report, drive_ok=False)["action_files"], 1)
        with self.assertRaisesRegex(cs.ColdStorageError, "may not be mounted"):
            self.act("delete", "a/1", drive_ok=False)

    def test_taken_off_the_list(self):
        self.fill()
        gone = self.folders.pop(0)
        self.assertEqual(self.run_mode("sync")["same"], 6)
        self.assertEqual(len(self.manifest()), 9)
        self.assertEqual(self.states()["a/0.mp4"], "unlisted")
        report = self.compare()
        ids = report.select(["unlisted"], folder="a")
        self.assertEqual(report.selection("restore", ids)["files"], 0)
        self.act("delete", "a/0.mp4", report=report)
        self.assertEqual(len(self.manifest()), 8)
        self.folders.append(gone)
        with self.assertRaisesRegex(cs.ColdStorageError, "compare again"):
            self.act("delete", "a/1.mp4", report=report)
        self.assertEqual(self.run_mode("sync")["uploaded"], 1)     # back in the list, as if nothing happened

    def test_nested_and_unusable(self):
        for folders in ([("a", "a"), ("d", "a/sub")], [("a", "a"), ("d", "a")], [("a", "a"), ("a", "b")],
                        [("x/y", "a")], [("..", "a")], [("", "a"), ("b", "b")]):
            os.makedirs(self.path("a/sub"), exist_ok=True)
            with self.assertRaises(cs.ColdStorageError, msg=folders):
                self.run_mode("sync", folders=[{"name": n, "path": self.path(p)} for n, p in folders])
        self.assertEqual(self.manifest(), {})


class MoveTests(Env):
    def test_between_folders(self):
        """Organize takes files of two folders into the third: nothing is uploaded again."""
        self.fill()
        ids = self.ids()
        self.mv("a/0.mp4", "c/Studio/0.mp4")
        self.mv("b/0.mp4", "c/Studio/renamed.mp4")
        self.assertEqual(self.states()["c/Studio/0.mp4"], "moved")
        self.assertEqual(self.done(self.run_mode("upload", only=["c"])), (0, 0, 2))
        self.assertEqual((self.ids()["c/Studio/0.mp4"], self.ids()["c/Studio/renamed.mp4"]), (ids["a/0.mp4"], ids["b/0.mp4"]))
        s = self.run_mode("sync")
        self.assertEqual((self.done(s), s["same"], s["kept_cold"]), ((0, 0, 0), 9, 0))

    def test_recorded_whichever_folder_runs(self):
        self.fill()
        self.mv("a/0.mp4", "b/from a.mp4")
        self.assertEqual(self.run_mode("sync", only=["a"])["moved"], 1)
        self.assertEqual(self.run_mode("sync", only=["b"])["same"], 4)
        self.assertEqual(self.run_mode("sync")["same"], 9)

    def test_a_folder_at_another_path(self):
        self.fill()
        os.rename(self.path("a"), self.path("elsewhere"))
        self.folders[0]["path"] = self.path("elsewhere")
        self.rm("elsewhere/1.mp4")
        s = self.run_mode("sync")
        self.assertEqual((self.done(s), s["same"], s["kept_cold"]), ((0, 0, 0), 8, 1))

    def test_offloaded_files_stay_cold_while_the_rest_is_organized(self):
        self.fill()
        self.rm("a/1.mp4")
        self.run_mode("sync")
        self.mv("a/0.mp4", "a/Studio/0.mp4")
        self.mv("a/2.mp4", "b/2 from a.mp4")
        for _ in range(3):
            s = self.run_mode("sync")
            self.assertEqual((s["downloaded"], s["uploaded"], s["kept_cold"]), (0, 0, 1))
        self.assertEqual(self.run_mode("download")["downloaded_paths"], ["a/1.mp4"])


class MetadataTests(Env):
    def setUp(self):
        super().setUp()
        self.put("a/48 _Tag.mp4", b"v" * 5000, T)
        self.put("a/48 _Tag.json", b'{"n": 1}', T)
        self.put("a/48 _Tag.en.srt", b"hello", T)
        self.run_mode("sync")

    def test_sidecar_moved_and_rewritten(self):
        """Renamed, organized into another folder, and its metadata synced, all before the next backup."""
        self.mv("a/48 _Tag.mp4", "b/Studio/48.mp4")
        self.mv("a/48 _Tag.en.srt", "b/Studio/48.en.srt")
        self.rm("a/48 _Tag.json")
        self.put("b/Studio/48.json", b'{"n": 2, "title": "longer"}', T + 900)
        row = next(r for r in self.compare().rows if r["path"].endswith(".json"))
        self.assertEqual((row["state"], row["from"]), ("changed_here", "a/48 _Tag.json"))
        s = self.run_mode("download")
        self.assertEqual(self.done(s), (0, 0, 0))
        self.assertFalse(self.here("a/48 _Tag.json"), "the old version isn't brought back")
        s = self.run_mode("sync")
        self.assertEqual((self.done(s), s["edited"], s["kept_cold"]), ((1, 0, 2), 1, 0))
        self.assertEqual(sorted(self.manifest()), ["b/Studio/48.en.srt", "b/Studio/48.json", "b/Studio/48.mp4"])
        self.assertEqual(len(self.objects()), 3, "no old version is left in the storage")
        self.assertEqual(self.run_mode("verify")["damaged"], [])
        self.rm("b/Studio/48.json")
        self.run_mode("download")
        self.assertEqual(self.read("b/Studio/48.json"), b'{"n": 2, "title": "longer"}')

    def test_sidecar_that_isnt_newer_is_left_to_the_plain_rules(self):
        self.mv("a/48 _Tag.mp4", "a/48.mp4")
        self.rm("a/48 _Tag.json")
        self.put("a/48.json", b"something older", T - 900)
        s = self.run_mode("sync")
        self.assertEqual((self.done(s), s["edited"], s["kept_cold"]), ((1, 0, 1), 0, 1))
        self.assertEqual(self.read("a/48.json"), b"something older")

    def test_sidecar_rewritten_in_place(self):
        self.put("a/48 _Tag.json", b'{"n": 2}', T + 900)        # the same size
        self.assertEqual(self.done(self.run_mode("sync")), (1, 0, 0))
        self.assertEqual(len(self.objects()), 3)

    def test_only_the_date_changed(self):
        ids = self.ids()
        os.utime(self.path("a/48 _Tag.mp4"), (T + 500, T + 500))
        os.utime(self.path("a/48 _Tag.json"), (T - 500, T - 500))
        p = self.run_mode("preview")
        self.assertEqual((p["upload"], p["download"], p["touched"], p["same"]), (0, 0, 2, 3))
        s = self.run_mode("sync")
        self.assertEqual((self.done(s), s["touched"]), ((0, 0, 0), 2))
        self.assertEqual(self.ids(), ids)
        self.assertEqual(os.stat(self.path("a/48 _Tag.json")).st_mtime, T - 500)
        self.assertEqual(self.run_mode("sync")["touched"], 0)

    def test_files_in_progress_arent_stored(self):
        for name in ("49.mp4.part", ".mrstash-keep-7", ".mrstash-7.part"):
            self.put(f"a/{name}", b"half", T)
        s = self.run_mode("sync")
        self.assertEqual((s["uploaded"], s["unfinished"]), (0, 1))


class EarlierVersionTests(Env):
    """A storage made by 1.3 or earlier: one folder, paths without a name."""

    def setUp(self):
        super().setUp()
        self.put("a/x.mp4", b"x" * 100, T)
        self.put("a/cold.mp4", b"c" * 100, T)
        self.run_mode("sync", folders=None, local_dir=self.path("a"))
        self.rm("a/cold.mp4")
        self.run_mode("sync", folders=None, local_dir=self.path("a"))
        self.assertEqual(sorted(self.manifest()), ["cold.mp4", "x.mp4"])

    def test_gets_names_and_keeps_objects_and_history(self):
        ids = self.ids()
        self.put("b/y.mp4", b"y", T)
        s = self.run_mode("preview", owner="a")
        self.assertEqual((s["same"], s["upload"], s["download"]), (1, 1, 0))
        self.assertEqual(sorted(self.manifest()), ["cold.mp4", "x.mp4"], "a preview writes nothing")
        s = self.run_mode("sync", owner="a")
        self.assertEqual((self.done(s), s["kept_cold"]), ((1, 0, 0), 1))
        self.assertEqual({k: v for k, v in self.ids().items() if k[0] == "a"}, {f"a/{k}": v for k, v in ids.items()})
        with self.assertRaisesRegex(cs.ColdStorageError, "holds folders with names"):
            self.run_mode("sync", folders=None, local_dir=self.path("a"))

    def test_refuses_to_guess(self):
        for owner, folders in (("", self.folders), (None, self.folders[1:2])):
            with self.assertRaisesRegex(cs.ColdStorageError, "earlier version"):
                self.run_mode("sync", owner=owner, folders=folders)
        self.assertEqual(self.run_mode("sync", owner="", folders=self.folders[:1])["same"], 1)

    def test_format_2_is_refused_by_the_check_earlier_versions_have(self):
        self.run_mode("sync", owner="a")
        data = json.loads(cs.unseal(KEY, cs.LocalStore(self.store).read(cs.MANIFEST)))
        self.assertNotEqual(data["format"], 1)


class PluginEnv(Env):
    """Env, run through the plugin's operations and tasks."""

    def setUp(self):
        super().setUp()
        for name, value in (("PRIVATE_DIR", os.path.join(self.tmp.name, "private")),
                            ("ASSETS_DIR", os.path.join(self.tmp.name, "assets")), ("log", quiet)):
            p = mock.patch.object(plugin, name, value)
            p.start()
            self.addCleanup(p.stop)
        self.raw = {"storage_path": self.store, "key_file": self.key_file, "other": 1}

    def op(self, mode, **args):
        return plugin.operate(mode, args, dict(self.raw), lambda new: (self.raw.clear(), self.raw.update(new)))

    def task(self, mode, **args):
        rc = plugin.run_task(mode, plugin.settings_to_cfg(self.raw), args=args)
        return rc, cd.read_json(os.path.join(plugin.ASSETS_DIR, plugin.STATUS_FILE))


class ListTests(PluginEnv):
    """The plugin's `folder` operation."""

    def names(self, d):
        return [f["name"] for f in d["folders"]], [f["name"] for f in d["others"]]

    def test_list_run_remove_and_add_back(self):
        os.makedirs(self.path("b/a"))
        self.put("a/x", b"x", T)
        self.put("b/a/y", b"y", T)
        self.op("folder", do="add", path=self.path("a") + "/")
        d = self.op("folder", do="add", path=self.path("b/a"))
        self.assertEqual(self.names(d), (["a", "a 2"], []))
        self.assertEqual(self.raw["other"], 1)
        rc, st = self.task("upload", folders=["a 2"])
        self.assertEqual((rc, st["summary"]["uploaded"]), (0, 1))
        self.task("upload")
        self.assertEqual([(f["files"], f["bytes"], f["here"]) for f in self.op("settings")["folders"]], [(1, 1, True)] * 2)
        d = self.op("folder", do="remove", name="a")
        self.assertEqual(self.names(d), (["a 2"], ["a"]))
        os.makedirs(self.path("c/a"))
        d = self.op("folder", do="add", path=self.path("c/a"))
        self.assertEqual(d["name"], "a 3", "another folder never gets a stored folder's name by accident")
        d = self.op("folder", do="add", path=self.path("a"))
        self.assertEqual((d["name"], self.names(d)[1]), ("a", []), "the same folder gets its files back")
        self.assertEqual(self.task("sync")[1]["summary"]["same"], 2)

    def test_a_new_stash(self):
        self.put("a/x", b"x", T)
        self.op("folder", do="add", path=self.path("a"))
        self.task("upload")
        shutil.rmtree(plugin.PRIVATE_DIR)
        self.raw.pop("folders")
        self.assertEqual(self.task("check")[0], 0)           # works without a folder, and finds out what's stored
        self.assertEqual(self.names(self.op("settings")), ([], ["a"]))
        os.mkdir(self.path("new place"))
        self.op("folder", do="add", name="a", path=self.path("new place"))
        self.assertEqual(self.task("download", folders=["a"])[1]["summary"]["downloaded"], 1)
        self.assertTrue(self.here("new place/x"))

    def test_from_an_earlier_version(self):
        self.put("a/x", b"x", T)
        self.run_mode("sync", folders=None, local_dir=self.path("a"))
        self.raw["local_dir"] = self.path("a")
        self.assertEqual(self.names(self.op("settings")), (["a"], []))
        self.op("folder", do="add", path=self.path("b"))
        os.rename(self.path("a"), self.path("moved"))
        self.op("folder", do="path", name="a", path=self.path("moved"))
        rc, st = self.task("sync")
        self.assertEqual((rc, st["summary"]["same"], st["summary"]["downloaded"]), (0, 1, 0))
        self.assertEqual(list(self.manifest()), ["a/x"])

    def test_refused(self):
        self.op("folder", do="add", path=self.path("a"))
        before = dict(self.raw)
        for args, why in (({"do": "add", "path": "a"}, "full path"), ({"do": "add", "path": self.path("nope")}, "can't see"),
                          ({"do": "add", "path": self.local}, "inside"), ({"do": "add", "path": self.path("a")}, "twice"),
                          ({"do": "add", "path": self.store}, "contain each other"), ({"do": "add"}, "full path"),
                          ({"do": "add", "path": self.path("b"), "name": "nope"}, "no files"),
                          ({"do": "switch", "name": "nope"}, "isn't in the list"), ({"do": "x", "name": "a"}, "unknown")):
            with self.assertRaisesRegex(cs.ColdStorageError, why, msg=args):
                self.op("folder", **args)
        self.assertEqual(self.raw, before)
        for folders in ("a", [], ["nope"], [5]):
            self.assertEqual(self.task("upload", folders=folders)[0], 1, folders)
        self.raw["folders"] = "{broken"
        with self.assertRaisesRegex(cs.ColdStorageError, "damaged"):
            self.op("settings")

    def test_compare_by_folder(self):
        self.put("a/x", b"x", T)
        self.put("b/y", b"y", T)
        for n in "ab":
            self.op("folder", do="add", path=self.path(n))
        self.task("compare")
        d = self.op("compare_rows", folder="b")
        self.assertEqual(([r["path"] for r in d["rows"]], d["folders"], d["counts"]["new_here"]["files"]), (["b/y"], ["a", "b"], 1))
        self.op("folder", do="remove", name="a")
        self.assertEqual(self.op("compare_rows"), {"report": None})

    def test_scan_after_restore_only_where_files_came_back(self):
        for n in "ab":
            self.put(f"{n}/x", n.encode(), T)
            self.op("folder", do="add", path=self.path(n))
        self.task("upload")
        self.rm("b/x")
        with mock.patch.object(plugin, "graphql_query", return_value={"data": {"metadataScan": "1"}}) as q:
            plugin.run_task("download", plugin.settings_to_cfg(self.raw), "http://stash", "key")
        self.assertEqual(q.call_args[0][3], {"paths": [os.path.realpath(self.path("b"))]})


if __name__ == "__main__":
    unittest.main()
