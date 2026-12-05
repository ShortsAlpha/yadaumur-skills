#!/usr/bin/env python3
"""Tests for bulut.py. Temporary folders only: never the real ~/.claude, rclone config or Drive.

The round trips run the real rclone binary against its local backend (a temporary rclone config, a "remote"
that is a folder inside the temp folder), skipped when rclone is not installed. A thin wrapper around rclone
logs every call, adds Drive-like IDs to listings, can corrupt one upload or download (MD5 mismatch), hide
folders from their parent's listing (listing lag), drop a file into the target just before an upload (another
session taking the name) and turns `deletefile` into a move to a local trash folder (and fails unless
--drive-use-trash=true is given).

Run: py -3 test_bulut.py   (macOS: python3 test_bulut.py)
"""
from datetime import datetime
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unicodedata
import unittest
from unittest import mock

sys.dont_write_bytecode = True
HERE = Path(__file__).resolve().parent
SCRIPT = HERE / "bulut.py"
NOW = 1_800_000_000
TODAY = datetime.fromtimestamp(NOW).strftime("%Y-%m-%d")
REMOTE = "bulutlocal"


def _fake(*parts):  # fake secrets are assembled at runtime so scanners have nothing to match
    return "".join(parts).encode("ascii")


FAKE_PEM = _fake("-----BEGIN RSA PRIV", "ATE KEY-----\n")


def load_bulut():
    spec = importlib.util.spec_from_file_location("bulut_under_test", str(SCRIPT))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


bulut = load_bulut()
REAL_RCLONE = bulut.aktar.rclone_base({"rclone": ""}) if bulut.aktar else None

WRAPPER = r'''
import hashlib, json, os, shutil, subprocess, sys, tempfile
from pathlib import Path
args = sys.argv[1:]
with open(os.environ["WRAP_LOG"], "a", encoding="utf-8") as log:
    log.write(json.dumps(args) + "\n")
real = json.loads(os.environ["WRAP_REAL"])
remote = os.environ["WRAP_REMOTE"] + ":"
positional = [a for a in args if not a.startswith("-")]
cmd = positional[0] if positional else ""

def local_of(target):
    return Path(os.getcwd()) / target[len(remote):]

if cmd == "deletefile":
    if "--drive-use-trash=true" not in args:
        sys.stderr.write("wrapper: permanent delete requested\n")
        sys.exit(99)
    source = local_of(positional[1])
    trash = Path(os.environ["WRAP_TRASH"]) / positional[1][len(remote):]
    trash.parent.mkdir(parents=True, exist_ok=True)
    shutil.move(str(source), str(trash))
    sys.exit(0)
if cmd == "copyto":
    source, target = positional[1], positional[2]
    race = os.environ.get("WRAP_RACE")  # "<suffix>|<content>": another session writes that file first
    if race and target.startswith(remote) and target.endswith(race.split("|")[0]):
        theirs = local_of(target)
        theirs.parent.mkdir(parents=True, exist_ok=True)
        theirs.write_bytes(race.split("|", 1)[1].encode("utf-8"))
    corrupt_up = os.environ.get("WRAP_CORRUPT_UPLOAD")
    corrupt_down = os.environ.get("WRAP_CORRUPT_DOWNLOAD")
    if corrupt_up and target.startswith(remote) and target.endswith(corrupt_up):
        bad = Path(tempfile.mkdtemp()) / "corrupt"
        bad.write_bytes(Path(source).read_bytes() + b"!")
        args[args.index(source)] = str(bad)
    if corrupt_down and source.startswith(remote) and source.endswith(corrupt_down):
        done = subprocess.run(real + args)
        with open(target, "ab") as handle:
            handle.write(b"!")
        sys.exit(done.returncode)
done = subprocess.run(real + args, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
sys.stderr.write(done.stderr.decode("utf-8", "replace"))
out = done.stdout
if cmd == "lsjson" and done.returncode == 0 and not os.environ.get("WRAP_NO_ID"):
    folder = args[-1][len(remote):].strip("/")
    items = json.loads(out.decode("utf-8") or "[]")
    dup = os.environ.get("WRAP_DUP_NAME")  # a second file of that name (a parallel session's duplicate)
    if dup:
        items += [dict(item, ID="id-dup", Hashes={"md5": "0" * 32}) for item in items
                  if not item["IsDir"] and item["Name"] == dup]
    hidden = os.environ.get("WRAP_HIDE_DIRS")
    if hidden:
        items = [item for item in items if not (item["IsDir"] and item["Name"] in hidden.split("|"))]
    for item in items:
        full = "/".join(p for p in (folder, item["Path"]) if p)
        item["ID"] = "id-" + hashlib.md5(full.casefold().encode("utf-8")).hexdigest()[:12]
    out = json.dumps(items).encode("utf-8")
sys.stdout.buffer.write(out)
sys.exit(done.returncode)
'''


def md5(data):
    return hashlib.md5(data).hexdigest()


def fake_id(path):
    return "id-" + md5(path.casefold().encode("utf-8"))[:12]


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="bulut-test-")).resolve()
        self.home = self.tmp / "home"
        self.home.mkdir()
        self.bulut_home = self.tmp / "bulut-home"
        self.aktar_home = self.tmp / "aktar-home"
        for folder in (self.bulut_home, self.aktar_home):
            folder.mkdir()
        (self.tmp / "wrap_rclone.py").write_text(WRAPPER, encoding="utf-8")
        (self.tmp / "rclone.conf").write_text("", encoding="utf-8")
        self.log = self.tmp / "rclone.log"
        self.trash = self.tmp / "trash"
        self.depot = self.tmp / "Depot"
        self.downloads = self.tmp / "downloads"
        self.env = {k: v for k, v in os.environ.items()
                    if not k.startswith(("CLAUDE", "AKTAR", "BULUT", "RCLONE", "WRAP"))}
        self.env.update(HOME=str(self.home), USERPROFILE=str(self.home), AKTAR_HOME=str(self.aktar_home),
                        BULUT_HOME=str(self.bulut_home), BULUT_NOW=str(NOW), AKTAR_RETRY_SCALE="0.01",
                        RCLONE_CONFIG=str(self.tmp / "rclone.conf"), WRAP_LOG=str(self.log),
                        WRAP_REAL=json.dumps(REAL_RCLONE or []), WRAP_REMOTE=REMOTE, WRAP_TRASH=str(self.trash),
                        RCLONE_USE_JSON_LOG="true")  # bulut must never depend on rclone's log format
        self.env["RCLONE_CONFIG_%s_TYPE" % REMOTE.upper()] = "local"
        self.write_config(remote=REMOTE, root="Depot", get_dir=str(self.downloads),
                          rclone=[sys.executable, str(self.tmp / "wrap_rclone.py")])

    def tearDown(self):
        shutil.rmtree(str(self.tmp), ignore_errors=True)

    def write_config(self, **values):
        (self.bulut_home / "config.json").write_text(json.dumps(values), encoding="utf-8")

    def run_bulut(self, *args, expect=0, extra=None, script=SCRIPT):
        env = dict(self.env)
        env.update(extra or {})
        done = subprocess.run([sys.executable, str(script)] + list(args), stdout=subprocess.PIPE,
                              stderr=subprocess.PIPE, cwd=str(self.tmp), env=env, timeout=300)
        out, err = done.stdout.decode("utf-8"), done.stderr.decode("utf-8")
        if expect is not None:
            self.assertEqual(done.returncode, expect, "stdout:\n%s\nstderr:\n%s" % (out, err))
        return out, err

    def run_json(self, *args, expect=0, extra=None):
        out, err = self.run_bulut(*(list(args) + ["--json"]), expect=expect, extra=extra)
        try:
            return json.loads(out)
        except ValueError:
            self.fail("no JSON on stdout:\n%s\nstderr:\n%s" % (out, err))

    def make(self, relative, data=b"hello\n"):
        path = self.tmp / "src" / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
        return path

    def calls(self):
        if not self.log.exists():
            return []
        return [json.loads(line) for line in self.log.read_text(encoding="utf-8").splitlines()]

    def remote_files(self):
        base = self.depot
        return sorted(p.relative_to(base).as_posix() for p in base.rglob("*") if p.is_file()) if base.exists() else []


# ---------------------------------------------------------------- without rclone

class UnitTest(Base):
    def test_key_folds_case_diacritics_turkish_i_and_whitespace(self):
        key = bulut.key
        for a, b in (("İpucu", "ipucu"), ("ıpucu", "IPUCU"), ("KIRMIZI ışık", "kirmizi IŞIK"), ("İĞNE", "igne"),
                     ("Ekran Görüntüleri", "ekran goruntuleri"), ("ŞİŞLİ", "sisli"), ("Café", "CAFE"),
                     (unicodedata.normalize("NFD", "Görsel"), "görsel"), ("App  Store\tConnect ", " app store connect"),
                     ("Straße", "STRASSE")):
            self.assertEqual(key(a), key(b), (a, b))
        self.assertNotEqual(key("App Store"), key("AppStore"))
        self.assertNotEqual(key("v1"), key("v2"))

    def test_parse_path(self):
        parse = bulut.parse_path
        self.assertEqual(parse("  MyApp /  App   Store Connect /"), ["MyApp", "App Store Connect"])
        self.assertEqual(parse("/MyApp/Docs"), ["MyApp", "Docs"])
        self.assertEqual(parse(unicodedata.normalize("NFD", "Görsel")), ["Görsel"])
        self.assertEqual(parse("", allow_empty=True), [])
        for bad in ("", "   ", "/", "a//b", "a/ /b", "a/./b", "a/../b", "..", "a\\b", "a/b\x07c"):
            with self.assertRaises(bulut.UsageError, msg=repr(bad)):
                parse(bad)

    def test_bad_paths_are_usage_errors_before_any_rclone_call(self):
        source = self.make("a.txt")
        for bad in ("MyApp//Docs", "MyApp/../x", "MyApp\\Docs", " / "):
            out, err = self.run_bulut("put", str(source), "--to", bad, expect=2)
            self.assertIn("bulut: error:", err)
        self.run_bulut("put", str(source), "--to", "MyApp", "--batch", "a/b", expect=2)
        self.run_bulut("put", str(source), "--to", "MyApp", "--batch", "x", "--flat", expect=2)
        self.run_bulut("ls", "--depth", "0", expect=2)
        data = self.run_json("get", "a//b", expect=2)
        self.assertEqual((data["ok"], data["exit"]), (False, 2))
        data = self.run_json("put", str(source), expect=2)  # argparse: --to missing
        self.assertEqual((data["ok"], data["exit"]), (False, 2))
        self.assertIn("--to", data["error"])
        self.assertEqual(self.calls(), [])

    def test_config_precedence(self):
        akt = self.tmp / "akt"
        own = self.tmp / "own"
        for folder in (akt, own):
            folder.mkdir()
        env = {"AKTAR_HOME": str(akt), "BULUT_HOME": str(own), "AKTAR_RCLONE": ""}
        with mock.patch.dict(os.environ, env):
            cfg, problems = bulut.load_config()
            self.assertEqual(problems, [])
            self.assertEqual((cfg["remote"], cfg["root"], cfg["rclone"]), ("gdrive", "Claude", ""))
            self.assertEqual(cfg["get_path"], Path.home() / "Downloads" / "bulut")
            (akt / "config.json").write_text(json.dumps({"remote": "akt-remote:", "rclone": "/opt/rc",
                                                         "drive_root": "ignored", "device": "pc"}), encoding="utf-8")
            cfg, _ = bulut.load_config()
            self.assertEqual((cfg["remote"], cfg["rclone"], cfg["root"]), ("akt-remote", "/opt/rc", "Claude"))
            self.assertEqual(cfg["sources"]["remote"], "aktar")
            (own / "config.json").write_text(json.dumps({"remote": "own", "root": " Archive / Depot ",
                                                         "get_dir": "dl"}), encoding="utf-8")
            cfg, _ = bulut.load_config()
            self.assertEqual((cfg["remote"], cfg["rclone"], cfg["root"]), ("own", "/opt/rc", "Archive/Depot"))
            self.assertEqual(cfg["get_path"], Path.home() / "dl")
            self.assertEqual(cfg["sources"]["remote"], "bulut")
            (own / "config.json").write_text(json.dumps({"root": "a/../b", "remote": 5}), encoding="utf-8")
            cfg, problems = bulut.load_config()
            self.assertEqual(len(problems), 2)
            self.assertEqual(cfg["root"], "Claude")
            (own / "config.json").write_text("{nope", encoding="utf-8")
            self.assertEqual(len(bulut.load_config()[1]), 1)

    def test_missing_aktar_is_a_clear_error(self):
        lonely = self.tmp / "elsewhere" / "skills" / "bulut" / "scripts"
        lonely.mkdir(parents=True)
        shutil.copy(str(SCRIPT), str(lonely / "bulut.py"))
        out, err = self.run_bulut("doctor", expect=1, script=lonely / "bulut.py")
        self.assertIn("aktar skill was not found", err)
        self.assertIn("install.sh", err)

    def test_aktar_is_found_through_a_linked_skills_folder(self):
        # ~/.claude/skills/<name> are links into the repo: the resolved path or the installed sibling works
        skills = self.home / ".claude" / "skills"
        (skills / "bulut" / "scripts").mkdir(parents=True)
        shutil.copytree(str(HERE.parent.parent / "aktar" / "scripts"), str(skills / "aktar" / "scripts"),
                        ignore=shutil.ignore_patterns("test_*", "__pycache__"))
        lonely = self.tmp / "elsewhere" / "bulut.py"
        lonely.parent.mkdir()
        shutil.copy(str(SCRIPT), str(lonely))
        out, err = self.run_bulut("doctor", "--json", expect=None, script=lonely)
        self.assertNotIn("aktar skill was not found", err)
        self.assertEqual(json.loads(out)["checks"][0]["text"], "aktar: %s" % (skills / "aktar" / "scripts" / "aktar.py"))


# ---------------------------------------------------------------- round trips through rclone's local backend

@unittest.skipUnless(REAL_RCLONE, "rclone is not installed")
class RcloneTest(Base):
    def test_folder_matching_creation_and_same_day_batch_reuse(self):
        first = self.run_json("put", str(self.make("a.png", b"A")), "--to", "MyApp/App Store Connect")
        target = "MyApp/App Store Connect/" + TODAY
        self.assertEqual(first["target"], target)
        self.assertEqual(first["created_folders"], [".", "MyApp", "MyApp/App Store Connect", target])
        self.assertEqual(first["files"][0]["status"], "uploaded")
        self.assertEqual(first["link"], bulut.FOLDER_URL % fake_id("Depot/" + target))
        second = self.run_json("put", str(self.make("b.png", b"B")), "--to", " myapp / APP  store connect")
        self.assertEqual(second["target"], target)
        self.assertEqual(second["created_folders"], [])
        self.assertEqual(self.remote_files(), [target + "/a.png", target + "/b.png"])
        # Turkish dotted/dotless i and diacritics
        self.run_json("put", str(self.make("c.png", b"C")), "--to", "İpucu Ekran Görüntüleri", "--flat")
        for spelling in ("ipucu ekran goruntuleri", "IPUCU EKRAN GÖRÜNTÜLERİ", "ıpucu ekran görüntüleri"):
            data = self.run_json("put", str(self.make("c.png", b"C")), "--to", spelling, "--flat")
            self.assertEqual(data["target"], "İpucu Ekran Görüntüleri")
            self.assertEqual(data["files"][0]["status"], "skipped")
        self.assertEqual(sorted(p.name for p in self.depot.iterdir()), ["MyApp", "İpucu Ekran Görüntüleri"])

    def test_duplicate_folders_are_refused(self):
        (self.depot / "Cafe").mkdir(parents=True)
        (self.depot / "Café").mkdir()
        out, err = self.run_bulut("put", str(self.make("a.png")), "--to", "cafe/Shots", expect=1)
        self.assertIn('"Cafe"', err)
        self.assertIn('"Café"', err)
        self.assertIn("ask the user", err)
        self.assertIn("bulut: error: ambiguous:", err)
        self.assertFalse(any(call[0] in ("copyto", "mkdir") for call in self.calls()))
        self.run_bulut("ls", "CAFE", expect=1)
        self.run_bulut("get", "cafe", expect=1)

    def test_batch_label_and_flat(self):
        data = self.run_json("put", str(self.make("a.png", b"1")), "--to", "MyApp/Shots", "--batch", " v1.2 ")
        self.assertEqual(data["batch"], TODAY + " v1.2")
        data = self.run_json("put", str(self.make("b.png", b"2")), "--to", "MyApp/Shots", "--batch", "V1.2")
        self.assertEqual(data["target"], "MyApp/Shots/%s v1.2" % TODAY)
        data = self.run_json("put", str(self.make("c.png", b"3")), "--to", "MyApp/Shots")
        self.assertEqual(data["target"], "MyApp/Shots/" + TODAY)
        data = self.run_json("put", str(self.make("d.png", b"4")), "--to", "MyApp/Shots", "--flat")
        self.assertIsNone(data["batch"])
        self.assertEqual(self.remote_files(), ["MyApp/Shots/%s v1.2/a.png" % TODAY, "MyApp/Shots/%s v1.2/b.png" % TODAY,
                                               "MyApp/Shots/%s/c.png" % TODAY, "MyApp/Shots/d.png"])
        tomorrow = self.run_json("put", str(self.make("e.png", b"5")), "--to", "MyApp/Shots",
                                 extra={"BULUT_NOW": str(NOW + 86400)})
        self.assertNotEqual(tomorrow["target"], "MyApp/Shots/" + TODAY)

    def test_same_md5_skip_rename_and_overwrite(self):
        folder = self.depot / "MyApp" / "Docs"
        self.run_json("put", str(self.make("a.txt", b"one")), "--to", "MyApp/Docs", "--flat")
        data = self.run_json("put", str(self.make("a.txt", b"one")), "--to", "MyApp/Docs", "--flat")
        self.assertEqual(data["files"][0]["status"], "skipped")
        self.assertEqual(data["counts"], {"skipped": 1})
        data = self.run_json("put", str(self.make("a.txt", b"two")), "--to", "MyApp/Docs", "--flat")
        self.assertEqual((data["files"][0]["status"], data["files"][0]["remote"]), ("renamed", "MyApp/Docs/a (2).txt"))
        data = self.run_json("put", str(self.make("A.TXT", b"three")), "--to", "MyApp/Docs", "--flat")
        self.assertEqual(data["files"][0]["remote"], "MyApp/Docs/A (3).TXT")
        data = self.run_json("put", str(self.make("a.txt", b"two")), "--to", "MyApp/Docs", "--flat")
        self.assertEqual(data["files"][0]["status"], "renamed")  # a.txt differs; "a (2).txt" is another name
        (self.depot / "MyApp" / "Docs" / "a (4).txt").unlink()
        data = self.run_json("put", str(self.make("a.txt", b"four")), "--to", "MyApp/Docs", "--flat", "--overwrite")
        self.assertEqual((data["files"][0]["status"], data["files"][0]["remote"]), ("overwritten", "MyApp/Docs/a.txt"))
        self.assertEqual((folder / "a.txt").read_bytes(), b"four")
        self.assertEqual((folder / "a (2).txt").read_bytes(), b"two")
        self.assertEqual(sorted(p.name for p in folder.iterdir()), ["A (3).TXT", "a (2).txt", "a.txt"])
        out, _ = self.run_bulut("put", str(self.make("a.txt", b"four")), "--to", "MyApp/Docs", "--flat")
        self.assertIn("skipped", out)

    def test_two_local_files_with_one_name_do_not_collide(self):
        one, two = self.make("x/pic.png", b"1"), self.make("y/pic.png", b"2")
        data = self.run_json("put", str(one), str(two), "--to", "MyApp", "--flat")
        self.assertEqual([f["status"] for f in data["files"]], ["uploaded", "renamed"])
        self.assertEqual(self.remote_files(), ["MyApp/pic (2).png", "MyApp/pic.png"])

    def test_recursive_folder_upload_skips_junk(self):
        for relative in ("shots/iphone/1.png", "shots/ipad/2.png", "shots/.DS_Store", "shots/iphone/Thumbs.db",
                         "shots/desktop.ini", "shots/.git/config", "shots/notes.md"):
            self.make(relative, relative.encode())
        data = self.run_json("put", str(self.tmp / "src" / "shots"), "--to", "MyApp/Store")
        base = "MyApp/Store/%s/shots/" % TODAY
        self.assertEqual(self.remote_files(), [base + "ipad/2.png", base + "iphone/1.png", base + "notes.md"])
        self.assertEqual(len(data["ignored"]), 3)
        self.assertEqual(data["counts"], {"uploaded": 3})
        # again into the same batch: everything is already there, the sub-folders are matched
        data = self.run_json("put", str(self.tmp / "src" / "shots"), "--to", "myapp/store")
        self.assertEqual(data["counts"], {"skipped": 3})
        self.assertEqual(data["created_folders"], [])

    def test_secrets_are_refused_before_anything_is_uploaded(self):
        good = self.make("good.png", b"png")
        env = self.make(".env", b"A=1")
        out, err = self.run_bulut("put", str(good), str(env), "--to", "MyApp", expect=3)
        self.assertIn(".env", err)
        self.assertIn("--allow-sensitive", err)
        folder = self.tmp / "src" / "bundle"
        self.make("bundle/readme.txt", b"hi")
        self.make("bundle/deploy/server.txt", FAKE_PEM)
        data = self.run_json("put", str(good), str(folder), "--to", "MyApp", expect=3)
        self.assertEqual(data["exit"], 3)
        self.assertIn("server.txt", data["refused"][0]["path"])
        self.assertEqual(self.calls(), [])
        self.assertFalse(self.depot.exists())
        data = self.run_json("put", str(env), "--to", "MyApp", "--flat", "--allow-sensitive")
        self.assertEqual(data["counts"], {"uploaded": 1})

    def test_md5_mismatch_goes_to_the_trash_and_the_rest_stay(self):
        files = [str(self.make(name, name.encode())) for name in ("a.txt", "b.txt", "c.txt")]
        data = self.run_json("put", *files, "--to", "MyApp", "--flat", expect=1,
                             extra={"WRAP_CORRUPT_UPLOAD": "/b.txt"})
        self.assertFalse(data["ok"])
        status = {f["name"]: f["status"] for f in data["files"]}
        self.assertEqual(status, {"a.txt": "uploaded", "b.txt": "failed", "c.txt": "uploaded"})
        failed = next(f for f in data["files"] if f["name"] == "b.txt")
        self.assertIn("MD5 mismatch", failed["error"])
        self.assertTrue(failed["trashed"])
        self.assertEqual(self.remote_files(), ["MyApp/a.txt", "MyApp/c.txt"])
        self.assertTrue((self.trash / "Depot" / "MyApp" / "b.txt").is_file())
        deletes = [call for call in self.calls() if call[0] == "deletefile"]
        self.assertEqual(len(deletes), 1)
        self.assertIn("--drive-use-trash=true", deletes[0])
        out, err = self.run_bulut("put", *files, "--to", "MyApp", "--flat", expect=1,
                                  extra={"WRAP_CORRUPT_UPLOAD": "/b.txt"})
        self.assertIn("the failed file(s) are not on Drive", out)

    def test_overwrite_with_a_persistent_md5_mismatch_keeps_the_file(self):
        self.run_json("put", str(self.make("a.txt", b"original")), "--to", "MyApp", "--flat")
        data = self.run_json("put", str(self.make("a.txt", b"new")), "--to", "MyApp", "--flat", "--overwrite",
                             expect=1, extra={"WRAP_CORRUPT_UPLOAD": "/a.txt"})
        entry = data["files"][0]
        self.assertEqual(entry["status"], "unverified")
        self.assertIn("Manage versions", entry["error"])
        self.assertEqual(entry["link"], bulut.FILE_URL % fake_id("Depot/MyApp/a.txt"))
        self.assertFalse(data["ok"])
        self.assertEqual([call for call in self.calls() if call[0] == "deletefile"], [])
        self.assertEqual((self.depot / "MyApp" / "a.txt").read_bytes(), b"new!")  # left in place, not trashed
        self.assertFalse(self.trash.exists())
        out, _ = self.run_bulut("put", str(self.make("a.txt", b"newer")), "--to", "MyApp", "--flat", "--overwrite",
                                expect=1, extra={"WRAP_CORRUPT_UPLOAD": "/a.txt"})
        self.assertIn("unverified", out)
        self.assertIn("may be on Drive but are not verified", out)

    def test_every_call_forces_the_trash_and_uploads_keep_revisions(self):
        self.run_json("put", str(self.make("a.txt", b"1")), "--to", "MyApp", "--flat")
        self.run_json("put", str(self.make("a.txt", b"2")), "--to", "MyApp", "--flat", "--overwrite")
        self.run_json("get", "MyApp/a.txt", "--dest", str(self.tmp / "dl"))
        self.run_bulut("ls")
        self.run_bulut("doctor")
        calls = [call for call in self.calls() if call[0] not in ("version", "listremotes", "config")]
        self.assertTrue(calls)
        for call in calls:
            self.assertIn("--drive-use-trash=true", call, call)
        uploads = [call for call in calls if call[0] == "copyto" and call[-1].startswith(REMOTE + ":")]
        self.assertEqual(len(uploads), 2)
        for call in uploads:
            self.assertIn("--drive-keep-revision-forever", call)
            self.assertNotIn("-v", call)
        for flag in ("--ignore-existing", "--error-on-no-transfer"):
            self.assertIn(flag, uploads[0])
            self.assertNotIn(flag, uploads[1])
        for flag in ("--ignore-times", "--ignore-checksum", "--ignore-size"):  # rclone never removes an overwrite
            self.assertNotIn(flag, uploads[0])
            self.assertIn(flag, uploads[1])

    def test_folders_are_created_once_even_while_listings_lag(self):
        for relative in ("shots/a.png", "shots/b.png", "shots/sub/c.png", "shots/sub/d.png"):
            self.make(relative, relative.encode())
        data = self.run_json("put", str(self.tmp / "src" / "shots"), "--to", "MyApp",
                             extra={"WRAP_HIDE_DIRS": "shots|sub|" + TODAY})
        self.assertEqual(data["counts"], {"uploaded": 4})
        mkdirs = [call[-1] for call in self.calls() if call[0] == "mkdir"]
        self.assertEqual(len(mkdirs), len(set(mkdirs)), mkdirs)
        self.assertEqual(sorted(m.split(":", 1)[1] for m in mkdirs),
                         ["Depot", "Depot/MyApp", "Depot/MyApp/" + TODAY, "Depot/MyApp/%s/shots" % TODAY,
                          "Depot/MyApp/%s/shots/sub" % TODAY])
        self.assertIsNone(data["link"])  # the batch folder never showed up in a listing: no id, no link
        base = "MyApp/%s/shots/" % TODAY
        self.assertEqual(self.remote_files(), [base + "a.png", base + "b.png", base + "sub/c.png", base + "sub/d.png"])

    def test_upload_results_do_not_depend_on_rclone_logging(self):
        quiet = {"RCLONE_LOG_FILE": str(self.tmp / "rclone-own.log"), "RCLONE_USE_JSON_LOG": "true"}
        for extra in (quiet, {"RCLONE_USE_JSON_LOG": "true"}):
            for name in ("a.png", "b.png"):
                (self.depot / "MyApp" / name).unlink() if (self.depot / "MyApp" / name).exists() else None
            data = self.run_json("put", str(self.make("a.png", b"new")), "--to", "MyApp", "--flat", extra=extra)
            self.assertEqual(data["files"][0]["status"], "uploaded")
            data = self.run_json("put", str(self.make("a.png", b"changed")), "--to", "MyApp", "--flat", extra=extra)
            self.assertEqual((data["files"][0]["status"], data["files"][0]["remote"]), ("renamed", "MyApp/a (2).png"))
            data = self.run_json("put", str(self.make("b.png", b"mine")), "--to", "MyApp", "--flat",
                                 extra=dict(extra, WRAP_RACE="/b.png|theirs"))
            self.assertEqual(data["files"][0]["status"], "renamed")
            (self.depot / "MyApp" / "a (2).png").unlink()
            (self.depot / "MyApp" / "b (2).png").unlink()
        uploads = [call for call in self.calls() if call[0] == "copyto"]
        self.assertEqual(len(uploads), 8)  # 2 x (new, renamed, taken + renamed): no blind retries

    def test_a_mismatch_with_two_files_of_that_name_trashes_nothing(self):
        data = self.run_json("put", str(self.make("b.txt", b"b")), "--to", "MyApp", "--flat", expect=1,
                             extra={"WRAP_CORRUPT_UPLOAD": "/b.txt", "WRAP_DUP_NAME": "b.txt"})
        entry = data["files"][0]
        self.assertEqual(entry["status"], "unverified")
        self.assertIn("2 files are named b.txt", entry["error"])
        self.assertEqual([call for call in self.calls() if call[0] == "deletefile"], [])
        self.assertTrue((self.depot / "MyApp" / "b.txt").is_file())

    def test_a_name_taken_meanwhile_is_never_replaced(self):
        self.run_json("put", str(self.make("seed.txt", b"s")), "--to", "MyApp", "--flat")
        data = self.run_json("put", str(self.make("01.png", b"mine")), "--to", "MyApp", "--flat",
                             extra={"WRAP_RACE": "/01.png|theirs"})
        entry = data["files"][0]
        self.assertEqual((entry["status"], entry["remote"]), ("renamed", "MyApp/01 (2).png"))
        self.assertEqual((self.depot / "MyApp" / "01.png").read_bytes(), b"theirs")
        self.assertEqual((self.depot / "MyApp" / "01 (2).png").read_bytes(), b"mine")
        data = self.run_json("put", str(self.make("02.png", b"same")), "--to", "MyApp", "--flat",
                             extra={"WRAP_RACE": "/02.png|same"})
        self.assertEqual((data["files"][0]["status"], data["files"][0]["remote"]), ("skipped", "MyApp/02.png"))
        self.assertEqual(sorted(p.name for p in (self.depot / "MyApp").iterdir()),
                         ["01 (2).png", "01.png", "02.png", "seed.txt"])

    def test_get_verifies_and_never_overwrites_without_overwrite(self):
        self.run_json("put", str(self.make("x.txt", b"remote")), "--to", "MyApp/Docs", "--flat")
        dest = self.tmp / "dl"
        data = self.run_json("get", "myapp/DOCS/X.TXT", "--dest", str(dest))
        self.assertEqual(data["files"][0]["md5"], md5(b"remote"))
        self.assertEqual((dest / "x.txt").read_bytes(), b"remote")
        (dest / "x.txt").write_bytes(b"local edit")
        self.run_json("get", "MyApp/Docs/x.txt", "--dest", str(dest))
        self.assertEqual((dest / "x.txt").read_bytes(), b"local edit")
        self.assertEqual((dest / "x (2).txt").read_bytes(), b"remote")
        self.run_json("get", "MyApp/Docs/x.txt", "--dest", str(dest), "--overwrite")
        self.assertEqual((dest / "x.txt").read_bytes(), b"remote")
        self.assertEqual(sorted(p.name for p in dest.iterdir()), ["x (2).txt", "x.txt"])  # no staging left
        # default destination: get_dir from the config
        self.run_json("get", "MyApp/Docs/x.txt")
        self.assertEqual((self.downloads / "x.txt").read_bytes(), b"remote")
        # a corrupted download saves nothing
        out, err = self.run_bulut("get", "MyApp/Docs/x.txt", "--dest", str(dest), expect=1,
                                  extra={"WRAP_CORRUPT_DOWNLOAD": "/x.txt"})
        self.assertIn("MD5 mismatch", err)
        self.assertEqual(sorted(p.name for p in dest.iterdir()), ["x (2).txt", "x.txt"])
        self.run_bulut("get", "MyApp/Docs/missing.txt", "--dest", str(dest), expect=1)

    def test_get_folder_recursively(self):
        for relative in ("shots/a.png", "shots/sub/b.png"):
            self.make(relative, relative.encode())
        self.run_json("put", str(self.tmp / "src" / "shots"), "--to", "MyApp/Store", "--flat")
        dest = self.tmp / "dl"
        data = self.run_json("get", "myapp/store", "--dest", str(dest))
        self.assertEqual(data["type"], "folder")
        self.assertEqual((dest / "Store" / "shots" / "sub" / "b.png").read_bytes(), b"shots/sub/b.png")
        self.run_json("get", "MyApp/Store", "--dest", str(dest))
        self.assertTrue((dest / "Store (2)" / "shots" / "a.png").is_file())
        (dest / "Store" / "shots" / "a.png").write_bytes(b"edited")
        (dest / "Store" / "keep.txt").write_bytes(b"mine")
        self.run_json("get", "MyApp/Store", "--dest", str(dest), "--overwrite")
        self.assertEqual((dest / "Store" / "shots" / "a.png").read_bytes(), b"shots/a.png")
        self.assertEqual((dest / "Store" / "keep.txt").read_bytes(), b"mine")
        self.assertEqual(sorted(p.name for p in dest.iterdir()), ["Store", "Store (2)"])

    def test_ls_link_and_doctor(self):
        out, _ = self.run_bulut("ls")
        self.assertIn("does not exist yet", out)
        self.assertFalse(self.run_json("ls")["exists"])
        out, _ = self.run_bulut("doctor")
        self.assertIn("does not exist yet", out)
        self.run_bulut("link", expect=1)
        self.make("tree/deep/d.txt", b"d")
        self.run_json("put", str(self.make("top.txt", b"t")), str(self.tmp / "src" / "tree"), "--to", "MyApp/Docs",
                      "--flat")
        self.run_json("put", str(self.make("z.txt", b"z")), "--to", "Other", "--flat")
        data = self.run_json("ls")
        self.assertEqual([(e["path"], e["type"], e["depth"]) for e in data["entries"]],
                         [("MyApp", "folder", 1), ("MyApp/Docs", "folder", 2), ("Other", "folder", 1),
                          ("Other/z.txt", "file", 2)])
        data = self.run_json("ls", "myapp/docs", "--depth", "3")
        self.assertEqual([e["path"] for e in data["entries"]],
                         ["MyApp/Docs/tree", "MyApp/Docs/tree/deep", "MyApp/Docs/tree/deep/d.txt", "MyApp/Docs/top.txt"])
        self.assertEqual(data["entries"][-1]["size"], 1)
        self.assertEqual(data["link"], bulut.FOLDER_URL % fake_id("Depot/MyApp/Docs"))
        out, _ = self.run_bulut("ls", "MyApp", "--depth", "1")
        self.assertIn("Docs/", out)
        self.assertNotIn("top.txt", out)
        out, _ = self.run_bulut("ls", "MyApp/Docs/top.txt")
        self.assertIn("top.txt", out)
        self.run_bulut("ls", "MyApp/Nope", expect=1)
        out, _ = self.run_bulut("link", "myapp/docs")
        self.assertEqual(out.strip(), bulut.FOLDER_URL % fake_id("Depot/MyApp/Docs"))
        out, _ = self.run_bulut("link", "MyApp/Docs/TOP.txt")
        self.assertEqual(out.strip(), bulut.FILE_URL % fake_id("Depot/MyApp/Docs/top.txt"))
        out, _ = self.run_bulut("link")
        self.assertEqual(out.strip(), bulut.FOLDER_URL % fake_id("Depot"))
        out, _ = self.run_bulut("doctor")
        self.assertIn("listable (2 entries)", out)
        # a remote without Drive ids: no link, no crash
        data = self.run_json("put", str(self.make("n.txt", b"n")), "--to", "Other", "--flat",
                             extra={"WRAP_NO_ID": "1"})
        self.assertIsNone(data["link"])
        out, _ = self.run_bulut("put", str(self.make("n2.txt", b"n2")), "--to", "Other", "--flat",
                                extra={"WRAP_NO_ID": "1"})
        self.assertIn("Folder: %s:Depot/Other" % REMOTE, out)
        out, err = self.run_bulut("link", "Other", expect=1, extra={"WRAP_NO_ID": "1"})
        self.assertIn("no Drive id", err)


if __name__ == "__main__":
    unittest.main(verbosity=2)
