#!/usr/bin/env python3
"""Tests for aktar.py. Temporary folders only: never the real ~/.claude, rclone config, Drive or vault.

A fake rclone (written into the temp folder) stores "Drive" files in a local folder and moves deleted
files to a local trash. The vault is a pair of temporary git clones of a bare repository, so commit,
pull and push are exercised for real. When a real rclone is installed, one more test runs the same
round trip against rclone's local backend (skipped otherwise).

Run: py -3 test_aktar.py   (macOS: python3 test_aktar.py)
"""
import hashlib
import http.server
import json
import os
from pathlib import Path
import shutil
import stat
import subprocess
import sys
import tempfile
import threading
import time
import unicodedata
import unittest
from unittest import mock
import zipfile

sys.dont_write_bytecode = True
HERE = Path(__file__).resolve().parent
SCRIPT = HERE / "aktar.py"
DAY = 86400

# Fake secrets for the detection tests. They are assembled at runtime from pieces, so the literal never
# appears in this file and secret scanners (GitHub push protection) have nothing to match.
def _fake(*parts):
    return "".join(parts).encode("ascii")


FAKE_PEM_RSA = _fake("-----BEGIN RSA PRIV", "ATE KEY-----\n")
FAKE_PEM_OPENSSH = _fake("-----BEGIN OPENSSH PRIV", "ATE KEY-----\n")
FAKE_PGP = _fake("-----BEGIN PGP PRIV", "ATE KEY BLOCK-----\n")
FAKE_GITHUB = _fake("gh", "p_", "a1B2" * 9)
FAKE_AWS = _fake("AK", "IA", "ABCDEFGHIJ", "234567")
FAKE_SLACK = _fake("xo", "xb-", "1234567890", "-", "abcdefghij", "KLMN")
FAKE_SK = _fake("s", "k-", "proj-", "Ab3dEf6hIj9kLm2n", "Op5qRs8tUv1wXy4z")
FAKE_GOOGLE = _fake("AI", "za", "SyA1b2C3d4E5f6G7h8", "I9j0K1l2M3n4O5p6q")

FAKE_RCLONE = r'''
import hashlib, json, os, shutil, sys
from pathlib import Path
root = Path(os.environ["FAKE_RCLONE_ROOT"])
args = sys.argv[1:]
with open(os.environ["FAKE_RCLONE_LOG"], "a", encoding="utf-8") as log:
    log.write(json.dumps(args) + "\n")
REMOTES = os.environ.get("FAKE_RCLONE_REMOTES", "gdrive").split(",")
VALUE_FLAGS = {"--max-depth", "--stats", "--stats-log-level"}
flags, pos, i = [], [], 0
while i < len(args):
    if args[i].startswith("--"):
        flags.append(args[i])
        if args[i] in VALUE_FLAGS:
            i += 1
    else:
        pos.append(args[i])
    i += 1
cmd = pos[0] if pos else ""

def remote_path(target):
    remote, sep, path = target.partition(":")
    if not sep or len(remote) < 2:
        return None  # a local path (C:\\... included)
    if remote not in REMOTES:
        sys.stderr.write("ERROR : didn't find section in config file (%s)\n" % remote)
        sys.exit(1)
    base = root / "store" / remote
    base.mkdir(parents=True, exist_ok=True)  # a configured remote's root always exists
    return base / path.strip("/") if path.strip("/") else base

if cmd == "config" and pos[1:2] == ["dump"]:
    section = {"type": "drive", "scope": "drive.file", "token": '{"access_token":"FAKE-ACCESS-VALUE"}'}
    if not os.environ.get("FAKE_RCLONE_NO_CLIENT"):
        section.update(client_id="fake-id.apps.example", client_secret="FAKE-CLIENT-VALUE")
    print(json.dumps({name: section for name in REMOTES}))
    sys.exit(0)
if os.environ.get("FAKE_RCLONE_EXPIRED") and cmd in ("copyto", "lsjson", "lsf", "deletefile"):
    sys.stderr.write('ERROR : couldn\'t list directory: oauth2: "invalid_grant" "Token has been expired or revoked."\n')
    sys.exit(1)
if cmd == "version":
    print("rclone v1.99.0-fake")
    sys.exit(0)
if cmd == "listremotes":
    print("\n".join(name + ":" for name in REMOTES))
    sys.exit(0)
if cmd == "copyto":
    source, target = remote_path(pos[1]), remote_path(pos[2])
    src = source or Path(pos[1])
    dst = target or Path(pos[2])
    if not src.is_file():
        sys.stderr.write("ERROR : object not found\n")
        sys.exit(3)
    data = src.read_bytes()
    corrupt = os.environ.get("FAKE_RCLONE_CORRUPT")
    if (corrupt == "upload" and target) or (corrupt == "download" and source):
        data += b"!"
    dst.parent.mkdir(parents=True, exist_ok=True)
    dst.write_bytes(data)
    if target and os.environ.get("FAKE_RCLONE_LAG"):
        (root / "lag").write_text(dst.name, encoding="utf-8")  # the next listing misses this file
    sys.exit(0)
if cmd in ("lsjson", "lsf"):
    folder = remote_path(pos[1])
    if folder is None or not folder.is_dir():
        sys.stderr.write("ERROR : directory not found\n")
        sys.exit(3)
    items = []
    for entry in sorted(folder.iterdir()):
        if ("--files-only" in flags and entry.is_dir()) or ("--dirs-only" in flags and not entry.is_dir()):
            continue
        lag = root / "lag"
        if lag.exists() and lag.read_text(encoding="utf-8") == entry.name:
            lag.unlink()
            continue
        rel = entry.relative_to(root).as_posix()
        item = {"Path": entry.name, "Name": entry.name, "Size": -1 if entry.is_dir() else entry.stat().st_size,
                "IsDir": entry.is_dir(), "ID": "id-" + hashlib.md5(rel.encode()).hexdigest()[:12]}
        if "--hash" in flags and entry.is_file() and not os.environ.get("FAKE_RCLONE_NO_HASH"):
            item["Hashes"] = {"md5": hashlib.md5(entry.read_bytes()).hexdigest()}
        items.append(item)
    if cmd == "lsf":
        print("\n".join(item["Name"] + ("/" if item["IsDir"] else "") for item in items))
    else:
        print(json.dumps(items))
    sys.exit(0)
if cmd == "deletefile":
    if "--drive-use-trash=false" in flags:
        sys.stderr.write("permanent delete requested\n")
        sys.exit(99)
    target = remote_path(pos[1])
    if target is None or not target.is_file():
        sys.stderr.write("ERROR : object not found\n")
        sys.exit(4)
    trash = root / "trash" / target.relative_to(root / "store")
    trash.parent.mkdir(parents=True, exist_ok=True)
    shutil.move(str(target), str(trash))
    sys.exit(0)
sys.stderr.write("fake rclone: unsupported %r\n" % (args,))
sys.exit(2)
'''

FAKE_BEYIN = r'''
import hashlib, json, sys
from pathlib import Path
vault = Path(__file__).resolve().parent
args = sys.argv[1:]
with open(vault.parent / ("beyin-%s.log" % vault.name), "a", encoding="utf-8") as log:
    log.write(json.dumps(args) + "\n")
if args[:3] != ["note-edit", "--file", "-"]:
    sys.exit(1)
request = json.loads(sys.stdin.buffer.read().decode("utf-8"))
path = vault / request["source"]
import os
mode = os.environ.get("FAKE_BEYIN_MODE", "")
counter = vault.parent / ("beyin-%s.count" % vault.name)
calls = int(counter.read_text()) + 1 if counter.exists() else 1
counter.write_text(str(calls))
def fail(message, code=1):
    print(json.dumps({"error": "Busy", "message": message}))
    sys.exit(code)
if os.environ.get("FAKE_BEYIN_FAIL") and os.environ["FAKE_BEYIN_FAIL"] in request["source"]:
    fail("writer lock busy")
if mode == "never":
    fail("writer lock busy")
if mode == "busy-once" and calls == 1:
    fail("writer lock busy")
if mode == "foreign":
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"---\n{}\n---\nsomeone else\n")
    fail("index readback failed")
raw = path.read_bytes() if path.exists() else None
actual = hashlib.sha256(raw).hexdigest() if raw is not None else None
if actual != request["expected_sha256"]:
    print(json.dumps({"error": "NoteConflict", "message": "source changed"}))
    sys.exit(2)
if raw is None:
    assert "edits" not in request
    text = request["content"]
else:
    assert "content" not in request
    text = raw.decode("utf-8")
    (edit,) = request["edits"]
    if text.count(edit["old"]) != 1:
        print(json.dumps({"error": "NoteConflict", "message": "anchor"}))
        sys.exit(2)
    text = text.replace(edit["old"], edit["new"], 1)
path.parent.mkdir(parents=True, exist_ok=True)
path.write_bytes(text.encode("utf-8"))
if mode == "write-then-fail":
    fail("index readback failed", 2)
print(json.dumps({"status": "written", "source": request["source"]}))
'''


def _rmtree(path):
    def retry(func, target, _):
        os.chmod(target, stat.S_IWRITE)  # git objects are read-only on Windows
        func(target)
    if sys.version_info >= (3, 12):
        shutil.rmtree(path, onexc=retry)
    else:
        shutil.rmtree(path, onerror=retry)


def frontmatter(path):
    lines = path.read_text(encoding="utf-8").splitlines()
    end = lines.index("---", 1)
    return json.loads("\n".join(lines[1:end]))


def md5(data):
    return hashlib.md5(data).hexdigest()


class Base(unittest.TestCase):
    """Two devices, "pc" and "mac", sharing one fake Drive and one bare vault repository."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="aktar-test-")).resolve()
        self.home = self.tmp / "home"
        self.drive = self.tmp / "drive"
        for folder in (self.home, self.drive):
            folder.mkdir()
        (self.tmp / "fake_rclone.py").write_text(FAKE_RCLONE, encoding="utf-8")
        self.rclone_log = self.tmp / "rclone.log"
        gitconfig = self.tmp / "gitconfig"
        gitconfig.write_text("[init]\n\tdefaultBranch = main\n[pull]\n\trebase = true\n", encoding="utf-8")
        env = {k: v for k, v in os.environ.items()
               if not k.startswith(("CLAUDE", "AKTAR", "GIT_", "SECOND_BRAIN", "FAKE_RCLONE", "RCLONE"))}
        env.update(HOME=str(self.home), USERPROFILE=str(self.home),
                   GIT_CONFIG_GLOBAL=str(gitconfig), GIT_CONFIG_NOSYSTEM="1", GIT_CEILING_DIRECTORIES=str(self.tmp),
                   GIT_AUTHOR_NAME="t", GIT_AUTHOR_EMAIL="t@example.com",
                   GIT_COMMITTER_NAME="t", GIT_COMMITTER_EMAIL="t@example.com",
                   AKTAR_RCLONE=json.dumps([sys.executable, str(self.tmp / "fake_rclone.py")]),
                   FAKE_RCLONE_ROOT=str(self.drive), FAKE_RCLONE_LOG=str(self.rclone_log),
                   AKTAR_RETRY_SCALE="0.01")
        self.env = env
        self.bare = self.tmp / "vault.git"
        self.git(self.tmp, "init", "-q", "--bare", str(self.bare))
        seed = self.tmp / "seed"
        self.git(self.tmp, "clone", "-q", str(self.bare), str(seed))
        (seed / "README.md").write_text("vault\n", encoding="utf-8")
        self.git(seed, "add", "-A")
        self.git(seed, "commit", "-q", "-m", "seed")
        self.git(seed, "push", "-q", "-u", "origin", "main")
        _rmtree(seed)
        self.devices = {}
        for name in ("pc", "mac"):
            self.add_device(name)

    def tearDown(self):
        _rmtree(self.tmp)

    # ------------------------------------------------------------ helpers

    def git(self, repo, *args):
        done = subprocess.run(["git", "-C", str(repo)] + list(args), env=self.env, stdout=subprocess.PIPE,
                              stderr=subprocess.PIPE, timeout=60)
        self.assertEqual(done.returncode, 0, done.stderr.decode("utf-8", "replace"))
        return done.stdout.decode("utf-8", "replace")

    def add_device(self, name, **config):
        vault = self.tmp / ("vault-" + name)
        self.git(self.tmp, "clone", "-q", str(self.bare), str(vault))
        aktar_home = self.tmp / ("aktar-" + name)
        aktar_home.mkdir()
        data = {"device": name, "vault": str(vault), "receive_dir": str(self.tmp / ("in-" + name))}
        data.update(config)
        (aktar_home / "config.json").write_text(json.dumps(data), encoding="utf-8")
        self.devices[name] = {"vault": vault, "home": aktar_home, "inbox": self.tmp / ("in-" + name)}
        return vault

    def aktar(self, device, *args, now=None, extra=None, expect=0):
        env = dict(self.env, AKTAR_HOME=str(self.devices[device]["home"]) if device else str(self.tmp / "none"))
        if now is not None:
            env["AKTAR_NOW"] = str(now)
        env.update(extra or {})
        done = subprocess.run([sys.executable, str(SCRIPT)] + list(args), stdout=subprocess.PIPE,
                              stderr=subprocess.PIPE, cwd=str(self.tmp), env=env, timeout=120)
        out, err = done.stdout.decode("utf-8"), done.stderr.decode("utf-8")
        if expect is not None:
            self.assertEqual(done.returncode, expect, "stdout:\n%s\nstderr:\n%s" % (out, err))
        return done.returncode, out, err

    def make_file(self, name, data=b"hello world\n"):
        path = self.tmp / "src" / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
        return path

    def records(self, device):
        root = self.devices[device]["vault"] / "aktarim"
        return sorted(root.glob("*/*.md")) if root.is_dir() else []

    def sent_id(self, out):
        line = next(line for line in out.splitlines() if line.startswith("aktar: sent "))
        return line.split()[2]

    def remote_log(self):
        if not self.rclone_log.exists():
            return []
        return [json.loads(line) for line in self.rclone_log.read_text(encoding="utf-8").splitlines()]

    def bare_log(self):
        return self.git(self.bare, "log", "--format=%s", "main")

    def drive_files(self, area="store"):
        base = self.drive / area
        return sorted(p.relative_to(base).as_posix() for p in base.rglob("*") if p.is_file()) if base.exists() else []



class AktarTest(Base):
    # ------------------------------------------------------------ the round trip

    def test_send_list_receive_cleanup_end_to_end(self):
        image = self.make_file("logo.png", b"\x89PNG fake image" * 100)
        folder = self.tmp / "src" / "site"
        (folder / "css").mkdir(parents=True)
        (folder / "index.html").write_text("<p>hi</p>", encoding="utf-8")
        (folder / "css" / "app.css").write_text("p{}", encoding="utf-8")
        t0 = 1_800_000_000
        _, out, err = self.aktar("mac", "send", str(image), str(folder), "--to", "pc", "--project", "my-app",
                                 "--note", "yeni logo\nve site", "--account", "acct-b", now=t0,
                                 extra={"CLAUDE_CODE_SESSION_ID": "sess-123"})
        self.assertEqual(err, "")
        tid = self.sent_id(out)
        self.assertRegex(tid, r"^\d{8}-\d{6}-[0-9a-f]{4}$")
        self.assertIn("MD5 verified", out)
        self.assertIn("committed and pushed", out)
        # Drive: <root>/<YYYY-MM>/<id>_<name>, folder zipped
        month = tid[:4] + "-" + tid[4:6]
        self.assertEqual(self.drive_files(), ["gdrive/claude-aktar/%s/%s_logo.png" % (month, tid),
                                              "gdrive/claude-aktar/%s/%s_site.zip" % (month, tid)])
        # the vault record: written, committed, pushed
        (record,) = self.records("mac")
        self.assertEqual(record.parent.name, month)
        self.assertTrue(record.name.startswith(tid))
        meta = frontmatter(record)
        self.assertEqual(meta["kind"], "note")
        self.assertEqual(meta["transfer_id"], tid)
        self.assertEqual(meta["status"], "bekliyor")
        self.assertEqual(meta["sender"], {"device": "mac", "account": "acct-b", "session": "sess-123"})
        self.assertEqual(meta["to"], "pc")
        self.assertEqual(meta["project"], "my-app")
        self.assertEqual(meta["note"], "yeni logo ve site")
        self.assertEqual(meta["visibility"], "internal")
        self.assertIn("updated", meta)
        self.assertIn("created", meta)
        logo, site = meta["files"]
        self.assertEqual((logo["name"], logo["size"], logo["md5"]), ("logo.png", image.stat().st_size,
                                                                     md5(image.read_bytes())))
        self.assertTrue(logo["drive_id"].startswith("id-"))
        self.assertEqual(logo["drive_path"], "claude-aktar/%s/%s_logo.png" % (month, tid))
        self.assertEqual((site["name"], site["zipped_from"]), ("site.zip", "site/"))
        body = record.read_text(encoding="utf-8")
        self.assertIn("Gönderen: mac · Hedef: pc", body)
        self.assertIn("aktar receive %s" % tid, body)
        self.assertIn("gönderildi", self.bare_log())
        self.assertEqual(self.git(self.devices["mac"]["vault"], "status", "--porcelain"), "")
        # the record was confirmed only after the upload was verified
        commands = [args[0] for args in self.remote_log()]
        self.assertEqual(commands, ["copyto", "lsjson", "copyto", "lsjson"])

        # list: pending for pc (after its pull), not for the sender
        _, out, _ = self.aktar("pc", "list")
        self.assertIn("1 transfer(s) waiting for pc", out)
        self.assertIn(tid, out)
        self.assertIn("yeni logo ve site", out)
        _, out, _ = self.aktar("mac", "list")
        self.assertIn("nothing is waiting for mac", out)
        _, out, _ = self.aktar("mac", "list", "--all", "--json")
        self.assertEqual([item["id"] for item in json.loads(out)], [tid])
        _, out, _ = self.aktar("pc", "notice")
        self.assertIn(tid, out)
        self.assertIn("`logo.png` (+1) from mac", out)

        # receive on pc: files land verified, the record says so and is pushed
        _, out, err = self.aktar("pc", "receive", tid[:15], now=t0 + 600)
        self.assertEqual(err, "")
        inbox = self.devices["pc"]["inbox"]
        self.assertEqual((inbox / "logo.png").read_bytes(), image.read_bytes())
        with zipfile.ZipFile(str(inbox / "site.zip")) as archive:
            self.assertEqual(sorted(archive.namelist()), ["site/css/app.css", "site/index.html"])
        self.assertEqual(sorted(p.name for p in inbox.iterdir()), ["logo.png", "site.zip"])  # no .part left
        (record,) = self.records("pc")
        meta = frontmatter(record)
        self.assertEqual(meta["status"], "alındı")
        self.assertEqual(meta["received"]["device"], "pc")
        self.assertEqual(meta["received"]["paths"], [str(inbox / "logo.png"), str(inbox / "site.zip")])
        self.assertIn("alındı (pc)", record.read_text(encoding="utf-8"))
        self.assertIn("alındı", self.bare_log())
        _, out, _ = self.aktar("pc", "notice")
        self.assertEqual(out, "")

        # idempotent: a second receive skips
        _, out, _ = self.aktar("pc", "receive", tid)
        self.assertIn("already received", out)
        self.assertEqual(sorted(p.name for p in inbox.iterdir()), ["logo.png", "site.zip"])
        _, out, _ = self.aktar("pc", "receive", "all")
        self.assertIn("nothing is waiting", out)

        # the sender sees the receipt after its pull
        _, out, _ = self.aktar("mac", "list", "--all")
        self.assertIn("[alındı]", out)

        # cleanup: too young, then a dry run, then the real thing (Drive trash, record silindi)
        _, out, _ = self.aktar("mac", "cleanup", now=t0 + 5 * DAY)
        self.assertIn("nothing to clean up", out)
        _, out, _ = self.aktar("mac", "cleanup", "--days", "30", now=t0 + 31 * DAY)
        self.assertIn("Dry run", out)
        self.assertEqual(len(self.drive_files()), 2)
        _, out, err = self.aktar("mac", "cleanup", "--days", "30", "--yes", now=t0 + 31 * DAY)
        self.assertEqual(err, "")
        self.assertEqual(self.drive_files(), [])
        self.assertEqual(len(self.drive_files("trash")), 2)
        meta = frontmatter(self.records("mac")[0])
        self.assertEqual(meta["status"], "silindi")
        self.assertEqual(meta["deleted"]["device"], "mac")
        deletes = [args for args in self.remote_log() if args[0] == "deletefile"]
        self.assertEqual(len(deletes), 2)
        self.assertTrue(all("--drive-use-trash=true" in args for args in deletes))
        self.assertFalse(any("--drive-use-trash=false" in args for args in self.remote_log()))
        self.assertIn("silindi", self.bare_log())
        _, out, _ = self.aktar("mac", "cleanup", "--yes", now=t0 + 60 * DAY)
        self.assertIn("nothing to clean up", out)
        code, out, _ = self.aktar("pc", "receive", tid, expect=1)
        self.assertIn("already removed from Drive", out)

    def test_records_are_written_through_beyin_when_the_vault_has_it(self):
        for name in ("pc", "mac"):
            (self.devices[name]["vault"] / "beyin.py").write_text(FAKE_BEYIN, encoding="utf-8")
        tid = self.sent_id(self.aktar("mac", "send", str(self.make_file("a.bin")))[1])
        _, out, _ = self.aktar("pc", "receive", tid)
        self.assertIn("received", out)
        mac_calls = (self.tmp / "beyin-vault-mac.log").read_text(encoding="utf-8").splitlines()
        pc_calls = (self.tmp / "beyin-vault-pc.log").read_text(encoding="utf-8").splitlines()
        self.assertEqual(len(mac_calls), 1)  # create
        self.assertEqual(len(pc_calls), 1)  # targeted edit with the expected hash
        self.assertEqual(frontmatter(self.records("pc")[0])["status"], "alındı")
        # "direct" ignores beyin.py
        cfg_path = self.devices["mac"]["home"] / "config.json"
        cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
        cfg["vault_writer"] = "direct"
        cfg_path.write_text(json.dumps(cfg), encoding="utf-8")
        self.aktar("mac", "send", str(self.make_file("b.bin")))
        self.assertEqual(len((self.tmp / "beyin-vault-mac.log").read_text(encoding="utf-8").splitlines()), 1)

    # ------------------------------------------------------------ safety

    def test_sensitive_files_are_refused(self):
        secrets = [".env", ".env.local", "prod.env", "id_rsa", "id_ed25519", "server.pem", "cert.p12", "app.key",
                   "credentials.json", "client_secret_123.json", "token.json", "service-account.json", ".npmrc"]
        for name in secrets:
            code, _, err = self.aktar("mac", "send", str(self.make_file(name, b"x")), expect=3)
            self.assertIn("refused", err, name)
        self.aktar("mac", "send", str(self.make_file("notes.txt", FAKE_PEM_OPENSSH)), expect=3)
        folder = self.tmp / "src" / "proj"
        (folder / "sub").mkdir(parents=True)
        (folder / "main.py").write_text("print(1)", encoding="utf-8")
        (folder / "sub" / ".env").write_text("A=1", encoding="utf-8")
        _, _, err = self.aktar("mac", "send", str(folder), expect=3)
        self.assertIn(".env", err)
        self.assertIn("--allow-sensitive", err)
        self.assertEqual(self.remote_log(), [])  # nothing was uploaded
        self.assertEqual(self.records("mac"), [])
        # ordinary names pass; the override works
        for name in ("id_rsa.pub", "logo-token-free.png", "README.md"):
            self.aktar("mac", "send", str(self.make_file(name, b"ok")))
        self.aktar("mac", "send", str(self.make_file(".env", b"x")), "--allow-sensitive")

    def test_upload_md5_mismatch_writes_no_record_and_trashes_the_upload(self):
        code, _, err = self.aktar("mac", "send", str(self.make_file("a.bin")), extra={"FAKE_RCLONE_CORRUPT": "upload"},
                                  expect=1)
        self.assertIn("MD5 mismatch", err)
        self.assertEqual(self.records("mac"), [])
        self.assertEqual(self.drive_files(), [])
        self.assertEqual(len(self.drive_files("trash")), 1)
        code, _, err = self.aktar("mac", "send", str(self.make_file("b.bin")), extra={"FAKE_RCLONE_NO_HASH": "1"},
                                  expect=1)
        self.assertIn("no MD5", err)
        self.assertEqual(self.records("mac"), [])

    def test_download_md5_mismatch_saves_nothing(self):
        tid = self.sent_id(self.aktar("mac", "send", str(self.make_file("a.bin")))[1])
        _, _, err = self.aktar("pc", "receive", tid, extra={"FAKE_RCLONE_CORRUPT": "download"}, expect=1)
        self.assertIn("MD5 mismatch", err)
        inbox = self.devices["pc"]["inbox"]
        self.assertEqual(list(inbox.iterdir()), [])
        self.assertEqual(frontmatter(self.records("pc")[0])["status"], "bekliyor")
        self.aktar("pc", "receive", tid)
        self.assertEqual([p.name for p in inbox.iterdir()], ["a.bin"])

    def test_receive_never_overwrites_without_overwrite(self):
        source = self.make_file("report.pdf", b"new contents")
        tid = self.sent_id(self.aktar("mac", "send", str(source))[1])
        inbox = self.devices["pc"]["inbox"]
        inbox.mkdir()
        (inbox / "report.pdf").write_bytes(b"precious")
        (inbox / "report (2).pdf").write_bytes(b"also precious")
        self.aktar("pc", "receive", tid)
        self.assertEqual((inbox / "report.pdf").read_bytes(), b"precious")
        self.assertEqual((inbox / "report (2).pdf").read_bytes(), b"also precious")
        self.assertEqual((inbox / "report (3).pdf").read_bytes(), b"new contents")
        _, out, _ = self.aktar("pc", "receive", tid, "--overwrite")  # received already: skipped
        self.assertIn("--again", out)
        self.assertEqual((inbox / "report.pdf").read_bytes(), b"precious")
        self.aktar("pc", "receive", tid, "--again")  # again, still never overwriting
        self.assertEqual((inbox / "report.pdf").read_bytes(), b"precious")
        self.assertEqual((inbox / "report (4).pdf").read_bytes(), b"new contents")
        self.aktar("pc", "receive", tid, "--again", "--overwrite")
        self.assertEqual((inbox / "report.pdf").read_bytes(), b"new contents")
        meta = frontmatter(self.records("pc")[0])
        self.assertEqual(meta["received"]["paths"], [str(inbox / "report.pdf")])
        # --dest, relative to the current folder; the record stores the absolute path
        self.aktar("pc", "receive", tid, "--again", "--dest", "rel-inbox")
        self.assertEqual((self.tmp / "rel-inbox" / "report.pdf").read_bytes(), b"new contents")
        self.assertEqual(frontmatter(self.records("pc")[0])["received"]["paths"],
                         [str(self.tmp / "rel-inbox" / "report.pdf")])

    def test_push_failure_keeps_the_record_and_succeeds(self):
        self.bare.rename(self.tmp / "offline.git")
        _, out, err = self.aktar("mac", "send", str(self.make_file("a.bin")))
        self.assertIn("warning", err)
        self.assertIn("background sync", err)
        (record,) = self.records("mac")
        self.assertEqual(self.git(self.devices["mac"]["vault"], "status", "--porcelain", "--", "aktarim"), "")
        self.assertIn("gönderildi", self.git(self.devices["mac"]["vault"], "log", "-1", "--format=%s"))
        (self.tmp / "offline.git").rename(self.bare)

    def test_commit_touches_only_the_record(self):
        vault = self.devices["mac"]["vault"]
        (vault / "draft.md").write_text("unfinished\n", encoding="utf-8")
        (vault / "README.md").write_text("edited\n", encoding="utf-8")
        self.aktar("mac", "send", str(self.make_file("a.bin")))
        changed = self.git(vault, "show", "--name-only", "--format=", "HEAD").split()
        self.assertEqual(len(changed), 1)
        self.assertTrue(changed[0].startswith("aktarim/"))
        status = self.git(vault, "status", "--porcelain")
        self.assertIn("README.md", status)
        self.assertIn("draft.md", status)

    # ------------------------------------------------------------ addressing

    def test_addressing_and_any_target(self):
        self.add_device("tablet")
        any_id = self.sent_id(self.aktar("mac", "send", str(self.make_file("any.bin")))[1])
        pc_id = self.sent_id(self.aktar("mac", "send", str(self.make_file("pc.bin")), "--to", "PC")[1])
        listing = lambda device: json.loads(self.aktar(device, "list", "--json")[1])
        self.assertEqual(sorted(item["id"] for item in listing("pc")), sorted([any_id, pc_id]))
        self.assertEqual([item["id"] for item in listing("tablet")], [any_id])
        self.assertEqual(listing("mac"), [])
        _, _, err = self.aktar("mac", "send", str(self.make_file("x.bin")), "--to", "mac", expect=1)
        self.assertIn("is this device", err)
        # with a device list, typos are caught
        cfg_path = self.devices["mac"]["home"] / "config.json"
        cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
        cfg["devices"] = ["pc", "mac", "tablet"]
        cfg_path.write_text(json.dumps(cfg), encoding="utf-8")
        _, _, err = self.aktar("mac", "send", str(self.make_file("x.bin")), "--to", "pcc", expect=1)
        self.assertIn("unknown device", err)
        # receive all on tablet takes only what is meant for it
        self.aktar("tablet", "receive", "all")
        self.assertEqual([p.name for p in self.devices["tablet"]["inbox"].iterdir()], ["any.bin"])
        self.assertEqual([item["id"] for item in listing("pc")], [pc_id])

    def test_nfd_records_are_normalized(self):
        nfd = lambda text: unicodedata.normalize("NFD", text)
        tid = self.sent_id(self.aktar("mac", "send", str(self.make_file("çizim.png")), "--note", "şema")[1])
        (record,) = self.records("mac")
        text = record.read_text(encoding="utf-8")
        record.write_text(nfd(text), encoding="utf-8")  # as a macOS tool might write it
        _, out, _ = self.aktar("pc", "list", "--no-pull", extra={})
        self.assertIn("nothing", out)  # pc has not pulled; the change is on mac only
        self.git(self.devices["mac"]["vault"], "commit", "-q", "-am", "nfd")
        self.git(self.devices["mac"]["vault"], "push", "-q")
        _, out, _ = self.aktar("pc", "list")
        self.assertIn(tid, out)
        self.assertIn(unicodedata.normalize("NFC", "çizim.png"), out)
        _, out, _ = self.aktar("pc", "notice")
        self.assertIn(unicodedata.normalize("NFC", 'note "şema"'), out)
        self.aktar("pc", "receive", tid)
        self.assertTrue((self.devices["pc"]["inbox"] / unicodedata.normalize("NFC", "çizim.png")).exists())
        meta = frontmatter(self.records("pc")[0])
        self.assertEqual(meta["note"], unicodedata.normalize("NFC", "şema"))
        self.assertEqual(meta["status"], "alındı")


    # ------------------------------------------------------------ vault git safety

    def assert_clean_vault(self, vault):
        git_dir = vault / ".git"
        self.assertFalse((git_dir / "rebase-merge").exists() or (git_dir / "rebase-apply").exists())
        self.assertEqual(self.git(vault, "diff", "--name-only", "--diff-filter=U"), "")
        self.assertEqual(self.git(vault, "stash", "list"), "")
        for path in vault.rglob("*.md"):
            if ".git" not in path.parts:
                self.assertNotIn("<<<<<<<", path.read_text(encoding="utf-8"), path)

    def remote_edit(self, name, text):
        """Another device changes `name` and pushes."""
        pc = self.devices["pc"]["vault"]
        self.git(pc, "pull", "-q")
        (pc / name).parent.mkdir(parents=True, exist_ok=True)
        (pc / name).write_text(text, encoding="utf-8")
        self.git(pc, "add", "-A")
        self.git(pc, "commit", "-q", "-m", "remote edit " + name)
        self.git(pc, "push", "-q")

    def test_fast_forward_keeps_unrelated_local_edits(self):
        mac = self.devices["mac"]["vault"]
        (mac / "README.md").write_text("local unsaved edit\n", encoding="utf-8")
        (mac / "draft.md").write_text("untracked\n", encoding="utf-8")
        self.remote_edit("notes/other.md", "remote\n")
        _, out, err = self.aktar("mac", "send", str(self.make_file("a.bin")))
        self.assertEqual(err, "")
        self.assertIn("committed and pushed", out)
        self.assertIn("gönderildi", self.bare_log())
        self.assert_clean_vault(mac)
        self.assertEqual((mac / "README.md").read_text(encoding="utf-8"), "local unsaved edit\n")
        self.assertEqual((mac / "draft.md").read_text(encoding="utf-8"), "untracked\n")
        self.assertTrue((mac / "notes" / "other.md").exists())  # fast-forwarded
        self.assertNotIn("rebase", " ".join(" ".join(args) for args in self.git_commands(mac)))

    def git_commands(self, vault):
        """The vault's reflog subjects: what moved HEAD (a rebase or reset would show up here)."""
        return [line.split() for line in self.git(vault, "reflog", "--format=%gs").splitlines()]

    def test_fast_forward_refuses_on_overlap_and_touches_nothing(self):
        mac = self.devices["mac"]["vault"]
        (mac / "README.md").write_text("local unsaved edit\n", encoding="utf-8")
        self.remote_edit("README.md", "remote edit\n")
        head = self.git(mac, "rev-parse", "HEAD").strip()
        _, out, err = self.aktar("mac", "list")
        self.assertIn("could not fast-forward", err)
        self.assertIn("newer records may not be visible yet", err)
        self.assertEqual(self.git(mac, "rev-parse", "HEAD").strip(), head)
        self.assertEqual((mac / "README.md").read_text(encoding="utf-8"), "local unsaved edit\n")
        self.assertEqual(self.git(mac, "status", "--porcelain").strip(), "M README.md")
        self.assert_clean_vault(mac)
        # send still works on the local state: record committed locally, push rejected, tree untouched
        _, out, err = self.aktar("mac", "send", str(self.make_file("a.bin")))
        self.assertIn("could not fast-forward", err)
        self.assertIn("background sync (every ~15 min) will push it", err)
        self.assertNotIn("committed and pushed", out)
        self.assertIn("gönderildi", self.git(mac, "log", "-1", "--format=%s"))
        self.assertEqual(self.git(mac, "rev-parse", "HEAD~1").strip(), head)
        self.assertNotIn("gönderildi", self.bare_log())
        self.assertEqual((mac / "README.md").read_text(encoding="utf-8"), "local unsaved edit\n")
        self.assertEqual(self.git(mac, "status", "--porcelain").strip(), "M README.md")
        self.assert_clean_vault(mac)

    def test_diverged_history_is_left_for_the_background_sync(self):
        mac = self.devices["mac"]["vault"]
        (mac / "local.md").write_text("a local commit not pushed yet\n", encoding="utf-8")
        self.git(mac, "add", "local.md")
        self.git(mac, "commit", "-q", "-m", "local work")
        local = self.git(mac, "rev-parse", "HEAD").strip()
        self.remote_edit("remote.md", "remote\n")
        _, out, err = self.aktar("mac", "send", str(self.make_file("a.bin")))
        self.assertIn("could not fast-forward", err)
        self.assertIn("background sync (every ~15 min) will push it", err)
        self.assertEqual(self.git(mac, "rev-parse", "HEAD~1").strip(), local)  # record on top, no rebase
        self.assertIn("gönderildi", self.git(mac, "log", "-1", "--format=%s"))
        self.assertFalse((mac / "remote.md").exists())
        self.assertEqual(self.git(mac, "status", "--porcelain"), "")
        self.assert_clean_vault(mac)
        reflog = " ".join(" ".join(args) for args in self.git_commands(mac))
        self.assertNotIn("rebase", reflog)
        self.assertNotIn("reset", reflog)

    def test_a_busy_vault_is_left_alone(self):
        mac = self.devices["mac"]["vault"]
        lock = mac / ".git" / "index.lock"
        lock.write_text("", encoding="utf-8")
        _, out, err = self.aktar("mac", "send", str(self.make_file("a.bin")))
        self.assertIn("index.lock", err)
        (record,) = self.records("mac")
        lock.unlink()
        self.assertIn("aktarim/", self.git(mac, "status", "--porcelain"))  # written, not committed
        head = self.git(mac, "rev-parse", "HEAD").strip()
        (mac / ".git" / "MERGE_HEAD").write_text(head + "\n", encoding="utf-8")
        _, out, err = self.aktar("mac", "list", "--all")
        self.assertIn("merge is in progress", err)
        self.assertIn("1 transfer(s)", out)
        _, out, err = self.aktar("mac", "send", str(self.make_file("b.bin")))
        self.assertIn("merge is in progress", err)
        self.assertEqual(self.git(mac, "rev-parse", "HEAD").strip(), head)
        (mac / ".git" / "MERGE_HEAD").unlink()
        (mac / ".git" / "rebase-merge").mkdir()
        self.remote_edit("remote.md", "remote\n")
        _, out, err = self.aktar("mac", "list")
        self.assertIn("a rebase is in progress", err)
        self.assertEqual(self.git(mac, "rev-parse", "HEAD").strip(), head)  # not fast-forwarded
        self.assertFalse((mac / "remote.md").exists())
        (mac / ".git" / "rebase-merge").rmdir()

    # ------------------------------------------------------------ record writes that fail

    def beyin_everywhere(self):
        for name in self.devices:
            (self.devices[name]["vault"] / "beyin.py").write_text(FAKE_BEYIN, encoding="utf-8")

    def test_record_create_failure_paths(self):
        self.beyin_everywhere()
        # beyin wrote the record, then failed: success, the upload stays
        _, out, _ = self.aktar("mac", "send", str(self.make_file("a.bin")), extra={"FAKE_BEYIN_MODE": "write-then-fail"})
        self.assertIn("committed and pushed", out)
        self.assertEqual(len(self.records("mac")), 1)
        self.assertEqual(len(self.drive_files()), 1)
        # a busy writer is retried
        (self.tmp / "beyin-vault-mac.count").unlink()
        self.aktar("mac", "send", str(self.make_file("b.bin")), extra={"FAKE_BEYIN_MODE": "busy-once"})
        self.assertEqual(len(self.records("mac")), 2)
        # still absent after the retries: the upload goes to the trash
        _, _, err = self.aktar("mac", "send", str(self.make_file("c.bin")), extra={"FAKE_BEYIN_MODE": "never"},
                               expect=1)
        self.assertIn("moved to the Drive trash", err)
        self.assertEqual(len(self.records("mac")), 2)
        self.assertEqual(len(self.drive_files("trash")), 1)
        # something else is there now: never trash, say so
        _, _, err = self.aktar("mac", "send", str(self.make_file("d.bin")), extra={"FAKE_BEYIN_MODE": "foreign"},
                               expect=1)
        self.assertIn("kept on Drive", err)
        self.assertEqual(len(self.drive_files()), 3)
        self.assertNotIn("Traceback", err)

    def test_one_failing_record_does_not_stop_receive_all_or_cleanup(self):
        first = self.sent_id(self.aktar("mac", "send", str(self.make_file("one.bin")))[1])
        second = self.sent_id(self.aktar("mac", "send", str(self.make_file("two.bin")))[1])
        self.beyin_everywhere()
        _, out, err = self.aktar("pc", "receive", "all", extra={"FAKE_BEYIN_FAIL": first}, expect=1)
        self.assertNotIn("Traceback", err)
        self.assertIn("%s: the files are saved, but the record could not be marked received" % first, err)
        self.assertIn("committed and pushed", out)
        status = {frontmatter(path)["transfer_id"]: frontmatter(path)["status"] for path in self.records("pc")}
        self.assertEqual(status, {first: "bekliyor", second: "alındı"})
        self.aktar("pc", "receive", first, "--overwrite")
        t = 1_800_000_000 + 40 * DAY
        _, out, err = self.aktar("pc", "cleanup", "--days", "0", "--yes", now=t, extra={"FAKE_BEYIN_FAIL": second},
                                 expect=1)
        self.assertNotIn("Traceback", err)
        self.assertIn("could not be marked deleted", err)
        status = {frontmatter(path)["transfer_id"]: frontmatter(path)["status"] for path in self.records("pc")}
        self.assertEqual(status, {first: "silindi", second: "alındı"})
        self.assertIn("silindi", self.bare_log())

    def test_cleanup_deletes_only_files_of_its_own_transfer(self):
        good = self.sent_id(self.aktar("mac", "send", str(self.make_file("good.bin")))[1])
        bad = self.sent_id(self.aktar("mac", "send", str(self.make_file("bad.bin")))[1])
        self.aktar("pc", "receive", "all")
        pc = self.devices["pc"]["vault"]
        for path in self.records("pc"):
            text = path.read_text(encoding="utf-8")
            if bad in text:
                path.write_text(text.replace("claude-aktar/%s/%s_bad.bin" % (bad[:4] + "-" + bad[4:6], bad),
                                             "claude-aktar/%s/%s_good.bin" % (good[:4] + "-" + good[4:6], good)),
                                encoding="utf-8")
        bogus = pc / "aktarim" / (bad[:4] + "-" + bad[4:6]) / "bogus.md"  # the month folder of these records
        bogus.write_text('---\n{"transfer_id": "../../x", "status": "alındı", "files": []}\n---\n', encoding="utf-8")
        self.git(pc, "add", "-A")
        self.git(pc, "commit", "-q", "-m", "tamper")
        _, out, _ = self.aktar("pc", "list", "--all", "--no-pull")
        self.assertNotIn("../../x", out)  # a malformed id is not a record
        _, out, err = self.aktar("pc", "cleanup", "--days", "0", "--yes", now=1_800_000_000 + 40 * DAY, expect=1)
        self.assertIn("refusing to delete", err)
        self.assertEqual([p.split("_", 1)[1] for p in self.drive_files("trash")], ["good.bin"])
        self.assertEqual([p.split("_", 1)[1] for p in self.drive_files()], ["bad.bin"])

    # ------------------------------------------------------------ more safety and reliability

    def test_more_sensitive_files_are_refused(self):
        refused = {
            ".envrc": b"export A=1",
            "home/.kube/config": b"apiVersion: v1",
            "home/.docker/config.json": b"{}",
            "home/.config/gh/hosts.yml": b"github.com:",
            "pgp.txt": FAKE_PGP,
            "gh.txt": b"url = https://" + FAKE_GITHUB + b"@github.com/x",
            "aws.txt": b"key " + FAKE_AWS + b" here",
            "slack.txt": FAKE_SLACK,
            "openai.txt": b"OPENAI=" + FAKE_SK + b"\n",
            "google.txt": b"key=" + FAKE_GOOGLE + b"\n",
        }
        for name, data in refused.items():
            _, _, err = self.aktar("mac", "send", str(self.make_file(name, data)), expect=3)
            self.assertIn("refused", err, name)
        allowed = {"notes.txt": b"the PRIVATE KEY lives in the password manager, sk-learn is a library\n",
                   "taskAKIA.txt": b"AKIA is a prefix", "config.json": b"{}",
                   "sunum.key": b"PK\x03\x04 a Keynote document is a zip",
                   "password-screen.png": b"\x89PNG", "credentials-ui.png": b"\x89PNG",
                   "secretary-notes.pdf": b"%PDF-1.7", "token-flow.svg": b"<svg/>"}
        for name, data in allowed.items():
            self.aktar("mac", "send", str(self.make_file(name, data)))
        # true positives that stay refused next to them
        for name, data in {"server.key": FAKE_PEM_RSA, "bare.key": b"\x00\x01raw",
                           "secrets.yml": b"a: 1", "Leak.swift": b'let t = "' + FAKE_GITHUB + b'"\n',
                           "google.json": b'{"k": "' + FAKE_GOOGLE + b'"}'}.items():
            self.aktar("mac", "send", str(self.make_file(name, data)), expect=3)
        # an ordinary app project
        app = self.tmp / "src" / "MyApp"
        files = {
            "Sources/PasswordResetView.swift": b"struct PasswordResetView {}",
            "Sources/APIKeyProvider.swift": b"enum APIKeyProvider {}",
            "Sources/SecretsManager.swift": b"final class SecretsManager {}",
            "android/app/src/Keystore.kt": b"object Keystore",
            "android/app/google-services.json": b'{"api_key": [{"current_key": "' + FAKE_GOOGLE + b'"}]}',
            "ios/GoogleService-Info.plist": b"<key>API_KEY</key><string>" + FAKE_GOOGLE + b"</string>",
            ".env.example": b"API_URL=https://example.com\n",
            ".env.sample": b"A=\n", ".env.template": b"A=\n",
            "Assets/presentation.key": b"PK\x03\x04",
        }
        for rel, data in files.items():
            target = app / rel
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(data)
        tid = self.sent_id(self.aktar("mac", "send", str(app))[1])
        self.assertRegex(tid, r"^\d{8}-")
        (app / ".env.local").write_bytes(b"A=1")
        _, _, err = self.aktar("mac", "send", str(app), expect=3)
        self.assertIn(".env.local", err)
        # a repository folder: .git is neither scanned nor zipped
        repo = self.tmp / "src" / "repo"
        (repo / ".git").mkdir(parents=True)
        (repo / ".git" / "config").write_bytes(b"url = https://" + FAKE_GITHUB + b"@github.com/x")
        (repo / "main.py").write_text("print(1)", encoding="utf-8")
        tid = self.sent_id(self.aktar("mac", "send", str(repo))[1])
        self.aktar("pc", "receive", tid)
        with zipfile.ZipFile(str(self.devices["pc"]["inbox"] / "repo.zip")) as archive:
            self.assertEqual(archive.namelist(), ["repo/main.py"])

    def test_os_errors_are_one_clean_line(self):
        tid = self.sent_id(self.aktar("mac", "send", str(self.make_file("a.bin")))[1])
        blocker = self.tmp / "a-file"
        blocker.write_text("x", encoding="utf-8")
        _, out, err = self.aktar("pc", "receive", tid, "--dest", str(blocker / "sub"), expect=1)
        self.assertNotIn("Traceback", err)
        self.assertTrue(err.startswith("aktar: error: "), err)

    def test_upload_listing_lag_is_retried(self):
        _, out, err = self.aktar("mac", "send", str(self.make_file("a.bin")), extra={"FAKE_RCLONE_LAG": "1"})
        self.assertIn("MD5 verified", out)
        self.assertEqual(len(self.drive_files()), 1)
        self.assertEqual(self.drive_files("trash"), [])
        self.assertEqual([args[0] for args in self.remote_log()], ["copyto", "lsjson", "lsjson"])

    def test_notice_reads_only_the_newest_months(self):
        root = self.devices["pc"]["vault"] / "aktarim"
        months = ["2025-%02d" % month for month in range(1, 13)]
        for index, month in enumerate(months):
            for number in range(20):
                tid = "2025%s01-1000%02d-%04x" % (month[-2:], number, index)
                path = root / month / ("%s_x.md" % tid)
                path.parent.mkdir(parents=True, exist_ok=True)
                status = "bekliyor" if (month in ("2025-01", "2025-12") and number == 0) else "alındı"
                meta = {"kind": "note", "transfer_id": tid, "status": status, "sender": {"device": "mac"},
                        "to": "any", "files": [{"name": "f%s.bin" % month, "size": 1}]}
                path.write_text("---\n%s\n---\n" % json.dumps(meta), encoding="utf-8")
        _, out, _ = self.aktar("pc", "notice")
        self.assertIn("aktar: 1 file transfer(s)", out)
        self.assertIn("f2025-12.bin", out)
        self.assertNotIn("f2025-01.bin", out)
        _, out, _ = self.aktar("pc", "list", "--no-pull")
        self.assertIn("2 transfer(s) waiting", out)

    # ------------------------------------------------------------ setup and doctor

    def test_unconfigured_device(self):
        code, _, err = self.aktar(None, "send", str(self.make_file("a.bin")), expect=1)
        self.assertIn("init --device", err)
        _, out, err = self.aktar(None, "notice")
        self.assertEqual((out, err), ("", ""))
        code, out, _ = self.aktar(None, "doctor", expect=1)
        self.assertIn("init --device", out)

    def test_init_writes_the_local_config(self):
        home = self.tmp / "aktar-new"
        self.devices["new"] = {"home": home, "vault": self.devices["pc"]["vault"], "inbox": self.tmp / "in-new"}
        self.aktar("new", "init", expect=1)  # --device is required the first time
        _, out, _ = self.aktar("new", "init", "--device", "laptop", "--devices", "pc,laptop",
                               "--vault", str(self.devices["pc"]["vault"]))
        cfg = json.loads((home / "config.json").read_text(encoding="utf-8"))
        self.assertEqual(cfg, {"device": "laptop", "vault": str(self.devices["pc"]["vault"]),
                               "devices": ["pc", "laptop"]})
        self.aktar("new", "init", "--receive-dir", "rel-in", "--drive-root", "transfers")
        self.assertEqual(json.loads((home / "config.json").read_text(encoding="utf-8"))["receive_dir"],
                         str(self.tmp / "rel-in"))
        cfg = json.loads((home / "config.json").read_text(encoding="utf-8"))
        self.assertEqual((cfg["device"], cfg["drive_root"]), ("laptop", "transfers"))
        self.aktar("new", "init", "--device", "any", expect=1)

    def test_doctor_warns_about_the_shared_client_and_expired_tokens(self):
        _, out, _ = self.aktar("pc", "doctor")
        self.assertNotIn("WARN", out)
        self.assertNotIn("FAKE-ACCESS-VALUE", out)
        self.assertNotIn("FAKE-CLIENT-VALUE", out)
        _, out, err = self.aktar("pc", "doctor", extra={"FAKE_RCLONE_NO_CLIENT": "1"})  # a warning, not a failure
        self.assertIn('WARN remote "gdrive:" has no client_id', out)
        self.assertIn("being retired", out)
        self.assertIn("rclone config update gdrive client_id=", out)
        self.assertNotIn("FAKE-ACCESS-VALUE", out + err)
        _, out, _ = self.aktar("pc", "doctor", extra={"FAKE_RCLONE_EXPIRED": "1"}, expect=1)
        self.assertIn("rclone config reconnect gdrive:", out)
        self.assertIn("expired or was revoked", out)
        _, _, err = self.aktar("mac", "send", str(self.make_file("a.bin")), extra={"FAKE_RCLONE_EXPIRED": "1"}, expect=1)
        self.assertIn("rclone config reconnect gdrive:", err)
        _, out, _ = self.aktar("pc", "doctor", extra={"FAKE_RCLONE_REMOTES": "other"}, expect=1)
        self.assertIn("rclone config create gdrive drive client_id=<id> client_secret=<secret> scope=drive.file", out)

    def test_rclone_config_hint_for_the_store_python(self):
        store = r"C:\Users\someone\AppData\Local\Microsoft\WindowsApps\python.exe"
        plain = r"C:\Python313\python.exe"
        appdata = self.tmp / "appdata"
        (appdata / "rclone").mkdir(parents=True)
        missing = {"FAKE_RCLONE_REMOTES": "other"}
        # a normal Python and no %APPDATA% config: only the plain missing-remote hint
        _, out, _ = self.aktar("pc", "doctor", extra=dict(missing, AKTAR_PYTHON_EXE=plain, APPDATA=str(appdata)),
                               expect=1)
        self.assertNotIn(".config", out)
        _, _, err = self.aktar("mac", "send", str(self.make_file("a.bin")),
                               extra=dict(missing, AKTAR_PYTHON_EXE=plain, APPDATA=str(appdata)), expect=1)
        self.assertIn("didn't find section", err)
        self.assertIn("rclone config file", err)
        if os.name != "nt":
            return  # the Windows-specific advice below never appears elsewhere
        (appdata / "rclone" / "rclone.conf").write_text("[gdrive]\ntype = drive\n", encoding="utf-8")
        for exe in (store, plain):
            _, out, _ = self.aktar("pc", "doctor", extra=dict(missing, AKTAR_PYTHON_EXE=exe, APPDATA=str(appdata)),
                                   expect=1)
            self.assertIn(r"%USERPROFILE%\.config\rclone\rclone.conf", out)
            self.assertIn("exists as seen from this Python", out)
        (appdata / "rclone" / "rclone.conf").unlink()
        _, out, _ = self.aktar("pc", "doctor", extra=dict(missing, AKTAR_PYTHON_EXE=store, APPDATA=str(appdata)),
                               expect=1)
        self.assertIn("this is the Microsoft Store Python", out)
        self.assertIn("may still exist", out)
        broken = dict(missing, AKTAR_PYTHON_EXE=store, APPDATA=str(appdata))
        hint = r"%USERPROFILE%\.config\rclone\rclone.conf"
        _, _, err = self.aktar("mac", "send", str(self.make_file("b.bin")), extra=broken, expect=1)
        self.assertIn(hint, err)
        # one transfer already received (for cleanup), one waiting (for receive), sent while rclone worked
        done = self.sent_id(self.aktar("mac", "send", str(self.make_file("c.bin")))[1])
        self.aktar("pc", "receive", done)
        self.aktar("mac", "send", str(self.make_file("d.bin")))
        _, _, err = self.aktar("pc", "receive", "all", extra=broken, expect=1)
        self.assertIn(hint, err)
        _, _, err = self.aktar("pc", "cleanup", "--days", "0", "--yes", extra=broken, expect=1, now=1_900_000_000)
        self.assertIn(hint, err)

    def test_doctor(self):
        _, out, _ = self.aktar("pc", "doctor")
        self.assertIn("rclone v1.99.0-fake", out)
        self.assertIn('remote "gdrive:" configured', out)
        self.assertIn("does not exist yet", out)
        self.assertIn("ready", out)
        self.aktar("mac", "send", str(self.make_file("a.bin")))
        _, out, _ = self.aktar("pc", "doctor")
        self.assertIn("listable", out)
        _, out, _ = self.aktar("pc", "doctor", extra={"AKTAR_RCLONE": str(self.tmp / "missing-rclone")}, expect=1)
        self.assertIn("!!", out)
        _, out, _ = self.aktar("pc", "doctor", extra={"FAKE_RCLONE_REMOTES": "other"}, expect=1)
        self.assertIn('remote "gdrive:" is not configured', out)
        _, out, _ = self.aktar("pc", "doctor", extra={"AKTAR_RCLONE": json.dumps(["no-such-rclone-binary"])}, expect=1)
        self.assertIn("!!", out)


def _aktar_module():
    """aktar.py imported in this process (for the in-process notice tests)."""
    sys.path.insert(0, str(HERE))
    try:
        import aktar
        return aktar
    finally:
        sys.path.pop(0)


FAKE_SSH = r'''
import json, os, shlex, subprocess, sys, time
log = os.environ.get("FAKE_SSH_LOG")
if log:
    info = {name: os.environ.get(name) for name in ("GIT_TERMINAL_PROMPT", "GIT_ASKPASS", "SSH_ASKPASS",
            "SSH_ASKPASS_REQUIRE", "GCM_INTERACTIVE", "DISPLAY", "GIT_CONFIG_PARAMETERS")}
    info["new_session"] = hasattr(os, "getsid") and os.getsid(0) != int(os.environ.get("FAKE_SSH_PARENT_SID", "-1"))
    with open(log, "a", encoding="utf-8") as out:
        out.write(json.dumps(info) + "\n")
time.sleep(float(os.environ.get("FAKE_SSH_SLEEP", "0")))
words = shlex.split(sys.argv[-1])  # "git-upload-pack '<path>'"
sys.exit(subprocess.call(["git", words[0][len("git-"):]] + words[1:]))
'''

FAKE_HELPER = r'''
import json, os, sys
with open(os.environ["FAKE_HELPER_LOG"], "a", encoding="utf-8") as out:
    out.write(json.dumps({"args": sys.argv[1:], "GCM_INTERACTIVE": os.environ.get("GCM_INTERACTIVE"),
                          "GIT_TERMINAL_PROMPT": os.environ.get("GIT_TERMINAL_PROMPT"),
                          "GIT_CONFIG_PARAMETERS": os.environ.get("GIT_CONFIG_PARAMETERS")}) + "\n")
sys.stdin.read()
'''

FAKE_ASKPASS = r'''
import os, sys
with open(os.environ["FAKE_ASKPASS_LOG"], "a", encoding="utf-8") as out:
    out.write("asked %r\n" % sys.argv[1:])
print("secret-from-askpass")
'''


def _shell_word(path):
    return '"%s"' % str(path).replace("\\", "/")


class NoticeFetchTest(Base):
    """The session-start notice: a read-only fetch, then the working tree and the upstream branch together."""

    def setUp(self):
        super().setUp()
        self.mod = _aktar_module()

    def tearDown(self):
        # a fetch left running detached may still hold the vault as its working folder (Windows)
        for _ in range(120):
            try:
                _rmtree(self.tmp)
                return
            except OSError:
                time.sleep(0.5)
        _rmtree(self.tmp)

    # ------------------------------------------------------------ helpers

    def set_config(self, device, **values):
        path = self.devices[device]["home"] / "config.json"
        data = json.loads(path.read_text(encoding="utf-8"))
        data.update(values)
        path.write_text(json.dumps(data), encoding="utf-8")

    def put_record(self, device, tid, status="bekliyor", sender="mac", to="any", name="x.bin", push=True):
        """A record note in `device`'s vault, committed and pushed unless push=False."""
        vault = self.devices[device]["vault"]
        if push:
            self.git(vault, "pull", "-q")
        path = vault / "aktarim" / ("%s-%s" % (tid[:4], tid[4:6])) / ("%s_%s" % (tid, name + ".md"))
        path.parent.mkdir(parents=True, exist_ok=True)
        meta = {"kind": "note", "type": "aktarım", "title": "Aktarım: " + name, "transfer_id": tid, "status": status,
                "sender": {"device": sender}, "to": to,
                "files": [{"name": name, "size": 3, "md5": "0" * 32, "drive_path": "claude-aktar/x/%s_%s" % (tid, name)}]}
        path.write_text("---\n%s\n---\n\n# x\n" % json.dumps(meta, ensure_ascii=False, indent=2), encoding="utf-8")
        if push:
            self.git(vault, "add", "-A")
            self.git(vault, "commit", "-q", "-m", "record " + tid)
            self.git(vault, "push", "-q")
        return path

    def env_for(self, device, extra=None):
        env = dict(self.env, AKTAR_HOME=str(self.devices[device]["home"]))
        env.update(extra or {})
        return env

    def settle(self, device, limit=60):
        """Wait until the fetch the notice left running (its pid is in the stamp) has ended; True when there
        was one to wait for. A fetch that is still running after `limit` seconds fails the test."""
        try:
            pid = json.loads((self.devices[device]["home"] / "notice-fetch.stamp").read_text(encoding="utf-8"))["pid"]
        except (OSError, ValueError, KeyError):
            return False
        waited, deadline = False, time.monotonic() + limit
        while pid and self.mod.pid_alive(pid):
            waited = True
            self.assertLess(time.monotonic(), deadline, "the notice's fetch did not end within %d s" % limit)
            time.sleep(0.1)
        return waited

    def waiting(self, device, extra=None, settle=True):
        """(ids waiting for `device`, seconds) from the notice's own code, in this process: errors surface.
        With settle, a fetch that outlived the notice's budget (a slow, loaded machine) is waited for and the
        notice read again (without fetching: the stamp is fresh), so the result does not depend on timing."""
        with mock.patch.dict(os.environ, self.env_for(device, extra), clear=True):
            cfg, problems = self.mod.load_config()
            self.assertEqual(problems, [])
            start = time.monotonic()
            found = self.mod.notice_records(cfg, self.mod.NOTICE_MAX_FILES)
            elapsed = time.monotonic() - start
            if settle and self.settle(device):
                found = self.mod.notice_records(cfg, self.mod.NOTICE_MAX_FILES)
            return [record.id for record in self.mod.pending_versions(found, cfg["device"])], elapsed

    def notice_cli(self, device):
        """`aktar notice` as a process; settled like waiting()."""
        _, out, err = self.aktar(device, "notice")
        if self.settle(device):
            _, out, err = self.aktar(device, "notice")
        return out, err

    def fetch_outcome(self, device, extra=None):
        """What notice_fetch did for `device` (off, fresh, running-before, done, running, ...)."""
        vault = self.devices[device]["vault"]
        with mock.patch.dict(os.environ, self.env_for(device, extra), clear=True):
            cfg, _ = self.mod.load_config()
            return self.mod.notice_fetch(vault, vault / ".git", cfg["notice_fetch_s"],
                                         time.monotonic() + self.mod.NOTICE_TOTAL_S)[0]

    def age_fetch(self, device, seconds=600):
        """FETCH_HEAD and the notice's own fetch stamp `seconds` old: past 60 s the next notice fetches again
        (unless the fetch it left running is still alive and younger than NOTICE_FETCH_PID_S)."""
        old = time.time() - seconds
        for path in (self.devices[device]["vault"] / ".git" / "FETCH_HEAD",
                     self.devices[device]["home"] / "notice-fetch.stamp"):
            if path.exists():
                os.utime(str(path), (old, old))

    def upstream(self, device):
        return self.git(self.devices[device]["vault"], "rev-parse", "origin/main").strip()

    def wait_for_upstream(self, device, target, limit=60):
        deadline = time.monotonic() + limit
        while self.upstream(device) != target and time.monotonic() < deadline:
            time.sleep(0.1)
        self.assertEqual(self.upstream(device), target)

    def snapshot(self, vault):
        """Working tree files, index, HEAD and `git status`: what the notice must never change."""
        files = {}
        for path in sorted(vault.rglob("*")):
            rel = path.relative_to(vault)
            if rel.parts[0] != ".git":
                files[rel.as_posix()] = hashlib.sha256(path.read_bytes()).hexdigest() if path.is_file() else "dir"
        index = hashlib.sha256((vault / ".git" / "index").read_bytes()).hexdigest()
        head = (vault / ".git" / "HEAD").read_text(encoding="utf-8")
        done = subprocess.run(["git", "-C", str(vault), "status", "--porcelain=v2", "--untracked-files=all"],
                              env=dict(self.env, GIT_OPTIONAL_LOCKS="0"), stdout=subprocess.PIPE, timeout=60)
        return {"files": files, "index": index, "head": head, "status": done.stdout,
                "rev": self.git(vault, "rev-parse", "HEAD"), "refs": self.git(vault, "for-each-ref", "refs/heads")}

    def fake_ssh_remote(self, device, sleep=0.0):
        """`device` fetches over a fake ssh that waits `sleep` seconds, then serves the bare repository."""
        script = self.tmp / "fake_ssh.py"
        script.write_text(FAKE_SSH, encoding="utf-8")
        self.git(self.devices[device]["vault"], "remote", "set-url", "origin",
                 "fakehost:" + str(self.bare).replace("\\", "/"))
        return {"GIT_SSH_COMMAND": "%s %s" % (_shell_word(sys.executable), _shell_word(script)),
                "GIT_SSH_VARIANT": "simple", "FAKE_SSH_SLEEP": str(sleep), "FAKE_SSH_LOG": str(self.tmp / "ssh.log"),
                "FAKE_SSH_PARENT_SID": str(os.getsid(0)) if hasattr(os, "getsid") else "-1"}

    # ------------------------------------------------------------ tests

    def test_notice_sees_a_pushed_record_without_merging(self):
        pc = self.devices["pc"]["vault"]
        (pc / "README.md").write_text("local unsaved edit\n", encoding="utf-8")
        (pc / "draft.md").write_text("untracked\n", encoding="utf-8")
        local = self.put_record("pc", "20261120-100000-aaaa", push=False)  # a local, uncommitted record
        before = self.snapshot(pc)
        old_upstream = self.upstream("pc")
        tid = "20261128-164000-bbbb"
        self.put_record("mac", tid, to="pc", name="logo.png")
        out, err = self.notice_cli("pc")
        self.assertEqual(err, "")
        self.assertIn("aktar: 2 file transfer(s)", out)
        self.assertIn("`logo.png` from mac", out)
        self.assertIn("id " + tid, out)
        self.assertIn("id 20261120-100000-aaaa", out)
        self.assertLess(out.index(tid), out.index("20261120-100000-aaaa"))  # newest first
        self.assertEqual(self.snapshot(pc), before)  # HEAD, index, working tree and status byte for byte
        self.assertNotEqual(self.upstream("pc"), old_upstream)  # only the remote-tracking ref moved
        self.assertEqual(self.upstream("pc"), self.git(self.devices["mac"]["vault"], "rev-parse", "HEAD").strip())
        self.assertFalse((pc / ".git" / "FETCH_HEAD").exists())  # --no-write-fetch-head: a running pull reads it
        self.assertFalse(list((pc / "aktarim").glob("2026-11/*bbbb*")))
        self.assertTrue(local.exists())
        # the next session within a minute does not fetch again, and still sees it
        self.assertEqual(self.fetch_outcome("pc"), "fresh")
        ids, _ = self.waiting("pc")
        self.assertEqual(ids, [tid, "20261120-100000-aaaa"])
        self.assertEqual(self.snapshot(pc), before)

    def test_the_notice_process_returns_while_a_slow_fetch_runs(self):
        """The hook-safety claim at process level: `aktar notice` with stdout and stderr piped (as a hook
        runs it) returns within its budget while the fetch is still running, and the fetch ends later."""
        pc = self.devices["pc"]["vault"]
        self.put_record("pc", "20261120-100000-aaaa", push=False)
        tid = "20261128-100000-bbbb"
        self.put_record("mac", tid)
        target = self.git(self.devices["mac"]["vault"], "rev-parse", "HEAD").strip()
        extra = self.fake_ssh_remote("pc", sleep=8)
        old = self.upstream("pc")
        start = time.monotonic()
        _, out, err = self.aktar("pc", "notice", extra=extra)  # subprocess.run with pipes: waits for EOF too
        elapsed = time.monotonic() - start
        self.assertEqual(err, "")
        self.assertIn("aktar: 1 file transfer(s)", out)  # the local record now; the fetch is not done
        self.assertNotIn(tid, out)
        self.assertLess(elapsed, self.mod.NOTICE_TOTAL_S + 2.5)  # + interpreter start-up on a loaded machine
        self.assertEqual(self.upstream("pc"), old)  # returned while the fetch was still running
        self.assertTrue(self.settle("pc"), "the fetch should have outlived the notice")
        self.wait_for_upstream("pc", target)  # the detached fetch finished on its own
        _, out, _ = self.aktar("pc", "notice", extra=extra)
        self.assertIn("id " + tid, out)
        self.assertEqual(len((self.tmp / "ssh.log").read_text(encoding="utf-8").splitlines()), 1)

    def test_status_only_moves_forward(self):
        pc = self.devices["pc"]["vault"]
        first, second, third = "20261120-100000-aaaa", "20261121-100000-bbbb", "20261122-100000-cccc"
        self.put_record("mac", first, to="pc")
        self.put_record("mac", second)
        self.git(pc, "pull", "-q")
        self.age_fetch("pc")
        self.assertEqual(self.waiting("pc")[0], [second, first])
        # received here, the push failed: local alındı, upstream still bekliyor
        self.put_record("pc", first, status="alındı", to="pc", push=False)
        self.age_fetch("pc")
        self.assertEqual(self.waiting("pc")[0], [second])
        # received on another device and pushed, not merged here: local bekliyor, upstream alındı
        self.put_record("mac", second, status="alındı")
        self.put_record("mac", third)
        self.age_fetch("pc")
        self.assertEqual(self.waiting("pc")[0], [third])
        self.assertIn("bekliyor", (pc / "aktarim" / "2026-11" / ("%s_x.bin.md" % second)).read_text(encoding="utf-8"))
        # deleted counts the same
        self.put_record("mac", third, status="silindi")
        self.age_fetch("pc")
        self.assertEqual(self.waiting("pc")[0], [])
        out, err = self.notice_cli("pc")
        self.assertEqual((out, err), ("", ""))

    def test_a_recent_fetch_skips_the_fetch(self):
        pc = self.devices["pc"]["vault"]
        self.git(pc, "fetch", "-q")  # FETCH_HEAD written now, as the vault's own sync does
        upstream = self.upstream("pc")
        tid = "20261128-100000-aaaa"
        self.put_record("mac", tid)
        self.assertEqual(self.waiting("pc")[0], [])
        self.assertEqual(self.upstream("pc"), upstream)
        self.assertFalse((self.devices["pc"]["home"] / "notice-fetch.stamp").exists())
        self.age_fetch("pc")
        self.assertEqual(self.waiting("pc")[0], [tid])
        self.assertTrue((self.devices["pc"]["home"] / "notice-fetch.stamp").exists())
        # the notice's own stamp counts too (its fetch does not write FETCH_HEAD)
        later = "20261128-110000-bbbb"
        self.put_record("mac", later)
        self.assertEqual(self.fetch_outcome("pc"), "fresh")
        self.assertEqual(self.waiting("pc")[0], [tid])
        self.age_fetch("pc")
        self.assertEqual(self.waiting("pc")[0], [later, tid])

    def test_a_busy_vault_skips_the_fetch(self):
        pc = self.devices["pc"]["vault"]
        self.put_record("pc", "20261120-100000-aaaa", push=False)
        tid = "20261128-100000-bbbb"
        self.put_record("mac", tid)
        upstream = self.upstream("pc")
        git_dir = pc / ".git"
        stamp_file = self.devices["pc"]["home"] / "notice-fetch.stamp"
        for name in ("index.lock", "MERGE_HEAD", "CHERRY_PICK_HEAD", "REVERT_HEAD", "rebase-merge", "rebase-apply"):
            marker = git_dir / name
            if name.startswith("rebase"):
                marker.mkdir()
            else:
                marker.write_text("", encoding="utf-8")
            try:
                self.assertEqual(self.fetch_outcome("pc"), "busy", name)
                self.assertEqual(self.waiting("pc")[0], ["20261120-100000-aaaa"], name)
                self.assertEqual(self.upstream("pc"), upstream, name)
                self.assertFalse(stamp_file.exists(), name)
            finally:
                marker.rmdir() if marker.is_dir() else marker.unlink()
        self.assertEqual(self.waiting("pc")[0], [tid, "20261120-100000-aaaa"])

    def test_an_unreachable_remote_falls_back_fast(self):
        pc = self.devices["pc"]["vault"]
        self.put_record("pc", "20261120-100000-aaaa", push=False)
        for url in (str(self.tmp / "no-such-remote.git"), "https://127.0.0.1:9/vault.git"):
            self.git(pc, "remote", "set-url", "origin", url)
            self.age_fetch("pc")
            ids, elapsed = self.waiting("pc")
            self.assertEqual(ids, ["20261120-100000-aaaa"], url)
            self.assertLess(elapsed, self.mod.NOTICE_TOTAL_S + 1.0, url)
            out, err = self.notice_cli("pc")
            self.assertEqual(err, "")
            self.assertIn("aktar: 1 file transfer(s)", out)

    def test_a_slow_fetch_is_left_running_and_the_next_session_benefits(self):
        pc = self.devices["pc"]["vault"]
        self.set_config("pc", notice_fetch_s=0.5)
        self.put_record("pc", "20261120-100000-aaaa", push=False)
        tid = "20261128-100000-bbbb"
        self.put_record("mac", tid)
        target = self.git(self.devices["mac"]["vault"], "rev-parse", "HEAD").strip()
        extra = self.fake_ssh_remote("pc", sleep=4)
        before = self.snapshot(pc)
        ids, elapsed = self.waiting("pc", extra, settle=False)
        self.assertEqual(ids, ["20261120-100000-aaaa"])  # the fetch is not done yet: local data now
        self.assertLess(elapsed, 0.5 + 1.5)
        # the fetch was not killed: it finishes on its own, detached
        self.wait_for_upstream("pc", target)
        # the next session (the stamp is fresh, no new fetch) sees the record
        ids, elapsed = self.waiting("pc", extra)
        self.assertEqual(ids, [tid, "20261120-100000-aaaa"])
        self.assertEqual(self.snapshot(pc), before)
        self.assertEqual(len((self.tmp / "ssh.log").read_text(encoding="utf-8").splitlines()), 1)
        # what the fetch's ssh saw: nothing that could prompt
        (info,) = [json.loads(line) for line in (self.tmp / "ssh.log").read_text(encoding="utf-8").splitlines()]
        self.assertEqual(info["GIT_TERMINAL_PROMPT"], "0")
        self.assertEqual((info["GIT_ASKPASS"], info["SSH_ASKPASS"], info["SSH_ASKPASS_REQUIRE"]), ("", "", "never"))
        self.assertEqual(info["GCM_INTERACTIVE"], "never")
        self.assertIsNone(info["DISPLAY"])
        if hasattr(os, "getsid"):
            self.assertTrue(info["new_session"])  # no controlling terminal
        # while the fetch it left running is alive, no second one, also after the 60 s window ...
        self.settle("pc")
        self.age_fetch("pc")
        self.assertEqual(self.fetch_outcome("pc", extra), "running")
        self.age_fetch("pc", 90)
        self.assertEqual(self.fetch_outcome("pc", extra), "running-before")
        # ... but a pid older than NOTICE_FETCH_PID_S is not trusted, and a fetch that ended is no reason
        self.age_fetch("pc", self.mod.NOTICE_FETCH_PID_S + 60)
        self.assertEqual(self.fetch_outcome("pc", extra), "running")
        self.settle("pc")
        self.age_fetch("pc", 90)
        self.assertIn(self.fetch_outcome("pc", dict(extra, FAKE_SSH_SLEEP="0")), ("done", "running"))
        self.settle("pc")

    def test_budget_zero_means_no_fetch(self):
        pc = self.devices["pc"]["vault"]
        self.set_config("pc", notice_fetch_s=0)
        tid = "20261128-100000-aaaa"
        self.put_record("mac", tid)
        self.assertEqual(self.waiting("pc")[0], [])
        self.assertFalse((self.devices["pc"]["home"] / "notice-fetch.stamp").exists())
        self.assertEqual(self.fetch_outcome("pc"), "off")
        # what another fetch already brought in is still read, without merging
        self.git(pc, "fetch", "-q")
        self.assertEqual(self.waiting("pc")[0], [tid])
        self.assertFalse((pc / "aktarim").exists())
        # invalid values are a config problem (the notice stays silent); large ones are capped
        for bad in ("soon", -1, True):
            self.set_config("pc", notice_fetch_s=bad)
            _, out, _ = self.aktar("pc", "notice")
            self.assertEqual(out, "", bad)
        huge = '{"device": "pc", "vault": %s, "notice_fetch_s": 1%s}' % (json.dumps(str(pc)), "0" * 400)
        for raw in (json.dumps({"device": "pc", "vault": str(pc), "notice_fetch_s": 60}), huge):
            (self.devices["pc"]["home"] / "config.json").write_text(raw, encoding="utf-8")
            with mock.patch.dict(os.environ, self.env_for("pc"), clear=True):
                cfg, problems = self.mod.load_config()  # an integer far beyond any float: capped, no crash
            self.assertEqual((problems, cfg["notice_fetch_s"]), ([], self.mod.NOTICE_FETCH_MAX_S))
            _, out, err = self.aktar("pc", "list", "--no-pull")  # exit 0
            self.assertEqual(err, "")
            self.assertIn("nothing is waiting for pc", out)

    def test_no_upstream(self):
        pc = self.devices["pc"]["vault"]
        self.put_record("pc", "20261120-100000-aaaa", push=False)
        self.put_record("mac", "20261128-100000-bbbb")
        self.git(pc, "branch", "--unset-upstream")
        self.assertEqual(self.waiting("pc")[0], ["20261120-100000-aaaa"])
        self.assertFalse((self.devices["pc"]["home"] / "notice-fetch.stamp").exists())
        _, out, err = self.aktar("pc", "notice")
        self.assertEqual(err, "")
        self.assertIn("aktar: 1 file transfer(s)", out)
        # not a git repository at all: the working tree only
        _rmtree(pc / ".git")
        self.assertEqual(self.waiting("pc")[0], ["20261120-100000-aaaa"])

    def test_the_total_time_and_the_callers_deadline_are_kept(self):
        pc = self.devices["pc"]["vault"]
        self.put_record("pc", "20261120-100000-aaaa", push=False)
        extra = self.fake_ssh_remote("pc", sleep=6)
        with mock.patch.dict(os.environ, self.env_for("pc", extra), clear=True):
            start = time.monotonic()
            text = self.mod.pending_notice(deadline=start + 1.0)  # a hook with little time left
            elapsed = time.monotonic() - start
        self.assertIn("aktar: 1 file transfer(s)", text)
        self.assertLess(elapsed, 1.0 + 1.0)
        self.settle("pc")
        log = self.tmp / "ssh.log"
        fetches = len(log.read_text(encoding="utf-8").splitlines()) if log.exists() else 0
        # a deadline already gone: nothing is read or started, silent
        self.age_fetch("pc")
        with mock.patch.dict(os.environ, self.env_for("pc", extra), clear=True):
            self.assertIsNone(self.mod.pending_notice(deadline=time.monotonic() - 1))
        self.assertEqual(len(log.read_text(encoding="utf-8").splitlines()) if log.exists() else 0, fetches)

    def test_credentials_are_never_asked_for(self):
        pc = self.devices["pc"]["vault"]
        self.put_record("pc", "20261120-100000-aaaa", push=False)

        class Deny(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                self.send_response(401)
                self.send_header("WWW-Authenticate", 'Basic realm="vault"')
                self.send_header("Content-Length", "0")
                self.end_headers()

            def log_message(self, *args):
                pass

        server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Deny)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        helper, askpass = self.tmp / "helper.py", self.tmp / "askpass.py"
        helper.write_text(FAKE_HELPER, encoding="utf-8")
        askpass.write_text(FAKE_ASKPASS, encoding="utf-8")
        self.git(pc, "remote", "set-url", "origin", "http://127.0.0.1:%d/vault.git" % server.server_address[1])
        self.git(pc, "config", "credential.helper", "!%s %s" % (_shell_word(sys.executable), _shell_word(helper)))
        script = "%s %s" % (_shell_word(sys.executable), _shell_word(askpass))
        extra = {"FAKE_HELPER_LOG": str(self.tmp / "helper.log"), "FAKE_ASKPASS_LOG": str(self.tmp / "askpass.log"),
                 "GIT_ASKPASS": script, "SSH_ASKPASS": script, "DISPLAY": ":0", "GCM_INTERACTIVE": "always"}
        ids, elapsed = self.waiting("pc", extra, settle=False)
        self.assertEqual(ids, ["20261120-100000-aaaa"])
        self.assertLess(elapsed, self.mod.NOTICE_TOTAL_S + 1.0)
        # the fetch ends by itself (a prompt would wait for an answer forever)
        self.settle("pc", limit=30)
        self.assertFalse((self.tmp / "askpass.log").exists())
        calls = [json.loads(line) for line in (self.tmp / "helper.log").read_text(encoding="utf-8").splitlines()]
        self.assertTrue(calls)
        for call in calls:
            self.assertEqual(call["GCM_INTERACTIVE"], "never")
            self.assertEqual(call["GIT_TERMINAL_PROMPT"], "0")
            self.assertIn("credential.interactive", call["GIT_CONFIG_PARAMETERS"])
        self.assertNotIn("store", [call["args"][-1] for call in calls if call["args"]])

    def test_ssh_is_kept_non_interactive(self):
        pc = self.devices["pc"]["vault"]
        seen = []

        class Done:
            pid = None

            def wait(self, timeout=None):
                return 0

        def capture(argv, cwd, env):
            seen.append((argv, env))
            return Done()

        real_git_bytes = self.mod.git_bytes

        def config_times_out(vault, args, *rest, **kwargs):
            return (None, b"") if args[:1] == ["config"] else real_git_bytes(vault, args, *rest, **kwargs)

        def fetch():
            return self.mod.notice_fetch(pc, pc / ".git", 1.0, time.monotonic() + 5)[0]

        with mock.patch.dict(os.environ, self.env_for("pc"), clear=True), \
                mock.patch.object(self.mod, "start_detached", capture):
            self.assertEqual(fetch(), "done")
            self.git(pc, "config", "core.sshCommand", "ssh -i my-key")
            self.age_fetch("pc")
            fetch()
            self.age_fetch("pc")
            os.environ["GIT_SSH"] = "plink"
            self.git(pc, "config", "--unset", "core.sshCommand")
            fetch()
            del os.environ["GIT_SSH"]
            self.age_fetch("pc")
            with mock.patch.object(self.mod, "git_bytes", config_times_out):
                fetch()
            self.age_fetch("pc")
            with mock.patch.object(self.mod, "git_version", lambda deadline: (2, 28)):
                self.assertEqual(fetch(), "old-git")  # no --no-write-fetch-head: no fetch at all
            with mock.patch.object(self.mod, "git_version", lambda deadline: None):
                self.assertEqual(fetch(), "old-git")
        (argv, first), (_, second), (_, third), (_, fourth) = seen
        self.assertEqual(first["GIT_SSH_COMMAND"], "ssh -o BatchMode=yes")
        self.assertNotIn("GIT_SSH_COMMAND", second)  # the user's own core.sshCommand is used as it is
        self.assertNotIn("GIT_SSH_COMMAND", third)
        self.assertEqual(fourth["GIT_SSH_COMMAND"], "ssh -o BatchMode=yes")  # unknown counts as unset
        self.assertIn("fetch", argv)
        self.assertIn("--no-write-fetch-head", argv)
        self.assertNotIn("merge", argv)
        self.assertNotIn("pull", argv)
        self.assertIn("credential.interactive=never", argv)

    def test_pid_liveness(self):
        self.assertTrue(self.mod.pid_alive(os.getpid()))
        child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"])
        try:
            self.assertTrue(self.mod.pid_alive(child.pid))
        finally:
            child.kill()
            child.wait()
        self.assertFalse(self.mod.pid_alive(child.pid))
        stamp_file = self.devices["pc"]["home"] / "notice-fetch.stamp"
        for text in ("", "{bad", '{"pid": "1"}', '{"pid": true}', '{"pid": -4}', "[]"):
            stamp_file.write_text(text, encoding="utf-8")
            self.assertFalse(self.mod.fetch_running(stamp_file, time.time()), text)

    # ------------------------------------------------------------ receive on a vault that is behind

    def test_receive_explains_a_vault_that_is_behind(self):
        pc = self.devices["pc"]["vault"]
        (pc / "README.md").write_text("local unsaved edit\n", encoding="utf-8")
        self.remote_edit_on("mac", "README.md", "remote edit\n")
        tid = self.sent_id(self.aktar("mac", "send", str(self.make_file("a.bin")), "--to", "pc")[1])
        head = self.git(pc, "rev-parse", "HEAD").strip()
        _, out, err = self.aktar("pc", "receive", tid, expect=1)
        self.assertIn("is on the vault's remote but not in the vault yet", err)
        self.assertIn("clash with the remote's changes", err)
        self.assertNotIn("no transfer", err)
        self.assertEqual(self.git(pc, "rev-parse", "HEAD").strip(), head)
        self.assertEqual(self.records("pc"), [])  # no record file was written
        self.assertFalse(self.devices["pc"]["inbox"].exists() and any(self.devices["pc"]["inbox"].iterdir()))
        _, out, err = self.aktar("pc", "receive", "all", expect=1)
        self.assertIn("1 more transfer(s) for pc are on the vault's remote", err)
        self.assertIn(tid, err)
        self.assertNotIn("nothing is waiting", out)
        self.assertEqual(self.records("pc"), [])
        # an unknown id is still "not found"
        _, _, err = self.aktar("pc", "receive", "20991231-000000-ffff", expect=1)
        self.assertIn("no transfer", err)
        # diverged history: the reason says so
        self.git(pc, "checkout", "--", "README.md")
        (pc / "local.md").write_text("local\n", encoding="utf-8")
        self.git(pc, "add", "local.md")
        self.git(pc, "commit", "-q", "-m", "local work")
        _, _, err = self.aktar("pc", "receive", tid, expect=1)
        self.assertIn("1 local commit(s) that are not on the remote yet", err)
        self.assertEqual(self.records("pc"), [])

    def test_receive_ambiguous_prefix_is_not_reported_as_behind(self):
        pc = self.devices["pc"]["vault"]
        t0 = 1_800_000_000
        ids = [self.sent_id(self.aktar("mac", "send", str(self.make_file("%d.bin" % n)), now=t0)[1]) for n in (1, 2)]
        self.assertEqual(ids[0][:15], ids[1][:15])
        self.git(pc, "pull", "-q")
        (pc / "README.md").write_text("local unsaved edit\n", encoding="utf-8")
        self.remote_edit_on("mac", "README.md", "remote edit\n")
        third = self.sent_id(self.aktar("mac", "send", str(self.make_file("3.bin")), now=t0)[1])
        _, _, err = self.aktar("pc", "receive", ids[0][:15], expect=1)
        self.assertIn("matches 2 transfers", err)
        self.assertNotIn("on the vault's remote", err)
        _, _, err = self.aktar("pc", "receive", third, expect=1)
        self.assertIn("is on the vault's remote but not in the vault yet", err)

    def test_receive_does_not_redo_a_transfer_received_elsewhere(self):
        pc = self.devices["pc"]["vault"]
        tid = self.sent_id(self.aktar("mac", "send", str(self.make_file("a.bin")))[1])
        self.git(pc, "pull", "-q")
        (record,) = self.records("pc")
        raw = record.read_bytes()
        (pc / "local.md").write_text("local\n", encoding="utf-8")  # a local commit: no fast-forward
        self.git(pc, "add", "local.md")
        self.git(pc, "commit", "-q", "-m", "local work")
        # received on a third device and pushed
        third = self.add_device("ipad")
        path = next((third / "aktarim").glob("*/*.md"))
        path.write_text(path.read_text(encoding="utf-8").replace('"bekliyor"', '"alındı"'), encoding="utf-8")
        self.git(third, "commit", "-q", "-am", "received elsewhere")
        self.git(third, "push", "-q")
        _, out, err = self.aktar("pc", "receive", tid, expect=1)
        self.assertIn("already alındı on the vault's remote", err)
        self.assertIn("local commit(s)", err)
        self.assertEqual(record.read_bytes(), raw)
        self.assertFalse(self.devices["pc"]["inbox"].exists() and any(self.devices["pc"]["inbox"].iterdir()))

    def remote_edit_on(self, device, name, text):
        vault = self.devices[device]["vault"]
        self.git(vault, "pull", "-q")
        (vault / name).write_text(text, encoding="utf-8")
        self.git(vault, "commit", "-q", "-am", "edit " + name)
        self.git(vault, "push", "-q")


def _real_rclone():
    sys.path.insert(0, str(HERE))
    try:
        import aktar
        return aktar.rclone_base({"rclone": ""})
    finally:
        sys.path.pop(0)


REAL_RCLONE = _real_rclone()


@unittest.skipUnless(REAL_RCLONE, "rclone is not installed")
class RealRcloneLocalBackendTest(Base):
    """The same round trip through the real rclone binary and its local backend (no network)."""

    def setUp(self):
        super().setUp()
        self.env["AKTAR_RCLONE"] = json.dumps(REAL_RCLONE)
        self.env["RCLONE_CONFIG"] = str(self.tmp / "rclone.conf")  # never the user's rclone config
        self.env["RCLONE_CONFIG_AKTARLOCAL_TYPE"] = "local"
        for name in self.devices:
            path = self.devices[name]["home"] / "config.json"
            cfg = json.loads(path.read_text(encoding="utf-8"))
            cfg.update(remote="aktarlocal", drive_root="drive-root")  # relative to the cwd (the temp folder)
            path.write_text(json.dumps(cfg), encoding="utf-8")

    def test_real_round_trip(self):
        data = os.urandom(300_000)
        tid = self.sent_id(self.aktar("mac", "send", str(self.make_file("clip.bin", data)), "--to", "pc")[1])
        uploaded = list((self.tmp / "drive-root").rglob("*clip.bin"))
        self.assertEqual(len(uploaded), 1)
        self.aktar("pc", "receive", tid, now=1_800_000_000)
        self.assertEqual((self.devices["pc"]["inbox"] / "clip.bin").read_bytes(), data)
        _, out, _ = self.aktar("pc", "doctor")
        self.assertIn("listable", out)
        self.aktar("pc", "cleanup", "--days", "1", "--yes", now=1_800_000_000 + 2 * DAY)
        self.assertEqual(list((self.tmp / "drive-root").rglob("*clip.bin")), [])
        self.assertEqual(frontmatter(self.records("pc")[0])["status"], "silindi")


if __name__ == "__main__":
    unittest.main(verbosity=2)
