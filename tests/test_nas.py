"""NAS mode: the login, saving the form, and full syncs against a real Samba server (a private smbd on a free port,
run as this user; those tests are skipped where smbd isn't installed)."""
import getpass
import io
import json
import os
import shutil
import socket
import stat
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path[:0] = [HERE, os.path.join(HERE, "..")]
import coldcrypt  # noqa: E402
import coldstorage as cs  # noqa: E402
import MRStashColdStorage as plugin  # noqa: E402
import smbnas  # noqa: E402

PASSWORD = "Pä$s w0rd"
SMBD = shutil.which("smbd", path=os.environ.get("PATH", "") + ":/usr/sbin")


def quiet(*a, **k):
    pass


class SharedFileTests(unittest.TestCase):
    def test_coldcrypt_is_genhubs(self):
        ours, theirs = (os.path.join(HERE, "..", *p) for p in (["coldcrypt.py"], ["..", "GenHub", "genhub", "coldcrypt.py"]))
        if not os.path.exists(theirs):
            self.skipTest("no GenHub checkout next to this one")
        with open(ours, "rb") as a, open(theirs, "rb") as b:
            self.assertEqual(a.read(), b.read())


class PathTests(unittest.TestCase):
    def test_forms(self):
        for text, want in {r"\\192.168.1.20\stash-cold": ("192.168.1.20", 445, "stash-cold", ""),
                           "//nas/backup/stash/x/": ("nas", 445, "backup", "stash/x"),
                           "smb://nas:1445/My Share": ("nas", 1445, "My Share", "")}.items():
            self.assertEqual(smbnas.parse_path(text), want)

    def test_refused(self):
        for bad in ("", "/volume1/stash", r"\\nas", r"\\nas\share\..\x", "\\\\nas\\a\nb", r"\\nas\a*", r"\\u:p@nas\a"):
            with self.assertRaises(ValueError, msg=bad):
                smbnas.parse_path(bad)


class NtlmTests(unittest.TestCase):
    def test_md4_rfc1320(self):
        for text, want in {b"": "31d6cfe0d16ae931b73c59d7e0c089c0", b"abc": "a448017aaf21d8525fc10ae87aa6729d",
                           b"1234567890" * 8: "e33b4ddc9c38f2199c3e7b164fcc0536"}.items():
            self.assertEqual(smbnas.md4(text).hex(), want)

    def test_password_not_in_message_or_repr(self):
        store = smbnas.SmbStore(r"\\nas\x", "me", PASSWORD)
        self.assertNotIn(PASSWORD, repr(store.share))


class ObjectEncryptionTests(unittest.TestCase):
    class Buf(io.BytesIO):
        def finish(self):
            pass

    def seal(self, data, oid="a" * 32):
        f = self.Buf()
        w = cs.EncryptedWriter(f, b"k" * 32, oid)
        w.write(data)
        w.finish()
        return f.getvalue()

    def open(self, blob, oid="a" * 32, key=b"k" * 32):
        r, out = cs.DecryptedReader(io.BytesIO(blob), key, oid), b""
        while True:
            piece = r.read()
            if not piece:
                return out
            out += piece

    def test_round_trip_at_chunk_borders(self):
        for n in (0, 1, cs.CHUNK - 1, cs.CHUNK, cs.CHUNK + 1, 2 * cs.CHUNK):
            data = os.urandom(n)
            self.assertEqual(self.open(self.seal(data)), data, n)

    def test_damage_is_refused(self):
        blob = self.seal(b"x" * (cs.CHUNK + 5))
        full = cs.CHUNK + cs.ENC_TAG
        bad = bytearray(blob)
        bad[40] ^= 1
        for b, oid, key in ((bytes(bad), "a" * 32, b"k" * 32), (blob[:21 + full], "a" * 32, b"k" * 32),
                            (blob[:-1], "a" * 32, b"k" * 32), (blob, "b" * 32, b"k" * 32), (blob, "a" * 32, b"j" * 32)):
            with self.assertRaises(cs.ColdStorageError):
                self.open(b, oid, key)


class Base(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = tmp.name
        self.local = os.path.join(self.tmp, "library")
        os.mkdir(self.local)
        self.private = os.path.join(self.tmp, "config", "mrstash-coldstorage")
        self.stash = {}
        for target, name, value in ((plugin, "PRIVATE_DIR", self.private), (cs, "RESERVE_BYTES", 0),
                                    (plugin, "ASSETS_DIR", os.path.join(self.tmp, "assets")), (plugin, "log", quiet)):
            p = mock.patch.object(target, name, value)
            p.start()
            self.addCleanup(p.stop)

    def op(self, mode, **args):
        return plugin.operate(mode, args, dict(self.stash), lambda new: (self.stash.clear(), self.stash.update(new)))

    def form(self, **kw):
        return dict({"nas_path": r"\\nas\cold", "nas_user": "me"}, **kw)


class SaveTests(Base):
    def test_password_only_in_private_file(self):
        out = self.op("save", settings=self.form(), password=PASSWORD)
        self.assertRegex(out["recovery_code"], r"^([A-Z2-7]{4}-){13}[A-Z2-7]{4}$")
        path = os.path.join(self.private, plugin.PASSWORD_FILE)
        self.assertEqual(plugin.read_private(plugin.PASSWORD_FILE).decode(), PASSWORD)
        self.assertEqual(stat.S_IMODE(os.stat(path).st_mode), 0o600)
        self.assertEqual(stat.S_IMODE(os.stat(self.private).st_mode), 0o700)
        later = self.op("settings")
        self.assertNotIn(PASSWORD, json.dumps([out, later, self.stash], ensure_ascii=False))
        self.assertTrue(later["password_set"])
        self.assertNotIn("recovery_code", later)

    def test_empty_password_keeps_it_and_key_stays(self):
        self.op("save", settings=self.form(), password="one")
        key = plugin.read_private(plugin.KEY_FILE)
        out = self.op("save", settings=self.form(nas_user="other"))
        self.assertNotIn("recovery_code", out)
        self.assertEqual((plugin.read_private(plugin.PASSWORD_FILE), plugin.read_private(plugin.KEY_FILE)), (b"one", key))
        self.assertEqual(self.stash["nas_user"], "other")

    def test_what_is_missing(self):
        for form, password, why in ((self.form(nas_path=""), "p", "network path"), (self.form(nas_user=""), "p", "user"),
                                    (self.form(), None, "password"),
                                    (self.form(nas_path="/volume1/x"), "p", "must look like")):
            with self.assertRaisesRegex(cs.ColdStorageError, why):
                self.op("save", settings=form, password=password)
        self.assertEqual(self.stash, {})
        self.assertFalse(os.path.exists(self.private))

    def test_existing_zfs_setup_keeps_working(self):
        old = {"local_dir": self.local, "zfs_dataset": "tank/cold", "key_file": "/root/k", "zfs_manage": True,
               "compression": "xz", "unknown": 1}
        self.stash = dict(old)
        self.assertEqual(plugin.with_secrets(plugin.settings_to_cfg(old)), plugin.settings_to_cfg(old))
        self.op("save", settings={"skip_verify": True})
        self.assertEqual({k: self.stash[k] for k in old}, old)
        self.assertTrue(self.stash["skip_verify"])
        self.assertFalse(os.path.exists(self.private), "no NAS key or password for a ZFS setup")

    def test_failed_save_makes_no_key(self):
        def broken(new):
            raise cs.ColdStorageError("no")
        with self.assertRaises(cs.ColdStorageError):
            plugin.operate("save", {"settings": self.form(), "password": "p"}, {}, broken)
        self.assertEqual(plugin.read_private(plugin.KEY_FILE), b"")

    def test_restore_key(self):
        code = self.op("save", settings=self.form(), password="p")["recovery_code"]
        key = plugin.read_private(plugin.KEY_FILE)
        other = coldcrypt.recovery_code(os.urandom(32))
        self.assertIn("confirm", self.op("restore_key", recovery_code=other))
        self.assertEqual(plugin.read_private(plugin.KEY_FILE), key)
        self.op("restore_key", recovery_code=other, replace=True)
        self.assertNotEqual(plugin.read_private(plugin.KEY_FILE), key)
        self.assertEqual(len([n for n in os.listdir(self.private) if ".replaced-" in n]), 1)
        self.op("restore_key", recovery_code=code.lower().replace("-", " "), replace=True)
        self.assertEqual(plugin.read_private(plugin.KEY_FILE), key)
        with self.assertRaises(cs.ColdStorageError):
            self.op("restore_key", recovery_code="ABCD")


@unittest.skipUnless(SMBD, "smbd isn't installed")
class SambaTests(Base):
    PROTOCOLS = "server min protocol = SMB2_02\nserver max protocol = SMB3_11"

    def setUp(self):
        super().setUp()
        self.share = os.path.join(self.tmp, "share")
        smb = os.path.join(self.tmp, "smb")
        os.mkdir(self.share)
        os.mkdir(smb)
        with socket.socket() as s:
            s.bind(("127.0.0.1", 0))
            self.port = s.getsockname()[1]
        dirs = "\n".join(f"{d} directory = {smb}" for d in ("lock", "state", "cache", "pid", "private"))
        conf = os.path.join(smb, "smb.conf")
        with open(conf, "w") as f:
            f.write(f"[global]\n{dirs}\nncalrpc dir = {smb}\ninterfaces = 127.0.0.1\nbind interfaces only = yes\nsmb ports = {self.port}\n"
                    f"passdb backend = smbpasswd:{smb}/passwd\nmap to guest = Bad User\nguest account = {getpass.getuser()}\n"
                    f"load printers = no\ndisable spoolss = yes\nserver signing = mandatory\nlog file = {smb}/log\n"
                    f"{self.PROTOCOLS}\n[cold]\npath = {self.share}\nread only = no\n[ro]\npath = {self.share}\n")
        self.user = getpass.getuser()
        nt = smbnas.md4(PASSWORD.encode("utf-16-le")).hex().upper()
        with open(os.path.join(smb, "passwd"), "w") as f:       # smbpasswd(5); the tool itself needs root
            f.write(f"{self.user}:{os.getuid()}:{'X' * 32}:{nt}:[U          ]:LCT-65000000:\n")
        os.chmod(os.path.join(smb, "passwd"), 0o600)
        self.smbd = subprocess.Popen([SMBD, "-F", "--no-process-group", "-s", conf], stdout=subprocess.DEVNULL,
                                     stderr=subprocess.DEVNULL, stdin=subprocess.DEVNULL,
                                     start_new_session=True)     # smbd signals its whole process group on exit
        self.addCleanup(self.stop)
        for _ in range(100):
            try:
                socket.create_connection(("127.0.0.1", self.port), 1).close()
                break
            except OSError:
                time.sleep(0.1)
        else:
            self.fail("smbd didn't start")
        self.path = rf"\\127.0.0.1:{self.port}\cold"
        self.op("folder", do="add", path=self.local)

    def stop(self):
        self.smbd.terminate()
        self.smbd.wait(10)

    def setup_nas(self, path=None, password=PASSWORD):
        return self.op("save", settings=self.form(nas_path=path or self.path, nas_user=self.user), password=password)

    def run_mode(self, mode):
        rc = plugin.run_task(mode, plugin.settings_to_cfg(self.stash))
        with open(os.path.join(self.tmp, "assets", plugin.STATUS_FILE)) as f:
            text = f.read()
        self.assertNotIn(PASSWORD, text)
        return rc, json.loads(text)

    def put(self, rel, data, mtime=1_700_000_000):
        path = os.path.join(self.local, rel)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "wb") as f:
            f.write(data)
        os.utime(path, (mtime, mtime))

    def test_connection_test_uses_user_and_password(self):
        self.setup_nas()
        got = self.op("test")
        self.assertEqual(got["stored_files"], 0)
        self.assertGreater(got["free_bytes"], 0)
        self.assertEqual(os.listdir(self.share), [], "the test cleans up")
        self.setup_nas(password="wrong")
        with self.assertRaisesRegex(cs.ColdStorageError, "wrong user name or password"):
            self.op("test")
        self.stash["nas_user"] = "nobody-here"       # Samba makes this a guest
        with self.assertRaisesRegex(cs.ColdStorageError, "guest|wrong user"):
            self.op("test")

    def test_wrong_share_read_only_and_down(self):
        self.setup_nas(self.path.replace("cold", "nope"))
        with self.assertRaisesRegex(cs.ColdStorageError, "no shared folder"):
            self.op("test")
        self.setup_nas(self.path.replace("cold", "ro"))
        with self.assertRaisesRegex(cs.ColdStorageError, "access denied"):
            self.op("test")
        self.setup_nas(r"\\127.0.0.1:1\cold")
        with self.assertRaisesRegex(cs.ColdStorageError, "can't reach"):
            self.op("test")

    def test_sync_restore_verify_in_a_subfolder(self):
        self.setup_nas(self.path + r"\stash\Töst")
        big = os.urandom(3_500_000) + b"video" * 400_000
        self.put("Studio X/Secret Title.mp4", big)
        self.put("notes.txt", b"hello")
        self.put("empty", b"")
        rc, st = self.run_mode("sync")
        self.assertEqual((rc, st["summary"]["uploaded"], st["summary"]["errors"]), (0, 3, []))
        root = os.path.join(self.share, "stash", "Töst")
        for d, dirs, files in os.walk(root):
            for n in dirs + files:
                self.assertNotRegex(n, "Secret|Studio|notes|mp4|part|lock")
            for n in files:
                with open(os.path.join(d, n), "rb") as f:
                    body = f.read()
                self.assertNotIn(b"Secret", body)
                self.assertFalse(body.startswith(b"\x1f\x8b"), "a stored object is encrypted, not plain gzip")
        shutil.rmtree(self.local)
        os.mkdir(self.local)
        rc, st = self.run_mode("download")
        self.assertEqual((rc, st["summary"]["downloaded"]), (0, 3))
        with open(os.path.join(self.local, "Studio X", "Secret Title.mp4"), "rb") as f:
            self.assertEqual(f.read(), big)
        self.assertEqual(os.stat(os.path.join(self.local, "notes.txt")).st_mtime, 1_700_000_000)
        self.put("notes.txt", b"changed", 1_700_009_000)
        rc, st = self.run_mode("sync")
        self.assertEqual((rc, st["summary"]["uploaded"]), (0, 1))
        rc, st = self.run_mode("verify")
        self.assertEqual((rc, st["summary"]["damaged"], st["summary"]["orphans"]), (0, [], 0))
        self.assertEqual(self.op("test")["stored_files"], 3)
        self.op("restore_key", recovery_code=coldcrypt.recovery_code(os.urandom(32)), replace=True)
        with self.assertRaisesRegex(cs.ColdStorageError, "doesn't match this key"):
            self.op("test")

    def test_moves_and_deletion_from_storage(self):
        """The encryption is bound to the object id, not the path: a moved file's object still opens."""
        self.setup_nas()
        for i in range(4):
            self.put(f"old/{i}", b"%d" % i * 5000)
        self.run_mode("sync")
        before = {os.path.join(d, n) for d, _, fs in os.walk(os.path.join(self.share, "objects")) for n in fs}
        os.rename(os.path.join(self.local, "old"), os.path.join(self.local, "new"))
        rc, st = self.run_mode("sync")
        self.assertEqual((rc, st["summary"]["moved"], st["summary"]["uploaded"]), (0, 4, 0))
        self.assertEqual(before, {os.path.join(d, n) for d, _, fs in os.walk(os.path.join(self.share, "objects")) for n in fs})
        self.assertEqual(self.run_mode("verify")[1]["summary"]["damaged"], [])
        for n in "01":
            os.unlink(os.path.join(self.local, "new", n))
        self.assertEqual(self.run_mode("sync")[1]["summary"]["kept_cold"], 2)

        def apply(action, search):
            d = self.op("compare_rows", states=["deleted"], search=search)
            token = self.op("compare_prepare", report=d["report"], action=action, all=True, states=["deleted"], search=search)["token"]
            self.assertEqual(plugin.run_task(plugin.APPLY, plugin.settings_to_cfg(self.stash), args={"token": token, "confirmed": True}), 0)
        apply("restore", "new/0")
        with open(os.path.join(self.local, "new", "0"), "rb") as f:
            self.assertEqual(f.read(), b"0" * 5000)
        apply("delete", "new/1")
        self.assertEqual(self.op("test")["stored_files"], 3)
        rc, st = self.run_mode("check")
        self.assertEqual((st["summary"]["orphans"], st["summary"]["missing_objects"]), (0, 0))
        self.assertFalse(os.path.exists(os.path.join(self.share, ".lock")))

    def test_several_folders_under_one_share(self):
        self.setup_nas()
        more = [os.path.join(self.tmp, n) for n in ("Likes", "Saved")]
        for path in more:
            os.mkdir(path)
            self.op("folder", do="add", path=path)
        self.put("x", b"x" * 5000)
        self.put("../Likes/1.mp4", b"1" * 5000)
        self.put("../Likes/2.mp4", b"2" * 5000)
        self.assertEqual(self.run_mode("sync")[1]["summary"]["uploaded"], 3)
        os.rename(os.path.join(more[0], "1.mp4"), os.path.join(more[1], "one.mp4"))
        summary = self.run_mode("sync")[1]["summary"]
        self.assertEqual((summary["moved"], summary["uploaded"]), (1, 0))
        self.assertEqual({f["name"]: f["files"] for f in self.op("settings")["folders"]}, {"library": 1, "Likes": 1, "Saved": 1})
        os.unlink(os.path.join(more[1], "one.mp4"))
        os.unlink(os.path.join(more[0], "2.mp4"))
        self.assertEqual(plugin.run_task("download", plugin.settings_to_cfg(self.stash), args={"folders": ["Saved"]}), 0)
        self.assertEqual((os.listdir(more[1]).count("one.mp4"), os.path.exists(os.path.join(more[0], "2.mp4"))), (1, False))
        self.assertEqual(self.run_mode("verify")[1]["summary"]["damaged"], [])

    def test_damaged_and_unreferenced_objects(self):
        self.setup_nas()
        self.put("a", b"a" * 5000)
        self.run_mode("sync")
        obj = [os.path.join(d, n) for d, _, fs in os.walk(os.path.join(self.share, "objects")) for n in fs][0]
        with open(obj, "r+b") as f:
            f.seek(30)
            f.write(b"!!!!")
        rc, st = self.run_mode("verify")
        self.assertEqual((rc, st["summary"]["damaged"]), (1, ["library/a"]))
        open(os.path.join(os.path.dirname(obj), "f" * 32), "w").close()
        self.assertEqual(self.run_mode("cleanup")[1]["summary"]["removed_orphans"], 1)
        self.assertEqual(self.run_mode("check")[1]["summary"]["orphans"], 0)

    def test_many_names_and_reconnect(self):
        store = smbnas.SmbStore(self.path, self.user, PASSWORD).connect()
        self.addCleanup(store.close)
        store.mkdir("d")
        for i in range(1500):
            open(os.path.join(self.share, "d", f"{i:0100d}"), "w").close()
        self.assertEqual(len(set(store.listdir("d"))), 1500)
        store.share.sock.close()                     # the network drops
        with self.assertRaises(smbnas.NasError) as e:
            store.exists("d")
        self.assertTrue(e.exception.lost)
        self.assertTrue(store.exists("d"), "the next request logs in again")

    def test_foreign_folder_refused_but_nas_folders_ignored(self):
        self.setup_nas()
        os.mkdir(os.path.join(self.share, "#recycle"))
        os.mkdir(os.path.join(self.share, "@eaDir"))
        self.op("test")
        open(os.path.join(self.share, "holiday.jpg"), "w").close()
        with self.assertRaisesRegex(cs.ColdStorageError, "isn't empty"):
            self.op("test")


class Samba2002Tests(SambaTests):
    PROTOCOLS = "server min protocol = SMB2_02\nserver max protocol = SMB2_02"


class Samba3OnlyTests(SambaTests):
    PROTOCOLS = "server min protocol = SMB3_00\nserver max protocol = SMB3_11"

    def test_says_so(self):
        self.setup_nas()
        with self.assertRaisesRegex(cs.ColdStorageError, "SMB2"):
            self.op("test")


for _n in [n for n in dir(SambaTests) if n.startswith("test_")]:
    setattr(Samba3OnlyTests, _n, None)               # only its own test


if __name__ == "__main__":
    unittest.main()
