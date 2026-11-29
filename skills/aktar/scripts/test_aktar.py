#!/usr/bin/env python3
"""Tests for aktar.py. Temporary folders only: never the real ~/.claude, rclone config, Drive or vault.

A fake rclone (written into the temp folder) stores "Drive" files in a local folder and moves deleted
files to a local trash. The vault is a pair of temporary git clones of a bare repository, so commit,
pull and push are exercised for real. When a real rclone is installed, one more test runs the same
round trip against rclone's local backend (skipped otherwise).

Run: py -3 test_aktar.py   (macOS: python3 test_aktar.py)
"""
import hashlib
import json
import os
from pathlib import Path
import shutil
import stat
import subprocess
import sys
import tempfile
import unicodedata
import unittest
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
        bogus = pc / "aktarim" / "2026-11" / "bogus.md"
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
