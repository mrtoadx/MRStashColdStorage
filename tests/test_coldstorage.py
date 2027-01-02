"""Cold storage tests: no real ZFS (a fake zfs runner and temp folders stand in).
Run from the repo root: python3 -m unittest discover -s tests"""
import io
import json
import os
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
import coldstorage as cs  # noqa: E402
import MRStashColdStorage as plugin  # noqa: E402

KEY = os.urandom(32)


def quiet(*a, **k):
    pass


class FakeZfs:
    """Records zfs calls and keeps a dataset's state like the real command would."""

    def __init__(self, mountpoint, encryption="aes-256-gcm", keystatus="available", mounted="yes"):
        self.state = {"encryption": encryption, "keystatus": keystatus, "mounted": mounted,
                      "mountpoint": mountpoint}
        self.calls = []

    def __call__(self, argv):
        self.calls.append(argv[1:])
        sub = argv[1]
        if sub == "get":
            return 0, "".join(f"{k}\t{v}\n" for k, v in self.state.items()), ""
        if sub == "load-key":
            assert argv[2:4] == ["-L", "file://" + argv[3][len("file://"):]]
            self.state["keystatus"] = "available"
        elif sub == "unload-key":
            self.state["keystatus"] = "unavailable"
        elif sub == "mount":
            self.state["mounted"] = "yes"
        elif sub == "unmount":
            self.state["mounted"] = "no"
        return 0, "", ""


class Env(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        base = self.tmp.name
        self.local = os.path.join(base, "library", "archive")
        self.store = os.path.join(base, "pool", "cold")
        self.keydir = os.path.join(base, "keys")
        for d in (self.local, self.store, self.keydir):
            os.makedirs(d)
        self.key_file = os.path.join(self.keydir, "cold.key")
        with open(self.key_file, "wb") as f:
            f.write(KEY)
        os.chmod(self.key_file, 0o600)
        self.zfs = FakeZfs(self.store)
        p = mock.patch.object(cs, "RESERVE_BYTES", 0)
        p.start()
        self.addCleanup(p.stop)
        self.addCleanup(self.tmp.cleanup)

    def cfg(self, **kw):
        c = {"local_dir": self.local, "storage_path": self.store, "zfs_dataset": "tank/cold",
             "key_file": self.key_file}
        c.update(kw)
        return c

    def run_mode(self, mode, **kw):
        return cs.run(self.cfg(**kw), mode, log=quiet, zfs=cs.Zfs(runner=self.zfs))

    def put(self, rel, data, mtime=None):
        path = os.path.join(self.local, rel)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "wb") as f:
            f.write(data)
        if mtime is not None:
            os.utime(path, (mtime, mtime))
        return path

    def read(self, rel):
        with open(os.path.join(self.local, rel), "rb") as f:
            return f.read()

    def storage_names(self):
        names = []
        for dirpath, dirnames, filenames in os.walk(self.store):
            names += dirnames + filenames
        return names


class SealTests(unittest.TestCase):
    def test_round_trip(self):
        data = json.dumps({"files": {"a/b.mp4": 1}}).encode() * 50
        self.assertEqual(cs.unseal(KEY, cs.seal(KEY, data)), data)

    def test_ciphertext_hides_names_and_differs_each_time(self):
        data = b'{"Secret Title (2024).mp4": 1}'
        a, b = cs.seal(KEY, data), cs.seal(KEY, data)
        self.assertNotEqual(a, b)
        self.assertNotIn(b"Secret", a)

    def test_wrong_key_and_tampering_are_refused(self):
        blob = cs.seal(KEY, b"hello world")
        with self.assertRaisesRegex(cs.ColdStorageError, "doesn't match this key"):
            cs.unseal(os.urandom(32), blob)
        bad = bytearray(blob)
        bad[len(cs.SEAL_MAGIC) + cs.NONCE_LEN] ^= 1
        with self.assertRaises(cs.ColdStorageError):
            cs.unseal(KEY, bytes(bad))
        with self.assertRaises(cs.ColdStorageError):
            cs.unseal(KEY, b"not a manifest")


class CompressionTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)

    def test_round_trip_every_codec(self):
        data = (b"MRStash cold storage " * 40000) + os.urandom(300000)
        src = os.path.join(self.tmp.name, "My Movie Title.mp4")
        with open(src, "wb") as f:
            f.write(data)
        for codec in cs.codecs_available():
            with self.subTest(codec=codec):
                blob, back = os.path.join(self.tmp.name, "blob"), os.path.join(self.tmp.name, "back")
                sha, size, stored = cs.compress_file(src, blob, codec)
                self.assertEqual(size, len(data))
                self.assertLess(stored, size)  # the repeated part compresses
                self.assertEqual(cs.decompress_file(blob, back, codec), (sha, size))
                with open(back, "rb") as f:
                    self.assertEqual(f.read(), data)
                with open(blob, "rb") as f:
                    self.assertNotIn(b"Movie", f.read(), "no file name in the compressed header")

    def test_truncated_object_is_detected(self):
        src = os.path.join(self.tmp.name, "a")
        with open(src, "wb") as f:
            f.write(os.urandom(200000))
        for codec in cs.codecs_available():
            with self.subTest(codec=codec):
                blob = os.path.join(self.tmp.name, "blob")
                cs.compress_file(src, blob, codec)
                with open(blob, "r+b") as f:
                    f.truncate(os.path.getsize(blob) // 2)
                with self.assertRaises(cs.ColdStorageError):
                    cs.decompress_file(blob, None, codec)

    def test_unknown_codec(self):
        with self.assertRaises(cs.ColdStorageError):
            cs._compressor("rar", None)


class NameTests(unittest.TestCase):
    def test_object_ids_are_random_hex(self):
        ids = {cs.new_object_id() for _ in range(200)}
        self.assertEqual(len(ids), 200)
        for oid in ids:
            self.assertRegex(oid, r"^[0-9a-f]{32}$")

    def test_object_path_rejects_bad_ids(self):
        for bad in ["../../etc/passwd", "ABC", "g" * 32, ""]:
            with self.assertRaises(cs.ColdStorageError):
                cs.object_path("/s", bad)

    def test_safe_rel_rejects_escapes(self):
        self.assertEqual(cs.safe_rel("a/b c.mp4"), os.path.join("a", "b c.mp4"))
        for bad in ["/etc/passwd", "../x", "a/../../x", "a//b", "a\\b", "", "./a"]:
            with self.assertRaises(cs.ColdStorageError, msg=bad):
                cs.safe_rel(bad)


def entry(size, mtime_s):
    return {"id": "0" * 32, "size": size, "mtime_ns": int(mtime_s * 1e9)}


def lo(size, mtime_s):
    return (size, int(mtime_s * 1e9))


class PlanTests(unittest.TestCase):
    def test_two_way(self):
        local = {"new": lo(1, 100), "same": lo(5, 100), "newer_here": lo(5, 200), "newer_there": lo(5, 100),
                 "conflict": lo(6, 100), "slack": lo(5, 101)}
        stored = {"same": entry(5, 100), "newer_here": entry(5, 100), "newer_there": entry(7, 300),
                  "conflict": entry(5, 100), "slack": entry(5, 100), "missing_new": entry(1, 1),
                  "deleted_here": entry(1, 1)}
        p = cs.plan(local, stored, {"deleted_here", "same"}, "both")
        self.assertEqual(p["upload"], ["new", "newer_here"])
        self.assertEqual(p["download"], ["missing_new", "newer_there"])
        self.assertEqual(p["same"], ["same", "slack"])
        self.assertEqual(p["kept_cold"], ["deleted_here"])
        self.assertEqual([r for r, _ in p["skipped"]], ["conflict"])

    def test_upload_only_never_downloads_or_overwrites_newer_storage(self):
        p = cs.plan({"new": lo(1, 1), "older": lo(1, 1)}, {"older": entry(1, 500), "cold": entry(1, 1)},
                    set(), "upload")
        self.assertEqual(p["upload"], ["new"])
        self.assertEqual(p["download"], [])
        self.assertEqual([r for r, _ in p["skipped"]], ["older"])

    def test_download_only_restores_deleted_and_keeps_newer_local(self):
        p = cs.plan({"newer": lo(1, 900), "here_only": lo(1, 1)}, {"newer": entry(1, 1), "gone": entry(1, 1)},
                    {"gone"}, "download")
        self.assertEqual(p["download"], ["gone"])
        self.assertEqual(p["upload"], [])
        self.assertEqual([r for r, _ in p["skipped"]], ["newer"])

    def test_bad_direction(self):
        with self.assertRaises(cs.ColdStorageError):
            cs.plan({}, {}, set(), "sideways")


class SyncTests(Env):
    def test_upload_hides_names_then_restore_after_local_loss(self):
        self.put("Studio X/Secret Title (2024) [VR180].mp4", b"video" * 50000, mtime=1_700_000_000)
        self.put("notes.txt", b"hello", mtime=1_700_000_100)
        s = self.run_mode("sync")
        self.assertEqual((s["uploaded"], s["downloaded"], s["errors"]), (2, 0, []))

        names = " ".join(self.storage_names())
        for leak in ("Studio", "Secret", "Title", "VR180", ".mp4", "notes", ".txt", "archive"):
            self.assertNotIn(leak, names)
        for dirpath, _, filenames in os.walk(self.store):
            for n in filenames:
                with open(os.path.join(dirpath, n), "rb") as f:
                    body = f.read()
                self.assertNotIn(b"Secret", body, n)
                self.assertNotIn(b"Studio X", body, n)

        # the local folder is lost: a fresh folder gets everything back with original names and mtimes, but only when asked
        os.rename(self.local, self.local + ".lost")
        os.makedirs(self.local)
        s = self.run_mode("sync")
        self.assertEqual((s["uploaded"], s["downloaded"], s["empty_folders"]), (0, 0, [os.path.realpath(self.local)]))
        self.assertEqual(os.listdir(self.local), [])
        s = self.run_mode("download")
        self.assertEqual((s["uploaded"], s["downloaded"]), (0, 2))
        self.assertEqual(self.read("Studio X/Secret Title (2024) [VR180].mp4"), b"video" * 50000)
        self.assertEqual(os.stat(os.path.join(self.local, "notes.txt")).st_mtime, 1_700_000_100)
        self.assertEqual(self.run_mode("preview")["same"], 2)

    def test_deleted_locally_stays_cold_until_download(self):
        self.put("a.mkv", b"a" * 1000, mtime=1_600_000_000)
        self.run_mode("sync")
        os.unlink(os.path.join(self.local, "a.mkv"))
        s = self.run_mode("sync")
        self.assertEqual((s["kept_cold"], s["downloaded"]), (1, 0))
        self.assertFalse(os.path.exists(os.path.join(self.local, "a.mkv")))
        s = self.run_mode("download")
        self.assertEqual(s["downloaded"], 1)
        self.assertEqual(self.read("a.mkv"), b"a" * 1000)

    def test_changed_file_replaces_its_object(self):
        self.put("a.mkv", b"one", mtime=1_600_000_000)
        self.run_mode("sync")
        objects_before = [n for n in self.storage_names() if len(n) == 32]
        self.put("a.mkv", b"two, longer", mtime=1_600_009_000)
        s = self.run_mode("sync")
        self.assertEqual(s["uploaded"], 1)
        objects_after = [n for n in self.storage_names() if len(n) == 32]
        self.assertEqual(len(objects_after), 1)
        self.assertNotEqual(objects_before, objects_after)
        self.assertEqual(self.run_mode("check")["orphans"], 0)

    def test_newer_in_storage_is_downloaded_over_local(self):
        self.put("a.mkv", b"new version", mtime=1_600_009_000)
        self.run_mode("upload")
        self.put("a.mkv", b"old", mtime=1_600_000_000)
        self.assertEqual(self.run_mode("upload")["skipped"], 1)
        s = self.run_mode("sync")
        self.assertEqual(s["downloaded"], 1)
        self.assertEqual(self.read("a.mkv"), b"new version")

    def test_xz_and_manifest_survives_wrong_key(self):
        self.put("a.mkv", b"x" * 10000)
        self.assertEqual(self.run_mode("upload", compression="xz")["uploaded"], 1)
        other = os.path.join(self.keydir, "other.key")
        with open(other, "wb") as f:
            f.write(os.urandom(32))
        os.chmod(other, 0o600)
        with self.assertRaisesRegex(cs.ColdStorageError, "doesn't match this key"):
            self.run_mode("sync", key_file=other)
        self.assertFalse(os.path.exists(os.path.join(self.store, cs.LOCK)), "lock released after an error")

    def test_verify_finds_damage_and_cleanup_removes_orphans(self):
        self.put("a.mkv", b"a" * 5000)
        self.put("b.mkv", b"b" * 5000)
        self.run_mode("upload")
        self.assertEqual(self.run_mode("verify")["damaged"], [])
        objs = sorted(os.path.join(d, n) for d, _, fs in os.walk(os.path.join(self.store, cs.OBJECTS)) for n in fs)
        with open(objs[0], "r+b") as f:
            f.truncate(10)
        self.assertEqual(len(self.run_mode("verify")["damaged"]), 1)
        orphan = os.path.join(self.store, cs.OBJECTS, "ff", "f" * 32)
        os.makedirs(os.path.dirname(orphan), exist_ok=True)
        open(orphan, "wb").close()
        self.assertEqual(self.run_mode("check")["orphans"], 1)
        self.assertEqual(self.run_mode("cleanup")["removed_orphans"], 1)
        self.assertFalse(os.path.exists(orphan))

    def test_damaged_object_never_replaces_local_file(self):
        self.put("a.mkv", b"good" * 1000, mtime=1_600_009_000)
        self.run_mode("upload")
        obj = [os.path.join(d, n) for d, _, fs in os.walk(os.path.join(self.store, cs.OBJECTS)) for n in fs][0]
        with open(obj, "r+b") as f:
            f.truncate(20)
        self.put("a.mkv", b"older local", mtime=1_600_000_000)
        s = self.run_mode("download")
        self.assertEqual(len(s["errors"]), 1)
        self.assertEqual(self.read("a.mkv"), b"older local")
        self.assertEqual([n for n in os.listdir(self.local) if n.startswith(cs.PART_PREFIX)], [])


class SafetyTests(Env):
    def test_key_file_checks(self):
        os.chmod(self.key_file, 0o644)
        with self.assertRaisesRegex(cs.ColdStorageError, "chmod 600"):
            self.run_mode("check")
        os.chmod(self.key_file, 0o600)
        inside = self.put("k.key", KEY)
        os.chmod(inside, 0o600)
        with self.assertRaisesRegex(cs.ColdStorageError, "outside"):
            self.run_mode("check", key_file=inside)
        with self.assertRaisesRegex(cs.ColdStorageError, "Key file"):
            self.run_mode("check", key_file="")

    def test_unencrypted_dataset_refused(self):
        self.zfs.state["encryption"] = "off"
        with self.assertRaisesRegex(cs.ColdStorageError, "isn't encrypted"):
            self.run_mode("check")

    def test_locked_dataset_needs_manage(self):
        self.zfs.state.update(keystatus="unavailable", mounted="no")
        with self.assertRaisesRegex(cs.ColdStorageError, "key of tank/cold isn't loaded"):
            self.run_mode("check")
        self.run_mode("check", zfs_manage=True)
        subs = [c[0] for c in self.zfs.calls]
        self.assertEqual(subs, ["get", "get", "load-key", "mount", "unmount", "unload-key"])
        self.assertIn("file://" + self.key_file, self.zfs.calls[2])
        self.assertEqual(self.zfs.state["keystatus"], "unavailable")

    def test_keep_unlocked_and_already_unlocked_left_alone(self):
        self.run_mode("check", zfs_manage=True)
        self.assertEqual([c[0] for c in self.zfs.calls], ["get"])  # was open: not locked afterwards
        self.zfs.state.update(keystatus="unavailable", mounted="no")
        self.run_mode("check", zfs_manage=True, zfs_keep_unlocked=True)
        self.assertEqual(self.zfs.state["mounted"], "yes")

    def test_storage_outside_mountpoint_refused(self):
        self.zfs.state["mountpoint"] = os.path.join(self.tmp.name, "elsewhere")
        with self.assertRaisesRegex(cs.ColdStorageError, "mountpoint"):
            self.run_mode("check")

    def test_non_empty_foreign_storage_refused(self):
        with open(os.path.join(self.store, "family photos.jpg"), "w") as f:
            f.write("x")
        with self.assertRaisesRegex(cs.ColdStorageError, "isn't empty"):
            self.run_mode("check")

    def test_second_sync_is_locked_out(self):
        with cs.StorageSession(self.cfg(), self.key_file, zfs=cs.Zfs(runner=self.zfs), log=quiet):
            with self.assertRaisesRegex(cs.ColdStorageError, "another sync is running"):
                self.run_mode("sync")

    def test_nested_folders_refused(self):
        with self.assertRaisesRegex(cs.ColdStorageError, "contain each other"):
            self.run_mode("check", local_dir=os.path.dirname(self.store))

    def test_manifest_path_traversal_refused(self):
        self.put("a", b"a")
        self.run_mode("upload")
        m = cs.Manifest(self.store, KEY).load()
        m.files["../../evil"] = m.files.pop("a")
        m.save()
        with self.assertRaisesRegex(cs.ColdStorageError, "bad path"):
            self.run_mode("download")

    def test_without_dataset_warns_and_uses_folder(self):
        logs = []
        self.put("a", b"a")
        cs.run(self.cfg(zfs_dataset=""), "upload", log=lambda m, lvl="i": logs.append(lvl))
        self.assertIn("w", logs)


class PluginTests(Env):
    def test_settings_defaults(self):
        cfg = plugin.settings_to_cfg({"local_dir": " /x ", "zfs_manage": True})
        self.assertEqual((cfg["folders"], cfg["owner"]), ([{"name": "x", "path": "/x", "on": True}], "x"))
        self.assertTrue(cfg["zfs_manage"])
        self.assertEqual((cfg["compression"], cfg["zfs_command"], cfg["skip_verify"]), ("gzip", "zfs", False))

    def test_status_file_has_no_key_or_object_ids(self):
        self.put("Secret Title.mp4", b"v" * 1000)
        assets = os.path.join(self.tmp.name, "assets")
        with mock.patch.object(plugin, "ASSETS_DIR", assets), \
                mock.patch.object(plugin.coldstorage, "Zfs", lambda cmd, real=cs.Zfs: real(runner=self.zfs)), \
                mock.patch.object(plugin, "log", quiet):
            self.assertEqual(plugin.run_task("sync", self.cfg(folders=[{"name": "lib", "path": self.local, "on": True}])), 0)
        with open(os.path.join(assets, plugin.STATUS_FILE)) as f:
            text = f.read()
        status = json.loads(text)
        self.assertEqual(status["state"], "done")
        self.assertEqual(status["summary"]["uploaded"], 1)
        m = cs.Manifest(self.store, KEY).load()
        for e in m.files.values():
            self.assertNotIn(e["id"], text)
        self.assertNotIn(KEY.hex(), text)

    def test_error_lands_in_status(self):
        assets = os.path.join(self.tmp.name, "assets")
        with mock.patch.object(plugin, "ASSETS_DIR", assets), mock.patch.object(plugin, "log", quiet):
            self.assertEqual(plugin.run_task("sync", self.cfg(folders=[])), 1)
        with open(os.path.join(assets, plugin.STATUS_FILE)) as f:
            status = json.load(f)
        self.assertEqual(status["state"], "error")
        self.assertIn("add a folder", status["error"])

    def test_every_yml_task_maps_to_a_mode(self):
        with open(os.path.join(os.path.dirname(plugin.__file__), "MRStashColdStorage.yml")) as f:
            modes = [line.split(":", 1)[1].strip() for line in f if line.strip().startswith("mode:")]
        self.assertEqual(len(modes), 8)
        for m in modes:
            self.assertIn(m, plugin.MODES)


class CliTests(Env):
    def test_cli_preview(self):
        self.put("a", b"a")
        out = io.StringIO()
        with mock.patch("sys.stdout", out), mock.patch("sys.stderr", io.StringIO()):
            rc = cs.main(["preview", "--local", self.local, "--storage", self.store, "--key-file", self.key_file])
        self.assertEqual(rc, 0)
        self.assertEqual(json.loads(out.getvalue())["upload"], 1)


if __name__ == "__main__":
    unittest.main()
