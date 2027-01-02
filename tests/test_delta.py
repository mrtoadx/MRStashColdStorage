"""What differs between the folder and the storage: deletions that stay cold, following moves, the comparison and the
actions on a selection. Temp folders and made-up names only."""
import io
import json
import os
import shutil
import stat
import sys
import time
import unittest
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path[:0] = [HERE, os.path.join(HERE, "..")]
import colddelta as cd  # noqa: E402
import coldstorage as cs  # noqa: E402
import MRStashColdStorage as plugin  # noqa: E402
import test_coldstorage  # noqa: E402
from test_coldstorage import KEY, quiet  # noqa: E402

T = 1_700_000_000


class Env(test_coldstorage.Env):
    def setUp(self):
        super().setUp()
        self.report = os.path.join(self.tmp.name, "compare.json")

    def cfg(self, **kw):
        return super().cfg(**dict({"report_file": self.report}, **kw))

    def path(self, rel):
        return os.path.join(self.local, *rel.split("/"))

    def rm(self, *rels):
        for rel in rels:
            os.unlink(self.path(rel))

    def mv(self, old, new, mtime=None):
        os.makedirs(os.path.dirname(self.path(new)), exist_ok=True)
        os.replace(self.path(old), self.path(new))
        if mtime:
            os.utime(self.path(new), (mtime, mtime))

    def here(self, rel):
        return os.path.exists(self.path(rel))

    def manifest(self):
        return cs.Manifest(self.store, KEY).load().files

    def objects(self):
        return {n for n in self.storage_names() if len(n) == 32}

    def ids(self):
        return {rel: e["id"] for rel, e in self.manifest().items()}

    def compare(self, **kw):
        self.run_mode("compare", **kw)
        return cd.Report.load(self.report)

    def states(self, **kw):
        return {r["path"]: r["state"] for r in self.compare(**kw).rows}

    def act(self, action, *paths, report=None, drive_ok=True, confirmed=True, **kw):
        report = report or self.compare()
        ids = [i for i, r in enumerate(report.rows) if r["path"] in paths]
        self.assertEqual(len(ids), len(paths))
        return cs.run(self.cfg(**kw), action, log=quiet, zfs=cs.Zfs(runner=self.zfs),
                      selection=json.loads(json.dumps(report.selection(action, ids))), confirmed=confirmed, drive_ok=drive_ok)

    def drop_state(self):
        os.unlink(self.path(cd.STATE_FILE))

    def snapshot(self):
        out = {}
        for top in (self.local, self.store):
            for d, _, names in os.walk(top):
                for n in names:
                    with open(os.path.join(d, n), "rb") as f:
                        out[os.path.join(d, n)] = (f.read(), os.stat(os.path.join(d, n)).st_mtime_ns)
        return out


class OffloadTests(Env):
    """A file deleted here stays storage-only until it's restored."""

    def setUp(self):
        super().setUp()
        self.put("a.mkv", b"a" * 1000, T)
        self.put("b.mkv", b"b" * 2000, T)
        self.run_mode("sync")
        self.rm("a.mkv")

    def assert_cold(self, s):
        self.assertEqual((s["kept_cold"], s["downloaded"]), (1, 0))
        self.assertFalse(self.here("a.mkv"))

    def test_through_any_number_of_syncs(self):
        for _ in range(5):
            self.assert_cold(self.run_mode("sync"))
        self.assertEqual(self.run_mode("download")["downloaded"], 1)
        self.assertEqual(self.read("a.mkv"), b"a" * 1000)
        self.rm("a.mkv")                                   # and again after a restore
        for _ in range(3):
            self.assert_cold(self.run_mode("sync"))

    def test_upload_runs_in_between(self):
        for mode in ("upload", "upload", "sync", "upload", "sync"):
            s = self.run_mode(mode)
            self.assertFalse(self.here("a.mkv"), mode)
        self.assert_cold(s)

    def test_failed_download_keeps_it_cold(self):
        with mock.patch.object(cs.Syncer, "download", side_effect=OSError("no")):
            self.assertEqual(len(self.run_mode("download")["errors"]), 1)
        for _ in range(3):
            self.assert_cold(self.run_mode("sync"))

    def test_runs_with_errors(self):
        self.put("c.mkv", b"c", T)
        with mock.patch.object(cs.Syncer, "upload", side_effect=cs.ColdStorageError("not enough room")):
            s = self.run_mode("sync")
        self.assertEqual(len(s["errors"]), 1)
        self.assert_cold(s)
        for _ in range(2):
            self.assert_cold(self.run_mode("sync"))

    def test_a_run_that_dies_remembers_what_it_synced(self):
        self.put("c.mkv", b"c", T)
        real = cs.Syncer.upload

        def then_die(s, rel, lo):
            real(s, rel, lo)
            raise KeyboardInterrupt
        with mock.patch.object(cs.Syncer, "upload", then_die), self.assertRaises(KeyboardInterrupt):
            self.run_mode("sync")
        state = cd.State(self.local)
        self.assertEqual(state.history("a.mkv"), "deleted")
        # c was uploaded but the run never got to note it: in the manifest all the same
        self.assertEqual(self.states()["c.mkv"], "in_sync")

    def test_manifest_save_failing_doesnt_lose_history(self):
        with mock.patch.object(cs.Manifest, "save", side_effect=OSError("NAS gone")), self.assertRaises(OSError):
            self.run_mode("sync")
        self.assert_cold(self.run_mode("sync"))

    def test_lost_state_says_unknown_and_an_upload_doesnt_change_that(self):
        self.run_mode("sync")
        self.drop_state()
        self.assertEqual(self.states(), {"a.mkv": "unknown", "b.mkv": "in_sync"})
        self.assertFalse(cd.Report.load(self.report).data["history_known"])
        self.run_mode("upload")
        self.assertEqual(self.states()["a.mkv"], "unknown")
        self.assertTrue(self.run_mode("preview")["download"], "like a new Stash: a sync downloads it")
        self.act("keep", "a.mkv")                          # unless the user says so first
        for _ in range(3):
            self.assert_cold(self.run_mode("sync"))

    def test_damaged_state_counts_as_lost(self):
        with open(self.path(cd.STATE_FILE), "w") as f:
            f.write("{nope")
        self.assertEqual(self.states()["a.mkv"], "unknown")

    def test_version_1_state(self):
        with open(self.path(cd.STATE_FILE), "w") as f:
            json.dump({"in_sync": ["a.mkv", "b.mkv"], "saved": 1}, f)
        self.assertEqual(self.states()["a.mkv"], "deleted")
        self.assert_cold(self.run_mode("sync"))
        self.assert_cold(self.run_mode("sync"))
        with open(self.path(cd.STATE_FILE), "w") as f:     # written by 1.2 one sync after the deletion
            json.dump({"in_sync": ["b.mkv"], "saved": 1}, f)
        self.assertEqual(self.states()["a.mkv"], "unknown")

    def test_newer_state_is_refused(self):
        with open(self.path(cd.STATE_FILE), "w") as f:
            json.dump({"version": 3}, f)
        with self.assertRaisesRegex(cs.ColdStorageError, "newer version"):
            self.run_mode("sync")


class StateTests(Env):
    def test_every_state(self):
        for n in ("same", "changed", "older", "conflict", "moving", "gone", "kept"):
            self.put(f"d/{n}", n.encode() * 50, T)
        self.run_mode("sync")
        self.rm("d/gone", "d/kept")
        self.act("keep", "d/kept")
        self.put("d/changed", b"x" * 9, T + 100)
        self.put("d/older", b"y" * 9, T - 100)
        self.put("d/conflict", b"z" * 9, T)
        self.put("d/fresh", b"f", T)
        self.mv("d/moving", "e/moved")
        m = cs.Manifest(self.store, KEY).load()            # another machine stored this
        m.files["d/other"] = dict(m.files["d/same"], id="ab" * 16, size=5, sha256="0" * 64)
        m.save()
        self.assertEqual(self.states(), {
            "d/same": "in_sync", "d/changed": "changed_here", "d/older": "newer_there", "d/conflict": "conflict",
            "e/moved": "moved", "d/gone": "deleted", "d/kept": "kept", "d/fresh": "new_here", "d/other": "storage_new"})
        report = cd.Report.load(self.report)
        self.assertEqual(report.counts()["moved"], {"files": 1, "bytes": 300})
        self.assertEqual([r["from"] for r in report.rows if r["state"] == "moved"], ["d/moving"])

    def test_compare_and_preview_change_nothing(self):
        self.put("a", b"a" * 10, T)
        self.put("b", b"b" * 10, T)
        self.run_mode("sync")
        self.rm("a")
        self.mv("b", "c")
        before = self.snapshot()
        self.run_mode("compare")
        self.run_mode("preview")
        self.assertEqual(self.snapshot(), before)
        self.assertEqual(stat.S_IMODE(os.stat(self.report).st_mode), 0o600)

    def test_compare_leaves_an_empty_storage_empty(self):
        self.put("a", b"a")
        self.assertEqual(self.states(), {"a": "new_here"})
        self.assertEqual(os.listdir(self.store), [])

    def test_first_noticed(self):
        self.put("a", b"a", T)
        self.put("b", b"b", T)
        self.run_mode("sync")
        self.rm("a")

        def since():
            return [r["since"] for r in cd.Report.load(self.report).rows if r["state"] == "deleted"]
        now = int(time.time())
        with mock.patch.object(cd.time, "time", lambda: now + 100):
            self.compare()
            self.assertEqual(since(), [now + 100])
        with mock.patch.object(cd.time, "time", lambda: now + 500):
            self.compare()
            self.assertEqual(since(), [now + 100])
            self.run_mode("sync")
        with mock.patch.object(cd.time, "time", lambda: now + 900):
            self.compare()
            self.assertEqual(since(), [now + 100])
            self.run_mode("download")
            self.rm("a")
        with mock.patch.object(cd.time, "time", lambda: now + 1500):
            self.compare()
            self.assertEqual(since(), [now + 1500])

    def test_names_that_arent_utf8(self):
        with open(os.path.join(os.fsencode(self.local), b"x\xff"), "wb") as f:
            f.write(b"x")
        self.run_mode("sync")
        os.unlink(os.path.join(os.fsencode(self.local), b"x\xff"))
        self.assertEqual(list(self.states().values()), ["deleted"])
        self.assertEqual(self.run_mode("sync")["kept_cold"], 1)


class MoveTests(Env):
    def sync_all(self, files):
        for rel, data in files.items():
            self.put(rel, data, T)
        self.run_mode("sync")
        return self.ids()

    def assert_settled(self, files):
        """Everything here is stored, can be read back, and there's nothing left to do."""
        self.assertEqual(sorted(self.manifest()), sorted(files))
        self.assertEqual(self.run_mode("verify")["damaged"], [])
        s = self.run_mode("check")
        self.assertEqual((s["orphans"], s["missing_objects"]), (0, 0))
        s = self.run_mode("sync")
        self.assertEqual((s["uploaded"], s["downloaded"], s["moved"], s["same"]), (0, 0, 0, len(files)))
        for rel, data in files.items():
            self.assertEqual(self.read(rel), data)
        shutil.rmtree(self.local)
        os.makedirs(self.local)
        self.run_mode("download")
        for rel, data in files.items():
            self.assertEqual(self.read(rel), data)

    def test_rename_keeps_the_object(self):
        ids = self.sync_all({"a/one.mp4": b"1" * 500, "a/two.mp4": b"2" * 500, "b.txt": b"b"})
        self.mv("a/one.mp4", "z/Renamed.mp4", T + 5000)    # across drives: another mtime
        s = self.run_mode("preview")
        self.assertEqual((s["moves"], s["upload"], s["same"]), (["a/one.mp4 -> z/Renamed.mp4"], 0, 2))
        self.assertEqual(sorted(self.manifest()), sorted(ids), "a preview changes nothing")
        with mock.patch.object(cs.Syncer, "upload", side_effect=AssertionError("uploaded")):
            s = self.run_mode("sync")
        self.assertEqual((s["moved"], s["uploaded"], s["kept_cold"], s["errors"]), (1, 0, 0, []))
        self.assertEqual(self.ids(), {"z/Renamed.mp4": ids["a/one.mp4"], "a/two.mp4": ids["a/two.mp4"], "b.txt": ids["b.txt"]})
        self.assertEqual(self.manifest()["z/Renamed.mp4"]["mtime_ns"], (T + 5000) * 10 ** 9)
        self.assert_settled({"z/Renamed.mp4": b"1" * 500, "a/two.mp4": b"2" * 500, "b.txt": b"b"})

    def test_folder_rename_with_identical_files_in_it(self):
        ids = self.sync_all({"old/a.jpg": b"same", "old/b.jpg": b"same", "old/c.jpg": b"diff", "old/sub/a.jpg": b"same"})
        os.rename(self.path("old"), self.path("new"))
        s = self.run_mode("upload")
        self.assertEqual((s["moved"], s["uploaded"]), (4, 0))
        self.assertEqual(set(self.ids().values()), set(ids.values()))
        self.assertEqual(self.ids()["new/b.jpg"], ids["old/b.jpg"])
        self.assert_settled({"new/a.jpg": b"same", "new/b.jpg": b"same", "new/c.jpg": b"diff", "new/sub/a.jpg": b"same"})

    def test_a_copy_is_not_a_move(self):
        ids = self.sync_all({"a": b"data"})
        self.put("copy", b"data", T)
        s = self.run_mode("sync")
        self.assertEqual((s["moved"], s["uploaded"]), (0, 1))
        self.assertEqual(self.ids()["a"], ids["a"])
        self.assert_settled({"a": b"data", "copy": b"data"})

    def test_a_copy_of_a_file_whose_date_changed_is_not_a_move(self):
        self.sync_all({"a": b"data"})
        self.put("a", b"data", T + 50)
        self.put("copy", b"data", T)
        self.assertEqual(self.run_mode("preview")["moved"], 0)
        self.run_mode("sync")
        self.assert_settled({"a": b"data", "copy": b"data"})

    def test_ambiguous_uploads_and_keeps_the_old_object(self):
        ids = self.sync_all({"a": b"data"})
        self.mv("a", "x")
        self.put("y", b"data", T)
        s = self.run_mode("sync")
        self.assertEqual((s["moved"], s["uploaded"], s["kept_cold"]), (0, 2, 1))
        self.assertEqual(self.ids()["a"], ids["a"])
        self.assertEqual(self.states(), {"a": "deleted", "x": "in_sync", "y": "in_sync"})

    def test_two_deleted_twins_and_one_new_file(self):
        ids = self.sync_all({"a": b"data", "b": b"data", "stay": b"s"})
        self.mv("a", "x")
        self.rm("b")
        s = self.run_mode("sync")
        self.assertEqual((s["moved"], s["uploaded"], s["kept_cold"]), (0, 1, 2))
        self.assertEqual({r: self.ids()[r] for r in ids}, ids)

    def test_same_size_but_other_content(self):
        self.sync_all({"a": b"data", "stay": b"s"})
        self.rm("a")
        self.put("x", b"atad", T)
        self.assertEqual(self.run_mode("sync")["moved"], 0)
        self.assertEqual(self.states(), {"a": "deleted", "stay": "in_sync", "x": "in_sync"})

    def test_rename_and_a_new_file_under_the_old_name(self):
        for when in (T - 900, T + 900):
            with self.subTest(when=when):
                ids = self.sync_all({"a": b"data"})
                self.mv("a", "b")
                self.put("a", b"something else", when)
                s = self.run_mode("sync")
                self.assertEqual((s["moved"], s["uploaded"], s["downloaded"]), (1, 1, 0))
                self.assertEqual(self.ids()["b"], ids["a"])
                self.assert_settled({"a": b"something else", "b": b"data"})
                self.rm("a", "b")
                for rel in ("a", "b"):
                    self.act("delete", rel)

    def test_rename_then_edit_is_a_new_file(self):
        ids = self.sync_all({"a": b"data", "stay": b"s"})
        self.mv("a", "b")
        self.put("b", b"data, edited", T + 9)
        s = self.run_mode("sync")
        self.assertEqual((s["moved"], s["uploaded"], s["kept_cold"]), (0, 1, 1))
        self.assertEqual(self.ids()["a"], ids["a"])

    def test_chain(self):
        ids = self.sync_all({"a": b"aaa", "b": b"bbb", "c": b"cc"})
        self.put("a", b"aaa", T)
        self.mv("c", "d")
        self.mv("b", "c", T - 50)
        self.mv("a", "b", T + 50)
        s = self.run_mode("sync")
        self.assertEqual((s["moved"], s["uploaded"], s["downloaded"]), (3, 0, 0))
        self.assertEqual(self.ids(), {"b": ids["a"], "c": ids["b"], "d": ids["c"]})
        self.assert_settled({"b": b"aaa", "c": b"bbb", "d": b"cc"})

    def test_swap(self):
        ids = self.sync_all({"a": b"first", "stay": b"s"})
        self.put("b", b"other one", T + 1000)
        self.run_mode("sync")
        ids = self.ids()
        self.mv("a", "tmp")
        self.mv("b", "a")
        self.mv("tmp", "b")
        self.assertEqual(self.states(), {"a": "moved", "b": "moved", "stay": "in_sync"})
        s = self.run_mode("sync")
        self.assertEqual((s["moved"], s["uploaded"], s["downloaded"]), (2, 0, 0))
        self.assertEqual(self.ids(), {"a": ids["b"], "b": ids["a"], "stay": ids["stay"]})
        self.assert_settled({"a": b"other one", "b": b"first", "stay": b"s"})

    def test_moved_over_another_stored_file(self):
        self.put("old", b"old file", T - 5000)
        self.sync_all({"new": b"the newer one"})
        self.mv("old", "new")                              # its date is older than what's stored as "new"
        s = self.run_mode("sync")
        self.assertEqual((s["moved"], s["uploaded"], s["downloaded"]), (0, 0, 0))
        self.assertIn("old was moved over this name", dict(s["skipped_detail"])["new"])
        self.assertEqual(self.read("new"), b"old file")
        self.assertEqual(self.states(), {"new": "conflict", "old": "deleted"})

    def test_download_never_rewrites_stored_paths(self):
        ids = self.sync_all({"a": b"data", "b": b"bb"})
        self.mv("a", "x")
        self.rm("b")
        s = self.run_mode("download")
        self.assertEqual((s["downloaded_paths"], s["moved"]), (["b"], 0))
        self.assertIn("moved here to x", dict(s["skipped_detail"])["a"])
        self.assertEqual(self.ids(), ids)
        self.assertEqual(self.run_mode("sync")["moved"], 1, "the next sync still follows it")

    def test_hashes_only_candidates(self):
        self.sync_all({"a": b"data", "b": b"other size"})
        self.put("new", b"no stored file has this size", T)
        self.put("b", b"yet ANOTHER size", T + 50)
        with mock.patch.object(cd.Hasher, "sha256", side_effect=AssertionError("hashed")):
            self.run_mode("preview")
            self.rm("a")
            self.run_mode("preview")

    def test_hash_cache(self):
        cache = os.path.join(self.tmp.name, "hashes.json")
        self.sync_all({"a": b"data", "stay": b"s"})
        self.mv("a", "x")
        self.run_mode("compare", hash_cache=cache)
        self.assertEqual(stat.S_IMODE(os.stat(cache).st_mode), 0o600)
        with mock.patch.object(cd.hashlib, "sha256", side_effect=AssertionError("read again")):
            cd.Hasher(cd.Roots([("", self.local)]), cache).sha256("x", (4, T * 10 ** 9))
        self.put("x", b"atad", T)                          # same size and mtime, but ctime tells
        self.assertEqual(self.run_mode("preview", hash_cache=cache)["moved"], 0)

    def test_unreadable_candidate_is_left_alone(self):
        self.put("b", b"old", T - 100)
        self.sync_all({"a": b"data"})
        self.put("b", b"what", T - 200)                    # older than the stored one: would be replaced
        self.rm("a")

        def fail(hasher, rel, lo):
            hasher.failed[rel] = "couldn't be read"
        with mock.patch.object(cd.Hasher, "sha256", fail):
            s = self.run_mode("sync")
        self.assertEqual((s["moved"], s["downloaded"]), (0, 0))
        self.assertEqual(self.read("b"), b"what")

    def test_moved_by_another_machine(self):
        """Two machines on one storage: the second one doesn't undo the first one's move."""
        ids = self.sync_all({"a": b"data", "stay": b"s"})
        other = os.path.join(self.tmp.name, "library", "second")
        os.makedirs(other)
        self.run_mode("download", local_dir=other)
        self.mv("a", "x")
        self.run_mode("sync")
        for _ in range(3):
            s = self.run_mode("sync", local_dir=other)
            self.assertEqual((s["moved"], s["uploaded"], s["downloaded"]), (0, 0, 0))
            self.assertIn("moved to x in the storage", dict(s["skipped_detail"])["a"])
        self.assertEqual(self.ids()["x"], ids["a"])
        self.assertEqual(self.states(local_dir=other), {"a": "moved_there", "x": "moved_there", "stay": "in_sync"})
        os.rename(os.path.join(other, "a"), os.path.join(other, "x"))
        self.assertEqual(self.run_mode("sync", local_dir=other)["same"], 2)


class ActionTests(Env):
    def setUp(self):
        super().setUp()
        for n in "abcdefgh":
            self.put(f"d/{n}", n.encode() * 100, T)
        self.run_mode("sync")
        self.rm("d/a", "d/b", "d/c")

    def test_delete(self):
        before = self.objects()
        ids = self.ids()
        s = self.act("delete", "d/a", "d/b", drive_ok=False)
        self.assertEqual((s["action_files"], s["action_bytes"], s["not_done"], s["left_objects"]), (2, 200, 0, 0))
        self.assertEqual(before - self.objects(), {ids["d/a"], ids["d/b"]})
        self.assertNotIn("d/a", self.manifest())
        # the previous manifest doesn't name them either
        prev = json.loads(cs.unseal(KEY, cs.LocalStore(self.store).read(cs.MANIFEST_PREV)))
        self.assertEqual(sorted(prev["files"]), sorted(self.manifest()))
        self.assertEqual({r["path"]: r["state"] for r in cd.Report.load(self.report).rows}["d/c"], "deleted")
        self.assertEqual(self.run_mode("check")["orphans"], 0)
        self.assertEqual(self.run_mode("sync")["downloaded"], 0)

    def test_manifest_is_saved_before_objects_go(self):
        seen = []
        real = cs.LocalStore.unlink

        def unlink(store, rel):
            if rel.startswith(cs.OBJECTS):
                seen.append("d/a" in self.manifest())
            real(store, rel)
        with mock.patch.object(cs.LocalStore, "unlink", unlink):
            self.act("delete", "d/a")
        self.assertEqual(seen, [False])

    def test_objects_that_wont_go_are_counted(self):
        def unlink(store, rel, real=cs.LocalStore.unlink):
            if rel.startswith(cs.OBJECTS):
                raise PermissionError("no")
            real(store, rel)
        with mock.patch.object(cs.LocalStore, "unlink", unlink):
            self.assertEqual(self.act("delete", "d/a")["left_objects"], 1)
        self.assertEqual(self.run_mode("cleanup")["removed_orphans"], 1)

    def test_delete_needs_confirmation_and_a_selection(self):
        with self.assertRaisesRegex(cs.ColdStorageError, "wasn't confirmed"):
            self.act("delete", "d/a", confirmed=False)
        with self.assertRaisesRegex(cs.ColdStorageError, "nothing was selected"):
            self.run_mode("delete")
        self.assertIn("d/a", self.manifest())

    def test_only_allowed_states(self):
        report = self.compare()
        rows = {r["path"]: i for i, r in enumerate(report.rows)}
        for action in ("delete", "keep", "restore"):
            got = report.selection(action, rows.values())
            self.assertEqual(([r["path"] for r in got["rows"]], got["ignored"]), (["d/a", "d/b", "d/c"], 5))
        forged = report.selection("delete", rows.values())     # a local file never gets its stored copy deleted
        forged["rows"] = [dict(r) for r in report.rows]
        s = cs.run(self.cfg(), "delete", log=quiet, zfs=cs.Zfs(runner=self.zfs), selection=forged, confirmed=True)
        self.assertEqual((s["action_files"], s["not_done"]), (3, 5))
        self.assertEqual(len(self.manifest()), 5)

    def test_rechecked_when_it_runs(self):
        report = self.compare()
        self.put("d/a", b"a" * 100, T)                     # back
        m = cs.Manifest(self.store, KEY).load()            # stored again by another machine
        m.files["d/b"] = dict(m.files["d/b"], id="ab" * 16)
        m.save()
        for action in ("delete", "keep", "restore"):
            s = self.act(action, "d/a", "d/b", report=report)
            self.assertEqual((s["action_files"], s["not_done"]), (0, 2), action)
            why = dict(s["skipped_detail"])
            self.assertIn("back in the local folder", why["d/a"])
            self.assertIn("stored again", why["d/b"])
        self.assertIn("d/a", self.manifest())

    def test_deleted_from_storage_meanwhile_or_moved_here(self):
        report = self.compare()
        self.act("delete", "d/a")
        self.put("e/back", b"b" * 100, T)
        s = self.act("delete", "d/a", "d/b", report=report)
        why = dict(s["skipped_detail"])
        self.assertIn("no longer in the storage", why["d/a"])
        self.assertIn("it's here as e/back", why["d/b"])

    def test_another_folder_or_storage(self):
        report = self.compare()
        other = os.path.join(self.tmp.name, "library", "second")
        os.makedirs(other)
        with self.assertRaisesRegex(cs.ColdStorageError, "folders to store have changed"):
            self.act("delete", "d/a", report=report, local_dir=other)
        report.data["storage"] = "/elsewhere"
        with self.assertRaisesRegex(cs.ColdStorageError, "storage has changed"):
            self.act("delete", "d/a", report=report)

    def test_keep(self):
        s = self.act("keep", "d/a")
        self.assertEqual(s["action_files"], 1)
        for _ in range(3):
            self.assertEqual(self.run_mode("sync")["kept_cold"], 3)
        states = self.states()
        self.assertEqual((states["d/a"], states["d/b"]), ("kept", "deleted"))
        self.act("restore", "d/a")                         # restored, then deleted again: a new deletion
        self.rm("d/a")
        self.assertEqual(self.states()["d/a"], "deleted")

    def test_restore_only_the_selected(self):
        s = self.act("restore", "d/b")
        self.assertEqual((s["downloaded"], s["downloaded_paths"]), (1, ["d/b"]))
        self.assertEqual(self.read("d/b"), b"b" * 100)
        self.assertEqual(os.stat(self.path("d/b")).st_mtime, T)
        self.assertFalse(self.here("d/a"))
        self.assertEqual(self.states()["d/b"], "in_sync")

    def test_restore_checks_sum_and_room(self):
        obj = cs.object_path(self.store, self.ids()["d/a"])
        with open(obj, "r+b") as f:
            f.truncate(10)
        s = self.act("restore", "d/a", "d/b")
        self.assertEqual((len(s["errors"]), s["downloaded_paths"]), (1, ["d/b"]))
        self.assertFalse(self.here("d/a"))
        with mock.patch.object(cs, "_free", return_value=10):
            s = self.act("restore", "d/c")
        self.assertIn("not enough room", s["errors"][0][1])

    def test_restore_newer_version_unless_changed_here(self):
        self.put("d/d", b"older", T - 100)
        report = self.compare()
        self.put("d/d", b"edited since", T + 100)
        s = self.act("restore", "d/d", report=report)
        self.assertIn("changed here", dict(s["skipped_detail"])["d/d"])
        self.put("d/d", b"older", T - 100)
        self.assertEqual(self.act("restore", "d/d")["downloaded"], 1)
        self.assertEqual(self.read("d/d"), b"d" * 100)

    def test_actions_take_the_storage_lock(self):
        report = self.compare()
        with cs.StorageSession(self.cfg(), self.key_file, zfs=cs.Zfs(runner=self.zfs), log=quiet):
            for action in ("delete", "keep", "restore"):
                with self.assertRaisesRegex(cs.ColdStorageError, "another sync is running"):
                    self.act(action, "d/a", report=report)

    def test_objects_named_by_an_older_manifest(self):
        old = cs.LocalStore(self.store).read(cs.MANIFEST)
        self.act("delete", "d/a")
        cs.LocalStore(self.store).write(cs.MANIFEST, old)  # put back from a snapshot
        self.assertEqual(self.run_mode("check")["missing_objects"], 1)
        s = self.act("restore", "d/a", "d/b")
        self.assertEqual((len(s["errors"]), s["downloaded"]), (1, 1))


class DriveTests(Env):
    def setUp(self):
        super().setUp()
        for i in range(30):
            self.put(f"one/{i}", b"1%d" % i, T)
            self.put(f"two/{i}", b"2%d" % i, T)
        self.put("top", b"t", T)
        self.run_mode("sync")

    def kinds(self):
        return [(w["kind"], w.get("folder"), w["files"]) for w in self.compare().data["warnings"]]

    def test_a_folder_is_gone(self):
        self.assertEqual(self.kinds(), [])
        shutil.move(self.path("one"), self.tmp.name)
        os.mkdir(self.path("one"))                         # an empty mount point
        self.assertEqual(self.kinds(), [("share", None, 30), ("folder", "one", 30)])
        with self.assertRaisesRegex(cs.ColdStorageError, "may not be mounted"):
            self.act("delete", "one/3", drive_ok=False)
        self.assertEqual(len(self.manifest()), 61)
        self.assertTrue(self.run_mode("sync")["drive_warning"])
        self.assertEqual(self.act("delete", "one/3")["action_files"], 1)
        self.act("keep", *[f"one/{i}" for i in range(30) if i != 3])
        self.assertEqual(self.kinds(), [], "decided on, so nothing to warn about")

    def test_a_drive_going_away_after_the_comparison(self):
        self.rm("one/1")
        report = self.compare()
        self.assertEqual(report.data["warnings"], [])
        shutil.move(self.path("two"), self.tmp.name)
        for drive_ok in (False, True):
            with self.assertRaisesRegex(cs.ColdStorageError, "compare again"):
                self.act("delete", "one/1", report=report, drive_ok=drive_ok)

    def test_whole_folder_empty_with_its_state_file(self):
        shutil.rmtree(self.local)
        os.mkdir(self.local)
        self.assertEqual(self.kinds()[0], ("all", None, 61))
        self.assertEqual(set(self.states().values()), {"unknown"})

    def test_a_renamed_folder_is_no_warning(self):
        os.rename(self.path("one"), self.path("uno"))
        self.assertEqual(self.kinds(), [])

    def test_few_deletions_are_no_warning(self):
        self.rm("one/1", "two/2", "top")
        self.assertEqual(self.kinds(), [])

    def test_linked_folder(self):
        away = os.path.join(self.tmp.name, "away")
        shutil.move(self.path("one"), away)
        os.symlink(away, self.path("one"))
        report = self.compare()
        self.assertEqual(report.data["linked"], ["one"])
        self.assertEqual({r["state"] for r in report.rows if r["path"].startswith("one/")}, {"blocked"})
        logs = []
        s = cs.run(self.cfg(), "sync", log=lambda m, lvl="i": logs.append(lvl + m), zfs=cs.Zfs(runner=self.zfs))
        self.assertEqual((s["linked_folders"], s["downloaded"]), (["one"], 0))
        self.assertTrue(any(line.startswith("w") and "linked folders" in line for line in logs))
        self.assertEqual(self.run_mode("download")["downloaded"], 0)
        os.unlink(self.path("one"))
        shutil.move(away, self.path("one"))
        self.assertEqual(self.run_mode("sync")["same"], 61)

    @unittest.skipIf(os.geteuid() == 0, "root may open everything")
    def test_folder_that_cant_be_read(self):
        os.chmod(self.path("one"), 0)
        self.addCleanup(os.chmod, self.path("one"), 0o700)
        report = self.compare()
        self.assertEqual((report.data["unreadable"], report.data["warnings"]), (["one"], []))
        self.assertEqual(report.counts()["blocked"]["files"], 30)
        self.run_mode("sync")
        os.chmod(self.path("one"), 0o700)
        self.assertEqual(self.states()["one/3"], "in_sync")


class PagingTests(Env):
    """The plugin's side: pages and selections from private files."""

    def setUp(self):
        super().setUp()
        self.private = os.path.join(self.tmp.name, "config", "mrstash-coldstorage")
        self.assets = os.path.join(self.tmp.name, "assets")
        for name, value in (("PRIVATE_DIR", self.private), ("ASSETS_DIR", self.assets), ("log", quiet)):
            p = mock.patch.object(plugin, name, value)
            p.start()
            self.addCleanup(p.stop)
        self.settings = {"local_dir": self.local, "storage_path": self.store, "key_file": self.key_file}

    def op(self, mode, **args):
        return plugin.operate(mode, args, self.settings, None)

    def task(self, mode, **args):
        rc = plugin.run_task(mode, plugin.settings_to_cfg(self.settings), args=args)
        with open(os.path.join(self.assets, plugin.STATUS_FILE)) as f:
            return rc, json.load(f)

    def fake(self, n):
        rows = [{"path": f"archive/Folder {i % 7}/File {i:06d}.mp4", "state": "deleted" if i % 3 else "in_sync", "size": i,
                 "mtime": T - i, "tag": "secret-tag"} for i in range(n)]
        scan = cd.Scan({}, set(), [], [])
        os.makedirs(self.private, exist_ok=True)
        cd.Report.build(cd.Roots([("archive", self.local)]), self.store, rows, scan, True).save(os.path.join(self.private, plugin.REPORT_FILE))

    def test_tens_of_thousands(self):
        self.fake(50_000)
        t = time.monotonic()
        d = self.op("compare_rows", states=["deleted"], sort="size", desc=True, page=2, page_size=100)
        self.assertLess(time.monotonic() - t, 5)
        self.assertEqual((d["total"], len(d["rows"]), d["page"]), (33_333, 100, 2))
        self.assertEqual(d["rows"][0]["size"], 49_999 - 300)
        self.assertEqual(d["counts"]["in_sync"]["files"], 16_667)
        self.assertNotIn("secret-tag", json.dumps(d))
        self.assertLess(len(json.dumps(d)), 50_000)
        d = self.op("compare_rows", search="folder 3/file 00", sort="date", page=10 ** 6)
        self.assertEqual(d["page"], (d["total"] - 1) // 100)
        self.assertEqual(self.op("compare_rows", page_size=10 ** 6)["page_size"], plugin.MAX_PAGE)
        got = self.op("compare_prepare", report=d["report"], action="keep", all=True, states=["deleted"], **{"except": [1, 2.0]})
        self.assertEqual((got["files"], got["ignored"]), (33_331, 0))

    def test_bad_arguments(self):
        self.fake(3)
        rid = self.op("compare_rows")["report"]
        for args in ({"states": ["nope"]}, {"states": "deleted"}, {"search": 5}, {"sort": "tag"}):
            with self.assertRaises(cs.ColdStorageError, msg=args):
                self.op("compare_rows", **args)
        for args in ({"ids": [99]}, {"ids": [-1]}, {"ids": ["../x"]}, {"ids": "x"}, {"ids": [1], "report": "old"},
                     {"ids": [1], "action": "format"}):
            with self.assertRaises(cs.ColdStorageError, msg=args):
                self.op("compare_prepare", **dict({"report": rid, "action": "delete"}, **args))

    def test_no_other_files_can_be_read(self):
        """Nothing in an operation's arguments is used as a path."""
        os.makedirs(self.private)
        outside = os.path.join(self.tmp.name, "selection-x.json")
        with open(outside, "w") as f:
            json.dump({"action": "delete", "rows": []}, f)
        self.assertEqual(self.op("compare_rows", report=outside, path=outside, report_file=outside), {"report": None})
        for token in ("../../selection-x", outside, "x", "", None, 5, "0" * 31, "0" * 32 + "\n", "0" * 32):
            rc, st = self.task(plugin.APPLY, token=token, confirmed=True)
            self.assertEqual((rc, st["state"]), (1, "error"), token)
        self.assertTrue(os.path.exists(outside))

    def test_report_of_another_folder_isnt_shown(self):
        self.fake(3)
        self.settings["local_dir"] = self.tmp.name
        self.assertEqual(self.op("compare_rows"), {"report": None})

    def test_whole_way(self):
        for n in range(12):
            self.put(f"Lib/Secret {n}.mp4", b"%d" % n * 40, T)
        self.assertEqual(self.task("sync")[0], 0)
        ids = set(self.ids().values())
        self.rm("Lib/Secret 1.mp4", "Lib/Secret 2.mp4", "Lib/Secret 3.mp4")
        rc, st = self.task("compare")
        self.assertEqual((rc, st["mode"], st["summary"]["counts"]["deleted"]["files"]), (0, "compare", 3))
        self.assertNotIn("Secret", json.dumps(st), "no paths in the public folder")
        self.assertEqual(os.listdir(self.assets), [plugin.STATUS_FILE])
        d = self.op("compare_rows", states=["deleted"])
        rows = {r["path"]: r["id"] for r in d["rows"]}
        for action, n in (("keep", 1), ("restore", 2), ("delete", 3)):
            got = self.op("compare_prepare", report=self.op("compare_rows")["report"], action=action, ids=[rows[f"archive/Lib/Secret {n}.mp4"]])
            self.assertEqual((got["files"], got["bytes"]), (1, 40))
            private = {f: stat.S_IMODE(os.stat(os.path.join(self.private, f)).st_mode) for f in os.listdir(self.private)}
            self.assertEqual(set(private.values()), {0o600}, private)
            if action == "delete":
                rc, st = self.task(plugin.APPLY, token=got["token"])
                self.assertIn("wasn't confirmed", st["error"])
                got = self.op("compare_prepare", report=self.op("compare_rows")["report"], action=action, ids=[rows[f"archive/Lib/Secret {n}.mp4"]])
            rc, st = self.task(plugin.APPLY, token=got["token"], confirmed=True)
            self.assertEqual((rc, st["mode"], st["summary"]["action_files"]), (0, action, 1))
            self.assertFalse([i for i in ids if i in json.dumps(st)])
            self.assertEqual(self.task(plugin.APPLY, token=got["token"], confirmed=True)[0], 1, "only once")
        counts = {k: v["files"] for k, v in self.op("compare_rows")["counts"].items()}
        self.assertEqual(counts, {"in_sync": 10, "kept": 1})
        text = plugin.read_private(plugin.REPORT_FILE).decode()
        self.assertFalse([i for i in ids if i in text], "no object ids in the comparison")
        self.assertEqual([f for f in os.listdir(self.private) if f.startswith("selection-")], [])


class CliTests(Env):
    def cli(self, mode, *args):
        out, err = io.StringIO(), io.StringIO()
        with mock.patch("sys.stdout", out), mock.patch("sys.stderr", err):
            rc = cs.main([mode, "--local", self.local, "--storage", self.store, "--key-file", self.key_file, *args])
        return rc, json.loads(out.getvalue() or "{}"), err.getvalue()

    def test_actions(self):
        for n in range(5):
            self.put(f"d/{n}", b"%d" % n, T)
        self.run_mode("sync")
        self.rm("d/0", "d/1", "d/2")
        r = ("--report", self.report)
        self.assertEqual(self.cli("compare")[0], 1)
        self.assertEqual(self.cli("compare", "--report", self.path("r.json"))[0], 1)
        rc, out, _ = self.cli("compare", *r, "--state", "deleted", "--limit", "2")
        self.assertEqual((rc, out["matching"], [f["path"] for f in out["files"]]), (0, 3, ["d/0", "d/1"]))
        self.assertNotIn("tag", out["files"][0])
        self.assertEqual(self.cli("delete", *r, "--yes")[0], 1, "needs a filter")
        rc, out, err = self.cli("delete", *r, "--path", "d/0")
        self.assertEqual((rc, out["files"]), (1, 1))
        self.assertIn("ONLY copy", err)
        self.assertIn("d/0", self.manifest())
        self.assertEqual(self.cli("delete", *r, "--path", "d/0", "--yes")[1]["action_files"], 1)
        self.assertNotIn("d/0", self.manifest())
        self.assertEqual(self.cli("keep", *r, "--state", "deleted", "--search", "/1")[1]["action_files"], 1)
        self.assertEqual(self.cli("restore", *r, "--state", "deleted")[1]["downloaded_paths"], ["d/2"])


if __name__ == "__main__":
    unittest.main()
