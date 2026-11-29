#!/usr/bin/env python3
"""aktar: move files between the user's devices through Google Drive (rclone) and record each
transfer as a note in the Git-synced notes vault, so an agent on the other device can find,
download and verify it.

Commands (through aktar.sh):
  send <path...> [--to DEVICE] [--project NAME] [--note TEXT] [--account LABEL] [--allow-sensitive]
                 upload (folders are zipped), verify the MD5 Drive reports, then write, commit and
                 push the vault record
  list [--all] [--json] [--no-pull]
                 transfers waiting for this device (all transfers with --all)
  receive <id|all> [--dest DIR] [--again] [--overwrite] [--account LABEL]
                 pull the vault, download, verify the MD5, never overwrite an existing file without
                 --overwrite, mark the record received, commit and push
  cleanup [--days 30] [--yes]
                 dry run unless --yes: move the Drive files of transfers received more than N days
                 ago to the Drive trash and mark their records deleted
  doctor         rclone, remote, Drive root, vault and device name, with next steps
  init --device NAME [...]
                 write the local config
  notice         the session-start notice (the vault-live hook calls pending_notice()): the local vault copy
                 plus the records already fetched for its upstream, after a short read-only `git fetch`
                 (at most "notice_fetch_s", 1.5 s; the whole notice within 2 s)

Local config (never in the repo): ~/.claude/aktar/config.json; AKTAR_HOME overrides the folder.
Keys: device, devices, remote, drive_root, vault, records_dir, receive_dir, rclone, vault_writer,
notice_fetch_s.
Records are written with the vault's `beyin.py note-edit` when the vault has one, else directly.
Vault git: aktar never rebases, stashes or resets. send/list/receive/cleanup first bring the vault up to
date with `git fetch` + `git merge --ff-only @{u}` (non-destructive: unrelated local edits stay, an overlap
or a diverged history is refused without touching anything), skipped while another git operation runs.
Only the record files are committed, then `git push`; a rejected or failed push leaves the commit local for
the vault's background sync.
Env for tests: AKTAR_HOME, AKTAR_RCLONE (rclone command: a path or a JSON list), AKTAR_NOW (clock,
epoch seconds), AKTAR_RETRY_SCALE (multiplies retry delays), AKTAR_PYTHON_EXE (stands in for
sys.executable when checking for a Microsoft Store Python). Exit codes: 0 ok, 1 error, 2 usage,
3 refused (sensitive file).
Python 3.9+, standard library only; Windows and macOS.
"""
import argparse
from datetime import datetime, timedelta, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import time
import unicodedata
import uuid

sys.dont_write_bytecode = True

DEFAULTS = {"device": "", "devices": [], "remote": "gdrive", "drive_root": "claude-aktar", "vault": "",
            "records_dir": "aktarim", "receive_dir": "~/Downloads/aktar", "rclone": "", "vault_writer": "auto",
            "notice_fetch_s": 1.5}
STATUS_PENDING, STATUS_RECEIVED, STATUS_DELETED = "bekliyor", "alındı", "silindi"
RECORD_TYPE = "aktarım"
ANY = "any"
CMD = "bash ~/.claude/skills/aktar/scripts/aktar.sh"
DEVICE_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,31}")
ID_RE = re.compile(r"\d{8}-\d{6}-[0-9a-f]{4}")  # what cmd_send generates; anything else is not a record
RECORD_ORDER = ("kind", "type", "title", "transfer_id", "status", "sender", "to", "project", "note", "files",
                "created", "received", "deleted", "visibility", "updated")
RECORD_MAX_BYTES = 262144
NOTICE_MAX_FILES = 300  # newest record notes read by the session-start notice
NOTICE_MAX_MONTHS = 3  # ... from the newest month folders only; `list` reads everything
NOTICE_BUDGET_S = 0.3  # and never longer than this (the hook has a few seconds for everything)
NOTICE_FETCH_MAX_S = 1.5  # "notice_fetch_s" (how long the notice waits for its git fetch) is capped at this
NOTICE_TOTAL_S = 2.0  # the whole notice (files, git commands, fetch wait), whatever the config says
NOTICE_READ_RESERVE_S = 0.4  # of that, kept for reading the upstream branch after the fetch wait
NOTICE_FETCH_FRESH_S = 60  # no notice fetch when FETCH_HEAD or the notice's own fetch is this recent
NOTICE_FETCH_PID_S = 300  # ... nor while the fetch it left running is alive (its pid is trusted this long)
NOTICE_FETCH_MIN_GIT = (2, 29)  # --no-write-fetch-head; older git: no notice fetch at all
NOTICE_MAX_BYTES = 65536
NOTICE_ITEMS = 3
NOTE_CHARS = 500
GIT_TIMEOUT = 120
LIST_TIMEOUT = 300
WRITE_RETRY_DELAYS = (0.5, 2.0)  # record writes: a busy beyin writer, a lock
UPDATE_RETRY_DELAYS = (0.2, 0.6, 1.5)
STAT_RETRY_DELAYS = (1.0, 3.0)  # Drive listings can lag right after an upload
EXIT_OK, EXIT_ERROR, EXIT_USAGE, EXIT_REFUSED = 0, 1, 2, 3


class AktarError(Exception):
    """A failure to report to the user in one line (exit 1)."""


class Conflict(Exception):
    """The record changed between reading and writing it."""


# ---------------------------------------------------------------- small helpers

def nfc(value):
    """NFC-normalized copy of a string or of every string in a JSON value (macOS may write NFD)."""
    if isinstance(value, str):
        return unicodedata.normalize("NFC", value)
    if isinstance(value, list):
        return [nfc(item) for item in value]
    if isinstance(value, dict):
        return {nfc(k): nfc(v) for k, v in value.items()}
    return value


def fold(value):
    """Comparison key: NFC, stripped, casefolded; '' for a non-string."""
    return nfc(value).strip().casefold() if isinstance(value, str) else ""


def clean_text(value, limit):
    """One line of plain text: NFC, no control characters, whitespace collapsed, at most `limit` chars."""
    if not isinstance(value, str):
        return ""
    text = "".join(" " if unicodedata.category(ch)[0] == "C" else ch for ch in nfc(value))
    text = " ".join(text.split())
    return text if len(text) <= limit else text[:limit - 1].rstrip() + "…"


def now():
    raw = os.environ.get("AKTAR_NOW")
    if raw:
        try:
            return datetime.fromtimestamp(float(raw), timezone.utc).astimezone()
        except (ValueError, OverflowError, OSError):
            pass
    return datetime.now().astimezone()


def stamp(moment):
    return moment.isoformat(timespec="seconds")


def human(moment):
    return moment.strftime("%Y-%m-%d %H:%M") if moment else "?"


def parse_stamp(value):
    if not isinstance(value, str) or not value.strip():
        return None
    text = value.strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        moment = datetime.fromisoformat(text)
    except ValueError:
        return None
    return moment if moment.tzinfo else moment.astimezone()


def size_text(size):
    if not isinstance(size, (int, float)) or isinstance(size, bool):
        return "?"
    value = float(size)
    for unit in ("B", "KB", "MB", "GB"):
        if value < 1024 or unit == "GB":
            return ("%d %s" % (value, unit)) if unit == "B" else ("%.1f %s" % (value, unit))
        value /= 1024
    return "%d B" % size


def md5_file(path):
    digest = hashlib.md5()
    with open(path, "rb") as handle:
        for chunk in iter(lambda: handle.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def pause(seconds):
    """time.sleep, scaled by AKTAR_RETRY_SCALE (tests make retries instant)."""
    try:
        scale = float(os.environ.get("AKTAR_RETRY_SCALE", "1"))
    except ValueError:
        scale = 1.0
    if seconds * scale > 0:
        time.sleep(seconds * scale)


def warn(text):
    print("aktar: warning: " + text, file=sys.stderr, flush=True)


def first_line(text, limit=300):
    lines = [line.strip() for line in (text or "").splitlines() if line.strip()]
    if not lines:
        return "no output"
    chosen = next((line for line in lines if re.search(r"(?i)\b(?:error|fatal|failed)\b", line)), lines[-1])
    return clean_text(chosen, limit)


def tail(text, count=3, limit=400):
    lines = [line.strip() for line in (text or "").splitlines() if line.strip()]
    return clean_text(" | ".join(lines[-count:]), limit) if lines else "no output"


def atomic_write(path, text):
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(".%s.%s.tmp" % (path.name, uuid.uuid4().hex[:8]))
    try:
        with temporary.open("w", encoding="utf-8", newline="\n") as out:
            out.write(text)
            out.flush()
            os.fsync(out.fileno())
        os.replace(str(temporary), str(path))
    finally:
        if temporary.exists():
            try:
                temporary.unlink()
            except OSError:
                pass


# ---------------------------------------------------------------- config

def home_dir():
    custom = os.environ.get("AKTAR_HOME")
    return Path(custom).expanduser() if custom else Path.home() / ".claude" / "aktar"


def config_path():
    return home_dir() / "config.json"


def default_vault():
    """$SECOND_BRAIN_DIR, else ~/second_brain, else C:/second_brain on Windows (first that exists)."""
    custom = os.environ.get("SECOND_BRAIN_DIR")
    if custom:
        return Path(custom).expanduser()
    paths = [Path.home() / "second_brain"] + ([Path("C:/second_brain")] if os.name == "nt" else [])
    return next((path for path in paths if path.is_dir()), paths[0])


def valid_records_dir(value):
    parts = [part for part in value.replace("\\", "/").split("/")]
    return bool(value) and not value.startswith(("/", "\\")) and ":" not in value and all(
        part and part not in (".", "..") and not part.startswith(".") for part in parts)


def load_config():
    """(config, problems). A missing file gives the defaults with cfg['exists'] False."""
    cfg = {key: (list(value) if isinstance(value, list) else value) for key, value in DEFAULTS.items()}
    problems = []
    path = config_path()
    cfg["exists"] = path.is_file()
    raw = {}
    if cfg["exists"]:
        try:
            raw = json.loads(path.read_text(encoding="utf-8-sig"))
        except (OSError, ValueError) as exc:
            problems.append("cannot read %s (%s)" % (path, exc))
            raw = {}
        if not isinstance(raw, dict):
            problems.append("%s is not a JSON object" % path)
            raw = {}
    for key, value in raw.items():
        if key not in DEFAULTS:
            continue  # unknown keys (comments) are ignored
        if key == "notice_fetch_s":
            # int and float compare exactly (a huge int never goes through float()); NaN and inf fail
            if isinstance(value, (int, float)) and not isinstance(value, bool) and 0 <= value < float("inf"):
                cfg[key] = float(min(value, NOTICE_FETCH_MAX_S))
            else:
                problems.append('"notice_fetch_s" must be a number of seconds (0 turns the notice fetch off)')
        elif key == "devices":
            if isinstance(value, list) and all(isinstance(item, str) for item in value):
                cfg[key] = [nfc(item).strip() for item in value if item.strip()]
            else:
                problems.append('"devices" must be a list of device names')
        elif key == "rclone":
            if isinstance(value, str) or (isinstance(value, list) and value
                                          and all(isinstance(item, str) for item in value)):
                cfg[key] = value
            else:
                problems.append('"rclone" must be a path or a list of command words')
        elif isinstance(value, str):
            cfg[key] = nfc(value).strip()
        else:
            problems.append('"%s" must be a string' % key)
    if cfg["device"] and (not DEVICE_RE.fullmatch(cfg["device"]) or fold(cfg["device"]) == ANY):
        problems.append('device name %r: use 1-32 letters, digits, ".", "_" or "-" (not "any")' % cfg["device"])
    for name in cfg["devices"]:
        if not DEVICE_RE.fullmatch(name) or fold(name) == ANY:
            problems.append('"devices" entry %r is not a valid device name' % name)
    if not valid_records_dir(cfg["records_dir"]):
        problems.append('"records_dir" must be a vault-relative folder such as "aktarim"')
        cfg["records_dir"] = DEFAULTS["records_dir"]
    cfg["records_dir"] = cfg["records_dir"].replace("\\", "/").strip("/")
    cfg["remote"] = cfg["remote"].rstrip(":") or DEFAULTS["remote"]
    cfg["drive_root"] = cfg["drive_root"].replace("\\", "/").strip("/")
    if cfg["vault_writer"] not in ("auto", "beyin", "direct"):
        problems.append('"vault_writer" must be "auto", "beyin" or "direct"')
        cfg["vault_writer"] = "auto"
    cfg["vault_path"] = config_dir_value(cfg["vault"]) if cfg["vault"] else default_vault()
    cfg["receive_path"] = config_dir_value(cfg["receive_dir"] or DEFAULTS["receive_dir"])
    return cfg, problems


def config_dir_value(value):
    """A folder from the config: `~` expanded, a relative path taken from the home folder."""
    path = Path(value).expanduser()
    return path if path.is_absolute() else Path.home() / path


def absolute(value):
    """A folder given on the command line: `~` expanded, a relative path taken from the current folder."""
    return Path(os.path.abspath(str(Path(value).expanduser())))


def require_config(need_vault=True):
    cfg, problems = load_config()
    if not cfg["exists"]:
        raise AktarError("not set up on this device: no %s. Run `%s init --device <name>` (see the skill's "
                         "first-time setup), then `%s doctor`." % (config_path(), CMD, CMD))
    if problems:
        raise AktarError("config: " + "; ".join(problems))
    if not cfg["device"]:
        raise AktarError('no device name in %s. Run `%s init --device <name>`.' % (config_path(), CMD))
    if need_vault and not cfg["vault_path"].is_dir():
        raise AktarError('vault not found at %s; set "vault" in %s.' % (cfg["vault_path"], config_path()))
    return cfg


def records_root(cfg):
    return cfg["vault_path"] / cfg["records_dir"]


# ---------------------------------------------------------------- rclone

def rclone_candidates():
    if os.name == "nt":
        out = []
        local = os.environ.get("LOCALAPPDATA")
        if local:
            base = Path(local) / "Microsoft" / "WinGet"
            out.append(base / "Links" / "rclone.exe")
            try:
                out.extend(sorted((base / "Packages").glob("Rclone.Rclone*/rclone-*/rclone.exe"), reverse=True))
            except OSError:
                pass
        out.append(Path(os.environ.get("ProgramFiles") or r"C:\Program Files") / "rclone" / "rclone.exe")
        return out
    return [Path("/opt/homebrew/bin/rclone"), Path("/usr/local/bin/rclone"), Path("/usr/bin/rclone")]


def rclone_base(cfg):
    """The rclone command as a list of words, else None: AKTAR_RCLONE, config "rclone", PATH, usual places."""
    value = os.environ.get("AKTAR_RCLONE") or cfg.get("rclone")
    if isinstance(value, list) and value:
        return [str(item) for item in value]
    if isinstance(value, str) and value.strip():
        text = value.strip()
        if text.startswith("["):
            try:
                parsed = json.loads(text)
            except ValueError:
                parsed = None
            if isinstance(parsed, list) and parsed and all(isinstance(item, str) for item in parsed):
                return parsed
        return [str(Path(text).expanduser())]
    found = shutil.which("rclone")
    if found:
        return [found]
    for candidate in rclone_candidates():
        if candidate.is_file():
            return [str(candidate)]
    return None


INSTALL_HINT = ("install rclone (Windows: `winget install Rclone.Rclone`, then open a new terminal; "
                "macOS: `brew install rclone`), or set \"rclone\" in %s to its path")


class Rclone:
    def __init__(self, cfg):
        self.base = rclone_base(cfg)
        self.remote = cfg["remote"]
        self.root = cfg["drive_root"]

    def require(self):
        if not self.base:
            raise AktarError("rclone not found: " + INSTALL_HINT % config_path())
        return self

    def target(self, path=""):
        return "%s:%s" % (self.remote, path)

    def run(self, args, timeout=None):
        try:
            done = subprocess.run(self.base + list(args), stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                  stderr=subprocess.PIPE, timeout=timeout)
        except subprocess.TimeoutExpired:
            raise AktarError("rclone %s timed out" % args[0])
        except OSError as exc:
            raise AktarError("cannot run rclone (%s): %s" % (" ".join(self.base), exc))
        return (done.returncode, done.stdout.decode("utf-8", "replace"), done.stderr.decode("utf-8", "replace"))

    def upload(self, local, path):
        code, _, err = self.run(["copyto", str(local), self.target(path)])
        if code != 0:
            raise AktarError("upload to %s failed: %s%s" % (self.target(path), tail(err), rclone_hint(self.remote, err)))

    def download(self, path, local):
        code, _, err = self.run(["copyto", self.target(path), str(local)])
        if code != 0:
            raise AktarError("download of %s failed: %s%s" % (self.target(path), tail(err),
                                                               rclone_hint(self.remote, err)))

    def stat(self, path):
        """The lsjson entry (with Hashes and, on Drive, ID) of the file at `path`; None when it is absent."""
        folder, _, name = path.rpartition("/")
        code, out, err = self.run(["lsjson", "--hash", "--files-only", "--no-mimetype", self.target(folder)],
                                  timeout=LIST_TIMEOUT)
        if code == 3:  # rclone: directory not found
            return None
        if code != 0:
            raise AktarError("cannot list %s: %s%s" % (self.target(folder), tail(err), rclone_hint(self.remote, err)))
        try:
            items = json.loads(out or "[]")
        except ValueError:
            raise AktarError("rclone lsjson returned no JSON for %s" % self.target(folder))
        wanted = nfc(name)
        for item in items if isinstance(items, list) else []:
            if isinstance(item, dict) and nfc(str(item.get("Name", ""))) == wanted and not item.get("IsDir"):
                return item
        return None

    def delete(self, path):
        """Delete one file; on Google Drive it goes to the Drive trash (forced, whatever the remote's config)."""
        code, _, err = self.run(["deletefile", "--drive-use-trash=true", self.target(path)], timeout=LIST_TIMEOUT)
        if code != 0:
            raise AktarError("could not delete %s: %s%s" % (self.target(path), tail(err), rclone_hint(self.remote, err)))


EXPIRED_TOKEN = re.compile(r"(?i)invalid_grant|token (?:has been )?expired|expired or revoked|"
                           r"couldn't fetch token|token refresh failed")


def token_hint(remote, err):
    """The reconnect hint when rclone's error says the Google token expired or was revoked, else ''."""
    if not EXPIRED_TOKEN.search(err or ""):
        return ""
    return (" -> the Google token expired or was revoked: run `rclone config reconnect %s:` on this device "
            "(an app still in Testing mode needs this about weekly)" % remote)


MISSING_SECTION = re.compile(r"(?i)didn't find section in config file")


def store_python():
    """True for the Microsoft Store Python (under ...\\WindowsApps\\): its MSIX packaging virtualizes %APPDATA%
    for every child process, so rclone started from it may not see %APPDATA%\\rclone\\rclone.conf."""
    exe = os.environ.get("AKTAR_PYTHON_EXE") or sys.executable or ""
    return os.name == "nt" and "windowsapps" in exe.replace("/", "\\").casefold()


def appdata_rclone_conf():
    appdata = os.environ.get("APPDATA")
    return Path(appdata) / "rclone" / "rclone.conf" if appdata else None


def windows_config_hint():
    """The fix for rclone not finding its config when run from this Python on Windows, else ''."""
    if os.name != "nt":
        return ""
    conf = appdata_rclone_conf()
    exists = conf is not None and os.path.exists(str(conf))
    store = store_python()
    if not (store or exists):
        return ""
    why = ("this is the Microsoft Store Python, which virtualizes %APPDATA% for the programs it starts" if store
           else "a Microsoft Store Python virtualizes %APPDATA% for the programs it starts")
    seen = ("it exists as seen from this Python" if exists
            else "it is not visible from this Python, but may still exist outside the virtualized view")
    return (" -> on Windows, rclone started by aktar may read a different %%APPDATA%% than your terminal (%s). "
            "Move %s (%s) to %%USERPROFILE%%\\.config\\rclone\\rclone.conf: rclone uses that file when the "
            "%%APPDATA%% one is missing. `rclone config file` shows which file rclone uses"
            % (why, conf or "%APPDATA%\\rclone\\rclone.conf", seen))


def rclone_hint(remote, err):
    """A next step for a failed rclone command: an expired token, or a remote rclone cannot find."""
    hint = token_hint(remote, err)
    if hint or not MISSING_SECTION.search(err or ""):
        return hint
    return windows_config_hint() or (" -> rclone, as started by aktar, has no remote \"%s:\" in its config; "
                                     "`rclone config file` shows which file it reads; run `%s doctor`" % (remote, CMD))


def remote_settings(rclone):
    """The rclone config of our remote as a dict, read in memory from `rclone config dump` (which includes the
    token: never print it). None when it cannot be read."""
    code, out, _ = rclone.run(["config", "dump"], timeout=30)
    if code != 0:
        return None
    try:
        data = json.loads(out or "{}")
    except ValueError:
        return None
    section = data.get(rclone.remote) if isinstance(data, dict) else None
    return section if isinstance(section, dict) else None


def remote_md5(info):
    hashes = info.get("Hashes") if isinstance(info, dict) else None
    if not isinstance(hashes, dict):
        return ""
    value = hashes.get("md5") or hashes.get("MD5") or ""
    return value.lower() if isinstance(value, str) else ""


# ---------------------------------------------------------------- sensitive files

KEY_EXTENSIONS = {".pem", ".p12", ".pfx", ".p8", ".jks", ".keystore", ".ppk", ".kdbx", ".keychain",
                  ".keychain-db", ".ovpn"}  # .key is checked by content: Keynote files are zips
SECRET_FILES = {".netrc", "_netrc", ".npmrc", ".pypirc", ".git-credentials", ".htpasswd", ".pgpass", "rclone.conf",
                "credentials", ".dockercfg"}
SECRET_DIRS = {".ssh", ".gnupg", ".aws", ".azure", ".kube", ".docker", ".password-store", ".terraform.d"}
CONFIG_SECRET_DIRS = {"gh", "gcloud", "rclone", "op", "hub", "doctl", "heroku"}  # under .config/
SSH_KEY = re.compile(r"id_(?:rsa|dsa|ecdsa|ed25519)(?:_sk)?(?:[._-].*)?")
SECRET_WORDS = re.compile(r"secret|credential|passw(?:or)?d|private[ _.-]?key|api[ _.-]?key|service[ _.-]?account"
                          r"|keystore")
TOKEN_WORD = re.compile(r"(?<![a-z])(?:access[ _.-]?|auth[ _.-]?|refresh[ _.-]?)?tokens?(?![a-z])")
# Name words (secret, password, token, ...) count only for config/text-like files: a screenshot called
# password-screen.png or a PasswordResetView.swift is no secret.
CONFIG_EXTENSIONS = {"", ".json", ".yaml", ".yml", ".txt", ".ini", ".cfg", ".conf", ".toml", ".xml", ".plist",
                     ".properties"}
SOURCE_EXTENSIONS = {".swift", ".kt", ".kts", ".java", ".scala", ".groovy", ".ts", ".tsx", ".js", ".jsx", ".mjs",
                     ".cjs", ".py", ".go", ".rb", ".cs", ".fs", ".vb", ".c", ".h", ".cc", ".cpp", ".hpp", ".m", ".mm",
                     ".rs", ".php", ".dart", ".lua", ".pl", ".r", ".sh", ".bash", ".zsh", ".ps1", ".sql", ".vue",
                     ".svelte", ".ex", ".exs", ".erl", ".clj", ".hs", ".elm", ".zig", ".nim", ".css", ".scss", ".html"}
ENV_TEMPLATE_SUFFIXES = (".example", ".sample", ".template", ".dist")
FIREBASE_CONFIGS = {"googleservice-info.plist", "google-services.json"}  # their AIza keys are public client ids
GOOGLE_API_KEY = "contains a Google API key"
CONTENT_MARKERS = (
    (re.compile(rb"-----BEGIN [A-Z0-9 ]*PRIVATE KEY"), "contains a private key"),  # PEM, OpenSSH, PGP
    (re.compile(rb'"type"\s*:\s*"service_account"'), "contains a cloud service-account key"),
    (re.compile(rb'"private_key"\s*:'), "contains a private key field"),
    (re.compile(rb"(?<![A-Za-z0-9_])gh[pousr]_[A-Za-z0-9]{36}(?![A-Za-z0-9])"), "contains a GitHub token"),
    (re.compile(rb"(?<![A-Za-z0-9_])github_pat_[A-Za-z0-9_]{60,}"), "contains a GitHub token"),
    (re.compile(rb"(?<![A-Za-z0-9])(?:AKIA|ASIA)[A-Z0-9]{16}(?![A-Za-z0-9])"), "contains an AWS access key"),
    (re.compile(rb"(?<![A-Za-z0-9])xox[bpas]-[0-9]+-[0-9A-Za-z-]{10,}"), "contains a Slack token"),
    (re.compile(rb"(?<![A-Za-z0-9_-])sk-(?:proj-|ant-[a-z0-9]+-)?(?=[A-Za-z0-9_-]*[0-9])(?=[A-Za-z0-9_-]*[A-Z])"
                rb"[A-Za-z0-9_-]{32,}"), "contains an API secret key (sk-...)"),
    (re.compile(rb"(?<![A-Za-z0-9_-])AIza[0-9A-Za-z_-]{35}(?![A-Za-z0-9_-])"), GOOGLE_API_KEY),
)
ZIP_SKIP_DIRS = {".git"}  # never zipped (remote URLs can hold tokens) and not scanned


def sensitive_name(name):
    """Why a file name looks like a secret, else None. Source code is never sensitive by name; the words
    (secret, password, token, ...) count only for config/text-like files."""
    lowered = nfc(name).casefold()
    extension = os.path.splitext(lowered)[1]
    if extension in SOURCE_EXTENSIONS:
        return None
    if (lowered.startswith(".env") or lowered.endswith(".env")) and not lowered.endswith(ENV_TEMPLATE_SUFFIXES):
        return "environment file (.env, .envrc, ...)"
    if extension in KEY_EXTENSIONS:
        return "key or certificate file (*%s)" % extension
    if SSH_KEY.fullmatch(lowered) and not lowered.endswith(".pub"):
        return "SSH private key"
    if lowered in SECRET_FILES:
        return "credentials file"
    if extension in CONFIG_EXTENSIONS and SECRET_WORDS.search(lowered):
        return "name suggests a secret or credential"
    if extension in CONFIG_EXTENSIONS and TOKEN_WORD.search(lowered):
        return "name suggests a token"
    return None


def sensitive_file(path):
    reason = sensitive_name(path.name)
    if reason:
        return reason
    try:
        with open(path, "rb") as handle:
            head = handle.read(65536)
    except OSError:
        return None
    lowered = nfc(path.name).casefold()
    for marker, why in CONTENT_MARKERS:
        if why == GOOGLE_API_KEY and lowered in FIREBASE_CONFIGS:
            continue
        if marker.search(head):
            return why
    if os.path.splitext(lowered)[1] == ".key" and not head.startswith(b"PK\x03\x04"):
        return "key file (*.key, not a Keynote document)"
    return None


def secret_folder(parts):
    """True when a path's folder names include a secrets folder (~/.ssh, ~/.kube, ~/.config/gh, ...)."""
    names = [nfc(part).casefold() for part in parts]
    return any(name in SECRET_DIRS or (index and names[index - 1] == ".config" and name in CONFIG_SECRET_DIRS)
               for index, name in enumerate(names))


def sensitive_hits(path):
    """[(path, reason)] for a file, or for every file and secrets folder inside a folder. A path inside a
    secrets folder is refused whatever its own name."""
    resolved = Path(os.path.abspath(str(path)))
    ancestors = resolved.parts[:-1] if not path.is_dir() else resolved.parts
    if secret_folder(ancestors):
        return [(path, "inside a secrets folder")]
    if not path.is_dir():
        reason = sensitive_file(path)
        return [(path, reason)] if reason else []
    hits = []
    for folder, dirs, files in os.walk(str(path)):
        dirs[:] = sorted(name for name in dirs if name not in ZIP_SKIP_DIRS)
        for name in dirs:
            if secret_folder(Path(folder, name).relative_to(path).parts):
                hits.append((Path(folder) / name, "secrets folder"))
        dirs[:] = [name for name in dirs if not secret_folder(Path(folder, name).relative_to(path).parts)]
        for name in sorted(files):
            reason = sensitive_file(Path(folder) / name)
            if reason:
                hits.append((Path(folder) / name, reason))
    return hits


# ---------------------------------------------------------------- files and names

def zip_folder(folder, out_dir):
    import zipfile
    name = folder.resolve().name or "folder"
    out_dir.mkdir(parents=True, exist_ok=True)
    target = out_dir / (name + ".zip")
    with zipfile.ZipFile(str(target), "w", zipfile.ZIP_DEFLATED, allowZip64=True, strict_timestamps=False) as archive:
        for current, dirs, files in os.walk(str(folder)):
            dirs[:] = sorted(name for name in dirs if name not in ZIP_SKIP_DIRS)
            relative = Path(current).relative_to(folder)
            base = Path(name) / relative
            if not dirs and not files:
                archive.writestr(base.as_posix().rstrip("/") + "/", b"")
            for file_name in sorted(files):
                source = Path(current) / file_name
                if source.is_file():
                    archive.write(str(source), (base / file_name).as_posix())
    return target


def unique_name(name, used):
    stem, extension = os.path.splitext(name)
    candidate, number = name, 2
    while fold(candidate) in used:
        candidate = "%s-%d%s" % (stem, number, extension)
        number += 1
    used.add(fold(candidate))
    return candidate


WINDOWS_DEVICE = re.compile(r"(?i)(?:con|prn|aux|nul|com[0-9]|lpt[0-9])(?:\..*)?")


def safe_local_name(name):
    """A file name every supported file system stores: no separators or reserved characters."""
    text = "".join("_" if ch in '<>:"/\\|?*' or ord(ch) < 32 else ch for ch in nfc(name or ""))
    text = text.strip().rstrip(" .") or "file"
    if WINDOWS_DEVICE.fullmatch(text):
        text = "_" + text
    if len(text) > 200:
        stem, extension = os.path.splitext(text)
        text = stem[:200 - len(extension)] + extension
    return text


def free_path(folder, name, reserved):
    stem, extension = os.path.splitext(name)
    for number in range(2, 10000):
        candidate = folder / ("%s (%d)%s" % (stem, number, extension))
        if not candidate.exists() and fold(candidate.name) not in reserved:
            return candidate
    raise AktarError("no free file name for %s in %s" % (name, folder))


def slug(name):
    ascii_name = unicodedata.normalize("NFKD", name).encode("ascii", "ignore").decode("ascii")
    text = re.sub(r"[^A-Za-z0-9._-]+", "-", ascii_name).strip("-.")
    return text[:40].rstrip("-.")


# ---------------------------------------------------------------- records

def split_frontmatter(text):
    """The JSON object between a leading '---' line and the next '---' line, else None."""
    lines = text.lstrip("\ufeff").splitlines()
    if not lines or lines[0].strip() != "---":
        return None
    for index in range(1, len(lines)):
        if lines[index].strip() == "---":
            try:
                data = json.loads("\n".join(lines[1:index]))
            except (ValueError, RecursionError):
                return None
            return data if isinstance(data, dict) else None
    return None


def is_record(meta):
    """A transfer record: a well-formed transfer id (it ends up in file names) and a files list."""
    return (isinstance(meta, dict) and isinstance(meta.get("transfer_id"), str)
            and ID_RE.fullmatch(meta["transfer_id"].strip()) is not None and isinstance(meta.get("files"), list))


def read_record(path, max_bytes=RECORD_MAX_BYTES):
    """(meta, raw bytes) of a transfer record, NFC-normalized; (None, raw) when it is not one."""
    with path.open("rb") as handle:
        raw = handle.read(max_bytes + 1)
    if len(raw) > max_bytes:
        return None, None
    return parse_record(raw), raw


def parse_record(raw):
    """The NFC-normalized frontmatter of a transfer record's bytes, else None."""
    meta = split_frontmatter(raw.decode("utf-8", "replace"))
    meta = nfc(meta) if meta is not None else None
    return meta if is_record(meta) else None


def record_paths(root, limit=None, months=None):
    """Record notes under `root`, newest first (month folders and transfer ids sort by time). With `months`,
    only the newest that many month folders are read (and no loose notes at the top)."""
    if not root.is_dir():
        return []
    try:
        folders = sorted((entry for entry in root.iterdir() if entry.is_dir() and not entry.name.startswith(".")),
                         key=lambda entry: entry.name, reverse=True)
    except OSError:
        return []
    if months:
        folders = folders[:months]
    paths = []
    for month in folders:
        try:
            paths.extend(sorted((entry for entry in month.glob("*.md") if not entry.name.startswith(".")),
                                key=lambda entry: entry.name, reverse=True))
        except OSError:
            continue
        if limit and len(paths) >= limit:
            break
    if not months:
        try:
            paths.extend(sorted((entry for entry in root.glob("*.md") if not entry.name.startswith(".")),
                                key=lambda entry: entry.name, reverse=True))
        except OSError:
            pass
    return paths[:limit] if limit else paths


class Record:
    def __init__(self, path, meta):
        self.path, self.meta = path, meta

    @property
    def id(self):
        return self.meta["transfer_id"].strip()

    @property
    def status(self):
        value = self.meta.get("status")
        return nfc(value).strip() if isinstance(value, str) else ""

    def status_is(self, wanted):
        return fold(self.status) == fold(wanted)

    @property
    def sender(self):
        sender = self.meta.get("sender")
        device = sender.get("device") if isinstance(sender, dict) else None
        return device.strip() if isinstance(device, str) else ""

    @property
    def to(self):
        value = self.meta.get("to")
        return value.strip() if isinstance(value, str) and value.strip() else ANY

    @property
    def files(self):
        return [entry for entry in self.meta.get("files") or [] if isinstance(entry, dict)]

    def pending_for(self, device):
        return (self.status_is(STATUS_PENDING) and fold(self.sender) != fold(device)
                and fold(self.to) in (ANY, fold(device)))


def load_records(cfg, limit=None, max_bytes=RECORD_MAX_BYTES, months=None, deadline=None):
    records = []
    for path in record_paths(records_root(cfg), limit, months):
        if deadline is not None and time.monotonic() > deadline:
            break
        try:
            meta, _ = read_record(path, max_bytes)
        except OSError:
            continue
        if meta is not None:
            records.append(Record(path, meta))
    return records


def find_record(records, ident):
    ident = ident.strip()
    exact = [record for record in records if record.id == ident]
    if exact:
        return exact[0]
    matches = [record for record in records if len(ident) >= 6 and record.id.startswith(ident)]
    if len(matches) == 1:
        return matches[0]
    if matches:
        raise AktarError("%r matches %d transfers; give the full id" % (ident, len(matches)))
    raise AktarError("no transfer %r in the vault (after the pull); see `%s list --all`" % (ident, CMD))


def cell(text):
    return clean_text(str(text), 200).replace("|", "\\|")


def render(meta):
    ordered = {key: meta[key] for key in RECORD_ORDER if key in meta}
    ordered.update({key: value for key, value in meta.items() if key not in ordered})
    return "---\n%s\n---\n\n%s" % (json.dumps(ordered, ensure_ascii=False, indent=2), record_body(ordered))


def record_body(meta):
    """Short Turkish summary; regenerated from the frontmatter on every write."""
    record = Record(None, meta)
    to = "herhangi bir diğer cihaz" if fold(record.to) == ANY else record.to
    lines = ["# %s" % clean_text(meta.get("title") or "Aktarım", 200), "",
             "Gönderen: %s · Hedef: %s · Tarih: %s" % (record.sender or "?", to, human(parse_stamp(meta.get("created"))))]
    if isinstance(meta.get("project"), str) and meta["project"]:
        lines.append("Proje: %s" % clean_text(meta["project"], 100))
    if isinstance(meta.get("note"), str) and meta["note"]:
        lines.append("Not: %s" % clean_text(meta["note"], NOTE_CHARS))
    lines += ["", "| Dosya | Boyut | MD5 | Drive yolu |", "|---|---|---|---|"]
    for entry in record.files:
        name = cell(entry.get("name", "?"))
        if entry.get("zipped_from"):
            name += " (klasör %s, zip)" % cell(entry["zipped_from"])
        lines.append("| %s | %s | `%s` | `%s` |" % (name, size_text(entry.get("size")), cell(entry.get("md5", "")),
                                                   cell(entry.get("drive_path", ""))))
    lines.append("")
    if record.status_is(STATUS_PENDING):
        lines += ["Almak için (hedef cihazda, skill `aktar`): `aktar receive %s`" % record.id, ""]
    lines += ["## Geçmiş", "", "- %s: gönderildi (%s)." % (human(parse_stamp(meta.get("created"))), record.sender or "?")]
    received = meta.get("received")
    if isinstance(received, dict):
        paths = [p for p in received.get("paths") or [] if isinstance(p, str)]
        lines.append("- %s: alındı (%s)%s" % (human(parse_stamp(received.get("at"))), received.get("device") or "?",
                                              (": " + ", ".join("`%s`" % p for p in paths)) if paths else "."))
    deleted = meta.get("deleted")
    if isinstance(deleted, dict):
        lines.append("- %s: Drive'dan silindi, Drive çöp kutusunda (%s)." % (human(parse_stamp(deleted.get("at"))),
                                                                         deleted.get("device") or "?"))
    return "\n".join(lines) + "\n"


class Writer:
    """Writes record notes the way the vault's other agents do: `beyin.py note-edit` (expected hash,
    exit 2 = conflict) when the vault has beyin.py, else an atomic direct write."""

    def __init__(self, cfg):
        self.vault = cfg["vault_path"]
        beyin = self.vault / "beyin.py"
        mode = cfg["vault_writer"]
        if mode == "beyin" and not beyin.is_file():
            raise AktarError('"vault_writer" is "beyin" but %s does not exist' % beyin)
        self.beyin = beyin if mode != "direct" and beyin.is_file() else None

    def write(self, relative, text, old_raw):
        if self.beyin is not None:
            return self._beyin(relative, text, old_raw)
        path = self.vault / relative
        current = path.read_bytes() if path.exists() else None
        if current != old_raw:
            raise Conflict()
        atomic_write(path, text)

    def _beyin(self, relative, text, old_raw):
        if old_raw is None:
            request = {"source": relative, "expected_sha256": None, "content": text}
        else:
            request = {"source": relative, "expected_sha256": hashlib.sha256(old_raw).hexdigest(),
                       "edits": [{"old": old_raw.decode("utf-8"), "new": text}]}
        try:
            done = subprocess.run([sys.executable, str(self.beyin), "note-edit", "--file", "-"],
                                  input=json.dumps(request).encode("utf-8"), stdout=subprocess.PIPE,
                                  stderr=subprocess.PIPE, cwd=str(self.vault), timeout=GIT_TIMEOUT)
        except (OSError, subprocess.SubprocessError) as exc:
            raise AktarError("cannot run beyin note-edit: %s" % exc)
        if done.returncode == 2:
            raise Conflict()
        if done.returncode != 0:
            message = done.stdout.decode("utf-8", "replace") + done.stderr.decode("utf-8", "replace")
            try:
                message = json.loads(done.stdout.decode("utf-8", "replace")).get("message") or message
            except (ValueError, AttributeError):
                pass
            raise AktarError("beyin note-edit failed for %s: %s" % (relative, first_line(message)))


def file_bytes(path):
    try:
        return path.read_bytes()
    except FileNotFoundError:
        return None


def written(path, text):
    """True when `path` holds exactly `text` (a writer that failed after writing still counts)."""
    raw = file_bytes(path)
    return raw is not None and raw.replace(b"\r\n", b"\n") == text.encode("utf-8")


class RecordUncertain(AktarError):
    """The record file exists after a failed create, but not with the content we wrote."""


def create_record(cfg, writer, relative, text):
    """Write a new record. After a failure (beyin may fail or time out after writing, or be busy) the file
    is checked: exactly our text is success, absent is retried with a delay, anything else is uncertain."""
    path = cfg["vault_path"] / relative
    error = None
    for attempt in range(len(WRITE_RETRY_DELAYS) + 1):
        try:
            writer.write(relative, text, None)
            return
        except (AktarError, Conflict, OSError) as exc:
            error = exc
        if written(path, text):
            return
        if file_bytes(path) is not None:
            raise RecordUncertain("%s exists but differs from the record being written (%s)"
                                  % (relative, str(error) or type(error).__name__))
        if attempt < len(WRITE_RETRY_DELAYS):
            pause(WRITE_RETRY_DELAYS[attempt])
    raise AktarError(str(error) or "%s could not be written" % relative)


def update_record(cfg, writer, record, mutate):
    """Re-read the record, apply `mutate(meta)`, write it back; retried with backoff on a conflict or a
    failed write (a write that landed despite an error counts as done)."""
    relative = record.path.relative_to(cfg["vault_path"]).as_posix()
    error = None
    for attempt in range(len(UPDATE_RETRY_DELAYS) + 1):
        if attempt:
            pause(UPDATE_RETRY_DELAYS[attempt - 1])
        raw = record.path.read_bytes()
        meta = split_frontmatter(raw.decode("utf-8", "replace"))
        if not is_record(meta):
            raise AktarError("record %s is no longer readable" % relative)
        meta = nfc(meta)
        mutate(meta)
        meta["updated"] = now().strftime("%Y-%m-%d")
        text = render(meta)
        try:
            writer.write(relative, text, raw)
            record.meta = meta
            return relative
        except (Conflict, AktarError, OSError) as exc:
            error = exc
            if written(record.path, text):
                record.meta = meta
                return relative
    raise AktarError("record %s could not be updated (%s)" % (
        relative, str(error) or "it kept changing while it was written"))


def actor(cfg, account=None, at=None):
    entry = {"device": cfg["device"]}
    if at is not None:
        entry["at"] = stamp(at)
    account = clean_text(account or "", 80)
    if account:
        entry["account"] = account
    session = os.environ.get("CLAUDE_CODE_SESSION_ID")
    if session:
        entry["session"] = clean_text(session, 80)
    return entry


# ---------------------------------------------------------------- vault git

def git(vault, *args, timeout=GIT_TIMEOUT):
    env = dict(os.environ, GIT_TERMINAL_PROMPT="0")
    try:
        done = subprocess.run(["git", "-C", str(vault)] + list(args), stdin=subprocess.DEVNULL,
                              stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=timeout, env=env)
    except (OSError, subprocess.SubprocessError) as exc:
        return None, "", str(exc)
    return done.returncode, done.stdout.decode("utf-8", "replace"), done.stderr.decode("utf-8", "replace")


def is_git_repo(vault):
    code, out, _ = git(vault, "rev-parse", "--is-inside-work-tree", timeout=15)
    return code == 0 and out.strip() == "true"


def git_dir(vault):
    code, out, _ = git(vault, "rev-parse", "--absolute-git-dir", timeout=15)
    return Path(out.strip()) if code == 0 and out.strip() else None


def git_busy(vault):
    """Why git in the vault must not be touched now (another git process, a rebase or a merge), else None."""
    folder = git_dir(vault)
    if folder is None:
        return "cannot find the vault's .git folder"
    return busy_reason(folder)


def busy_reason(folder):
    """git_busy for a known .git folder."""
    for name, why in (("index.lock", "another git process is running (index.lock)"),
                      ("rebase-merge", "a rebase is in progress"), ("rebase-apply", "a rebase is in progress"),
                      ("MERGE_HEAD", "a merge is in progress"), ("CHERRY_PICK_HEAD", "a cherry-pick is in progress"),
                      ("REVERT_HEAD", "a revert is in progress")):
        if (folder / name).exists():
            return why
    return None


def update_vault(vault):
    """Fast-forward the vault to its remote: `git fetch` + `git merge --ff-only @{u}`. None when up to date,
    else why not (a short phrase that reads after "because").

    Never rebases, stashes or resets. Skipped with a warning while another git operation runs or without an
    upstream; when the fast-forward is refused (local edits to files the remote changed, or local commits not
    pushed yet) nothing is touched and aktar goes on with the local copy."""
    if not is_git_repo(vault):
        warn("the vault at %s is not a git repository; using the local copy" % vault)
        return "the vault is not a git repository"
    busy = git_busy(vault)
    if busy:
        warn("not updating the vault: %s; using the local copy (newer records may not be visible yet)" % busy)
        return busy
    code, upstream, _ = git(vault, "rev-parse", "--abbrev-ref", "--symbolic-full-name", "@{u}", timeout=15)
    if code != 0 or not upstream.strip():
        warn("the vault's branch has no upstream; using the local copy")
        return "the vault's branch has no upstream"
    code, _, err = git(vault, "fetch", "-q")
    if code != 0:
        warn("git fetch in the vault failed (offline?): %s; using the local copy (newer records may not be "
             "visible yet)" % first_line(err))
        return "git fetch failed (%s)" % first_line(err, 160)
    code, out, _ = git(vault, "rev-list", "--count", "HEAD..@{u}", timeout=15)
    if code == 0 and out.strip() == "0":
        return None
    code, _, err = git(vault, "merge", "--ff-only", "-q", "@{u}")
    if code != 0:
        warn("could not fast-forward the vault (%s); it was left untouched, continuing with the local copy: "
             "newer records may not be visible yet, and the vault's background sync will reconcile it"
             % first_line(err))
        code, out, _ = git(vault, "rev-list", "--count", "@{u}..HEAD", timeout=15)
        ahead = int(out.strip()) if code == 0 and out.strip().isdigit() else 0
        if ahead:
            return ("it has %d local commit(s) that are not on the remote yet (the histories diverged), so git "
                    "refused to fast-forward it" % ahead)
        return ("local edits in the vault clash with the remote's changes, so git refused to fast-forward it (%s)"
                % first_line(err, 160))
    return None


def pull_vault(vault):
    """Before reading records: fast-forward the vault when possible; else the local copy is used.
    None when up to date, else why not (see update_vault)."""
    return update_vault(vault)


# ---------------------------------------------------------------- the vault's upstream, read without merging

def quiet_git_env():
    """Environment for git that must never ask anything, in a terminal or in a window: no terminal prompt,
    no askpass program (GIT_ASKPASS and SSH_ASKPASS empty, SSH_ASKPASS_REQUIRE=never, no DISPLAY; Git for
    Windows fills in SSH_ASKPASS only when it is unset), Git Credential Manager non-interactive
    (GCM_INTERACTIVE=never; QUIET_GIT_CONFIG adds credential.interactive=never), and no optional index
    refresh (GIT_OPTIONAL_LOCKS=0)."""
    env = dict(os.environ)
    env.pop("DISPLAY", None)
    env.update(GIT_TERMINAL_PROMPT="0", GIT_ASKPASS="", SSH_ASKPASS="", SSH_ASKPASS_REQUIRE="never",
               GCM_INTERACTIVE="never", GIT_OPTIONAL_LOCKS="0")
    return env


# The notice's fetch: no credential dialog, no hooks (reference-transaction), no gc, maintenance or
# commit-graph work, and an HTTP transfer that stalls for 30 s gives up on its own.
QUIET_GIT_CONFIG = ("-c", "credential.interactive=never", "-c", "core.hooksPath=" + os.devnull,
                    "-c", "gc.auto=0", "-c", "maintenance.auto=false", "-c", "fetch.writeCommitGraph=false",
                    "-c", "http.lowSpeedLimit=1000", "-c", "http.lowSpeedTime=30")


_DIRECT_GIT = []


def direct_git():
    """The git program for git_bytes. On Windows, Git for Windows' cmd\\git.exe is a launcher that starts
    mingw64\\bin\\git.exe: killing the launcher leaves the real git running with our pipe open, so the real
    one is used when it is there (read-only commands need nothing the launcher sets up)."""
    if not _DIRECT_GIT:
        chosen = "git"
        if os.name == "nt":
            found = shutil.which("git")
            if found and Path(found).parent.name.lower() == "cmd":
                for sub in ("mingw64", "clangarm64", "mingw32"):
                    candidate = Path(found).parent.parent / sub / "bin" / "git.exe"
                    if candidate.is_file():
                        chosen = str(candidate)
                        break
        _DIRECT_GIT.append(chosen)
    return _DIRECT_GIT[0]


def git_bytes(vault, args, deadline=None, data=None, timeout=GIT_TIMEOUT):
    """(exit code, stdout bytes) of a read-only git command, bounded by `deadline` (time.monotonic()) or
    `timeout`; (None, b"") when it cannot run or runs out of time. A command that runs out of time is killed
    and not waited for (a pipe handed on to a child of its own could keep that wait going)."""
    if deadline is not None:
        timeout = deadline - time.monotonic()
        if timeout <= 0.02:
            return None, b""
    extra = {"creationflags": subprocess.CREATE_NO_WINDOW} if os.name == "nt" else {}
    try:
        process = subprocess.Popen([direct_git(), "-C", str(vault)] + list(args),
                                   stdin=subprocess.DEVNULL if data is None else subprocess.PIPE,
                                   stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, env=quiet_git_env(), **extra)
    except (OSError, ValueError, subprocess.SubprocessError):
        return None, b""
    try:
        out, _ = process.communicate(data, timeout=timeout)
    except (OSError, subprocess.SubprocessError):
        try:
            process.kill()
        except OSError:
            pass
        return None, b""
    return process.returncode, out


def tree_records(vault, ref, base, root, months=None, limit=None, max_bytes=RECORD_MAX_BYTES, deadline=None):
    """[(sort key, Record)] for the record notes in commit `ref` under the repository path `base` (the
    records folder), read with `git ls-tree` + `git cat-file --batch`: the working tree, the index and HEAD
    are not involved. The same notes record_paths would pick; Record.path is where the note sits in the
    working tree (`root` is the local records folder), whether it is there or not."""
    code, out = git_bytes(vault, ["--literal-pathspecs", "ls-tree", "-r", "-l", "-z", "--full-tree", ref, "--", base],
                          deadline)
    if code != 0:
        return []
    folders, loose = {}, []
    for item in out.split(b"\0"):
        head, sep, raw_path = item.partition(b"\t")
        fields = head.split()
        if not sep or len(fields) != 4 or fields[1] != b"blob" or not fields[3].isdigit():
            continue
        path = nfc(raw_path.decode("utf-8", "replace"))
        if not path.startswith(base + "/"):
            continue
        parts = path[len(base) + 1:].split("/")
        if any(part.startswith(".") for part in parts) or not parts[-1].lower().endswith(".md"):
            continue
        entry = (parts[-1], fields[2].decode("ascii", "replace"), int(fields[3]))
        if len(parts) == 2:
            folders.setdefault(parts[0], []).append(entry)
        elif len(parts) == 1 and not months:
            loose.append(entry)
    chosen = []
    names = sorted(folders, reverse=True)
    for month in names[:months] if months else names:
        chosen.extend((month, entry) for entry in sorted(folders[month], reverse=True))
        if limit and len(chosen) >= limit:
            break
    chosen.extend(("", entry) for entry in sorted(loose, reverse=True))
    chosen = [item for item in (chosen[:limit] if limit else chosen) if item[1][2] <= max_bytes]
    if not chosen:
        return []
    code, out = git_bytes(vault, ["cat-file", "--batch"], deadline,
                          data="".join(entry[1] + "\n" for _, entry in chosen).encode("ascii"))
    if code != 0:
        return []
    found, pos = [], 0
    for month, (name, _, _) in chosen:
        end = out.find(b"\n", pos)
        if end < 0:
            break
        header = out[pos:end].split()
        if len(header) != 3 or header[1] != b"blob" or not header[2].isdigit():
            pos = end + 1  # "<oid> missing"
            continue
        size = int(header[2])
        raw, pos = out[end + 1:end + 1 + size], end + 1 + size + 1
        meta = parse_record(raw)
        if meta is not None:
            found.append(((month, name), Record((root / month / name) if month else (root / name), meta)))
    return found


def upstream_records(cfg, months=None, limit=None, max_bytes=RECORD_MAX_BYTES, deadline=None, ref="@{u}"):
    """tree_records of the vault's upstream branch as last fetched (`ref`), else []."""
    vault = cfg["vault_path"]
    code, out = git_bytes(vault, ["rev-parse", "--show-prefix"], deadline)
    if code != 0:
        return []
    prefix = out.decode("utf-8", "replace").strip()
    return tree_records(vault, ref, prefix + cfg["records_dir"], records_root(cfg), months, limit, max_bytes,
                        deadline)


def fresh(path, now_s):
    """True when `path` was modified less than NOTICE_FETCH_FRESH_S ago."""
    try:
        age = now_s - path.stat().st_mtime
    except OSError:
        return False
    return -5 <= age < NOTICE_FETCH_FRESH_S


def git_version(deadline):
    """(major, minor) of git, else None."""
    code, out = git_bytes(".", ["--version"], deadline)
    match = re.search(r"(\d+)\.(\d+)", out.decode("ascii", "replace")) if code == 0 else None
    return (int(match.group(1)), int(match.group(2))) if match else None


def pid_alive(pid):
    """True while process `pid` runs. Windows: OpenProcess + GetExitCodeProcess (os.kill would terminate it).
    POSIX: reaps it first when it is a child of this process, then signal 0."""
    if os.name == "nt":
        import ctypes
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.OpenProcess.restype = ctypes.c_void_p
        kernel32.OpenProcess.argtypes = (ctypes.c_ulong, ctypes.c_int, ctypes.c_ulong)
        kernel32.GetExitCodeProcess.argtypes = (ctypes.c_void_p, ctypes.POINTER(ctypes.c_ulong))
        kernel32.CloseHandle.argtypes = (ctypes.c_void_p,)
        handle = kernel32.OpenProcess(0x1000, False, pid)  # PROCESS_QUERY_LIMITED_INFORMATION
        if not handle:
            return ctypes.get_last_error() == 5  # access denied: it exists
        try:
            code = ctypes.c_ulong()
            return bool(kernel32.GetExitCodeProcess(handle, ctypes.byref(code))) and code.value == 259  # STILL_ACTIVE
        finally:
            kernel32.CloseHandle(handle)
    try:
        done, _ = os.waitpid(pid, os.WNOHANG)
        return done == 0
    except ChildProcessError:
        pass  # not ours
    except OSError:
        return False
    try:
        os.kill(pid, 0)
    except PermissionError:
        return True
    except OSError:
        return False
    return True


def fetch_running(stamp_file, now_s):
    """True while the fetch the notice left running (its pid is in the stamp) is alive, for at most
    NOTICE_FETCH_PID_S after it started (an older pid may belong to another process by now)."""
    try:
        age = now_s - stamp_file.stat().st_mtime
        pid = json.loads(stamp_file.read_text(encoding="utf-8")).get("pid")
    except (OSError, ValueError, AttributeError):
        return False
    if not isinstance(pid, int) or isinstance(pid, bool) or pid <= 0 or not -5 <= age < NOTICE_FETCH_PID_S:
        return False
    try:
        return pid_alive(pid)
    except Exception:
        return False


def start_detached(argv, cwd, env):
    """Start `argv` sharing no stdin/stdout/stderr with this process and outside its terminal session, so it
    can outlive this process (and the hook that runs it) and never reads from a terminal. POSIX: a new
    session (no controlling terminal, so ssh cannot ask for a passphrase). Windows: a new process group with
    a hidden console of its own, outside the caller's job object when the job allows breaking away."""
    kwargs = dict(stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, cwd=cwd, env=env,
                  close_fds=True)
    if os.name == "nt":
        flags = subprocess.CREATE_NEW_PROCESS_GROUP | subprocess.CREATE_NO_WINDOW
        try:
            return subprocess.Popen(argv, creationflags=flags | subprocess.CREATE_BREAKAWAY_FROM_JOB, **kwargs)
        except OSError:  # the job does not allow breaking away: the fetch still runs, inside it
            return subprocess.Popen(argv, creationflags=flags, **kwargs)
    return subprocess.Popen(argv, start_new_session=True, **kwargs)


def write_fetch_stamp(stamp_file, pid):
    try:
        stamp_file.parent.mkdir(parents=True, exist_ok=True)
        stamp_file.write_text(json.dumps({"pid": pid, "started": stamp(now())}) + "\n", encoding="utf-8")
    except OSError:
        pass


def notice_fetch(vault, folder, budget, end):
    """A read-only `git fetch` for the session-start notice: only remote-tracking refs and objects change,
    never the working tree, the index, HEAD or FETCH_HEAD (--no-write-fetch-head: the vault's own
    `git pull` may be reading it). Waits at most `budget` seconds and never past `end` minus
    NOTICE_READ_RESERVE_S; a slower fetch is not killed mid-transfer but keeps running detached, and the
    next session sees its result. Skipped with budget 0, with git older than 2.29, while the vault is busy
    (index.lock, a rebase, merge, cherry-pick or revert), when the vault fetched (FETCH_HEAD) or the notice
    started a fetch less than NOTICE_FETCH_FRESH_S ago, and while the fetch it left running is alive.
    Returns (outcome, seconds waited); outcome: off, busy, fresh, running-before, old-git, no-time, done,
    failed, running or error."""
    if budget <= 0:
        return "off", 0.0
    if busy_reason(folder):
        return "busy", 0.0
    stamp_file = home_dir() / "notice-fetch.stamp"
    now_s = time.time()
    if fresh(folder / "FETCH_HEAD", now_s) or fresh(stamp_file, now_s):
        return "fresh", 0.0
    if fetch_running(stamp_file, now_s):
        return "running-before", 0.0
    version = git_version(end)
    if version is None or version < NOTICE_FETCH_MIN_GIT:
        return "old-git", 0.0
    env = quiet_git_env()
    if not env.get("GIT_SSH_COMMAND") and not env.get("GIT_SSH"):
        code, _ = git_bytes(vault, ["config", "--get", "core.sshCommand"], end)
        if code != 0:  # none of the user's own (or unknown): never ask for a passphrase or a host key
            env["GIT_SSH_COMMAND"] = "ssh -o BatchMode=yes"
    wait = min(budget, end - time.monotonic() - NOTICE_READ_RESERVE_S)
    if wait < 0.05:
        return "no-time", 0.0
    started = time.monotonic()
    try:
        process = start_detached(["git", "-C", str(vault)] + list(QUIET_GIT_CONFIG)
                                 + ["fetch", "--quiet", "--no-tags", "--no-recurse-submodules",
                                    "--no-write-fetch-head"], str(vault), env)
    except (OSError, ValueError, subprocess.SubprocessError):
        write_fetch_stamp(stamp_file, None)
        return "error", time.monotonic() - started
    write_fetch_stamp(stamp_file, process.pid)
    try:
        code = process.wait(timeout=wait)
    except subprocess.TimeoutExpired:
        process.returncode = -1  # left running on purpose: no "still running" warning when this object goes
        return "running", time.monotonic() - started
    return ("done" if code == 0 else "failed"), time.monotonic() - started


def notice_records(cfg, limit, deadline=None):
    """[(sort key, Record)] for the notice: the newest record notes of the working tree, then those of the
    vault's upstream branch after a short notice_fetch. All of it within NOTICE_TOTAL_S (and `deadline`, a
    time.monotonic() value, when the caller has one): at most NOTICE_BUDGET_S for the local files, the fetch
    waits at most "notice_fetch_s" and leaves NOTICE_READ_RESERVE_S for reading the upstream."""
    vault = cfg["vault_path"]
    start = time.monotonic()
    end = start + NOTICE_TOTAL_S if deadline is None else min(start + NOTICE_TOTAL_S, deadline)
    found = [((record.path.parent.name, record.path.name), record)
             for record in load_records(cfg, limit, NOTICE_MAX_BYTES, months=NOTICE_MAX_MONTHS,
                                        deadline=min(start + NOTICE_BUDGET_S, end))]
    code, out = git_bytes(vault, ["rev-parse", "--absolute-git-dir", "--show-prefix"], end)
    lines = out.decode("utf-8", "replace").split("\n") if code == 0 else []
    if len(lines) < 2 or not lines[0].strip():
        return found  # not a git repository
    folder, prefix = Path(lines[0].strip()), lines[1].strip()
    code, out = git_bytes(vault, ["rev-parse", "--symbolic-full-name", "@{u}"], end)
    upstream = out.decode("utf-8", "replace").strip() if code == 0 else ""
    if not upstream.startswith("refs/"):
        return found  # no upstream
    notice_fetch(vault, folder, cfg["notice_fetch_s"], end)
    return found + tree_records(vault, upstream, prefix + cfg["records_dir"], records_root(cfg), NOTICE_MAX_MONTHS,
                                limit, NOTICE_MAX_BYTES, end)


def pending_versions(found, device):
    """The records waiting for `device`, newest first. A transfer can be there twice (working tree and
    upstream); its status only moves forward, so it counts as waiting only when every copy says so: a
    receive here whose push failed, or one on another device not merged here yet, is not announced."""
    versions, newest = {}, {}
    for key, record in found:
        versions.setdefault(record.id, []).append(record)
        newest[record.id] = max(newest.get(record.id, key), key)
    waiting = [ident for ident, copies in versions.items() if all(copy.pending_for(device) for copy in copies)]
    return [versions[ident][0] for ident in sorted(waiting, key=lambda ident: (newest[ident], ident), reverse=True)]


def publish(vault, relatives, message):
    """Commit only `relatives` and `git push`. Failures only warn: the record stays on disk (or committed) and
    the vault's background sync takes it from there. True when pushed."""
    if not is_git_repo(vault):
        warn("the vault is not a git repository; the record was written but not committed")
        return False
    busy = git_busy(vault)
    if busy:
        warn("the record was written but not committed: %s; the vault's background sync will commit it" % busy)
        return False
    code, _, err = git(vault, "add", "--", *relatives)
    if code != 0:
        warn("git add failed in the vault: %s; the background sync will commit the record" % first_line(err))
        return False
    code, out, _ = git(vault, "status", "--porcelain", "--", *relatives)
    if code == 0 and out.strip():
        code, _, err = git(vault, "commit", "-q", "-m", message, "--", *relatives)
        if code != 0:
            warn("git commit failed in the vault: %s; the background sync will commit the record" % first_line(err))
            return False
    code, _, err = git(vault, "push", "-q")
    if code != 0:
        warn("git push failed or was rejected (offline, or the remote has newer commits): %s; the record is "
             "committed locally and the vault's background sync (every ~15 min) will push it" % first_line(err))
        return False
    return True


# ---------------------------------------------------------------- send

def target_device(cfg, value):
    if not value or fold(value) == ANY:
        return ANY
    value = nfc(value).strip()
    if not DEVICE_RE.fullmatch(value):
        raise AktarError("--to %r is not a device name" % value)
    if fold(value) == fold(cfg["device"]):
        raise AktarError("--to %s is this device" % value)
    known = cfg["devices"]
    if known and fold(value) not in {fold(name) for name in known}:
        raise AktarError("unknown device %r; known devices: %s (\"devices\" in %s)"
                         % (value, ", ".join(known), config_path()))
    return value


def cmd_send(args):
    cfg = require_config()
    to = target_device(cfg, args.to)
    paths = [Path(raw).expanduser() for raw in args.paths]
    for path in paths:
        if not path.exists():
            raise AktarError("not found: %s" % path)
    hits = [hit for path in paths for hit in sensitive_hits(path)]
    if hits and not args.allow_sensitive:
        print("aktar: refused: these look like secrets and are never sent by default:", file=sys.stderr)
        for path, reason in hits[:20]:
            print("  %s  (%s)" % (path, reason), file=sys.stderr)
        if len(hits) > 20:
            print("  ... and %d more" % (len(hits) - 20), file=sys.stderr)
        print("Remove them (or send without them). Only if the user explicitly confirms the file holds no secret, "
              "rerun with --allow-sensitive.", file=sys.stderr)
        return EXIT_REFUSED
    rclone = Rclone(cfg).require()
    writer = Writer(cfg)
    pull_vault(cfg["vault_path"])
    at = now()
    utc = at.astimezone(timezone.utc)
    transfer_id = "%s-%s" % (utc.strftime("%Y%m%d-%H%M%S"), uuid.uuid4().hex[:4])
    month = utc.strftime("%Y-%m")
    files, uploaded = [], []
    with tempfile.TemporaryDirectory(prefix="aktar-") as scratch:
        items, used = [], set()
        for index, path in enumerate(paths):
            if path.is_dir():
                local = zip_folder(path, Path(scratch) / str(index))
                items.append((local, unique_name(nfc(local.name), used), path.resolve().name + "/"))
            else:
                items.append((path, unique_name(nfc(path.name), used), None))
        try:
            for local, name, zipped in items:
                size, md5 = local.stat().st_size, md5_file(local)
                drive_path = "/".join(part for part in (rclone.root, month, "%s_%s" % (transfer_id, name)) if part)
                print("aktar: uploading %s (%s) ..." % (name, size_text(size)), flush=True)
                rclone.upload(local, drive_path)
                uploaded.append(drive_path)
                info = verified_stat(rclone, drive_path, md5)
                if info is None:
                    raise AktarError("%s is not on the remote after the upload" % rclone.target(drive_path))
                reported = remote_md5(info)
                if not reported:
                    raise AktarError("the remote reported no MD5 for %s, so the upload cannot be verified"
                                     % rclone.target(drive_path))
                if reported != md5:
                    raise AktarError("MD5 mismatch for %s: local %s, remote %s" % (name, md5, reported))
                entry = {"name": name, "size": size, "md5": md5, "drive_path": drive_path}
                if isinstance(info.get("ID"), str) and info["ID"]:
                    entry["drive_id"] = info["ID"]
                if zipped:
                    entry["zipped_from"] = zipped
                files.append(entry)
        except BaseException:
            discard_uploads(rclone, uploaded)
            raise
    names = [entry["name"] for entry in files]
    title = "Aktarım: %s%s" % (names[0], " +%d" % (len(names) - 1) if len(names) > 1 else "")
    meta = {"kind": "note", "type": RECORD_TYPE, "title": title, "transfer_id": transfer_id, "status": STATUS_PENDING,
            "sender": actor(cfg, args.account), "to": to}
    project = clean_text(args.project or "", 100)
    note = clean_text(args.note or "", NOTE_CHARS)
    if project:
        meta["project"] = project
    if note:
        meta["note"] = note
    meta.update(files=files, created=stamp(at), visibility="internal", updated=at.strftime("%Y-%m-%d"))
    name_slug = slug(names[0])
    relative = "%s/%s/%s%s.md" % (cfg["records_dir"], month, transfer_id, "_" + name_slug if name_slug else "")
    try:
        create_record(cfg, writer, relative, render(meta))
    except RecordUncertain as exc:
        raise AktarError("%s. The upload was kept on Drive (%s); check the record before sending again"
                         % (exc, ", ".join(rclone.target(path) for path in uploaded)))
    except (AktarError, OSError) as exc:
        discard_uploads(rclone, uploaded)
        raise AktarError("could not write the vault record %s (%s); the upload was moved to the Drive trash"
                         % (relative, exc))
    print("aktar: sent %s to %s: %d file(s), MD5 verified on the remote" % (
        transfer_id, "any other device" if to == ANY else to, len(files)))
    for entry in files:
        print("  %s  %s  md5 %s  -> %s" % (entry["name"], size_text(entry["size"]), entry["md5"],
                                          rclone.target(entry["drive_path"])))
    pushed = publish(cfg["vault_path"], [relative], "aktar: %s gönderildi (%s)" % (transfer_id, cfg["device"]))
    print("  record: %s (%s)" % (relative, "committed and pushed" if pushed else "written; see the warning above"))
    print("On the other device: %s receive %s" % (CMD, transfer_id))
    return EXIT_OK


def verified_stat(rclone, drive_path, md5):
    """rclone.stat, asked again after a short delay while the file is missing or its MD5 is missing or
    different: a Drive listing can lag right after an upload."""
    info = None
    for attempt in range(len(STAT_RETRY_DELAYS) + 1):
        if attempt:
            pause(STAT_RETRY_DELAYS[attempt - 1])
        info = rclone.stat(drive_path)
        if info is not None and remote_md5(info) == md5:
            return info
    return info


def discard_uploads(rclone, uploaded):
    for drive_path in uploaded:
        try:
            rclone.delete(drive_path)
        except Exception as exc:  # best effort: report and go on
            warn("could not remove the unverified upload %s: %s" % (rclone.target(drive_path), exc))


# ---------------------------------------------------------------- list

def record_summary(cfg, record):
    received = record.meta.get("received") if isinstance(record.meta.get("received"), dict) else None
    return {"id": record.id, "status": record.status, "sender": record.sender, "to": record.to,
            "project": record.meta.get("project") or "", "note": record.meta.get("note") or "",
            "files": [{"name": entry.get("name"), "size": entry.get("size")} for entry in record.files],
            "created": record.meta.get("created") or "", "received": received,
            "record": record.path.relative_to(cfg["vault_path"]).as_posix()}


def describe(record):
    files = record.files
    names = ", ".join(str(entry.get("name", "?")) for entry in files[:3]) + (
        " +%d" % (len(files) - 3) if len(files) > 3 else "")
    total = sum(entry.get("size") for entry in files if isinstance(entry.get("size"), int))
    parts = ["%s  [%s]  %s -> %s  %s (%s)" % (record.id, record.status or "?", record.sender or "?", record.to,
                                              names, size_text(total))]
    if record.meta.get("project"):
        parts.append("project %s" % clean_text(record.meta["project"], 60))
    if record.meta.get("note"):
        parts.append('"%s"' % clean_text(record.meta["note"], 120))
    return "  ".join(parts)


def cmd_list(args):
    cfg = require_config()
    if not args.no_pull:
        pull_vault(cfg["vault_path"])
    records = load_records(cfg)
    rows = records if args.all else [record for record in records if record.pending_for(cfg["device"])]
    if args.json:
        print(json.dumps([record_summary(cfg, record) for record in rows], ensure_ascii=False, indent=2))
        return EXIT_OK
    if not rows:
        print("aktar: %s." % ("no transfers recorded in the vault" if args.all
                              else "nothing is waiting for %s" % cfg["device"]))
        return EXIT_OK
    print("aktar: %s:" % ("%d transfer(s) in the vault" % len(rows) if args.all
                          else "%d transfer(s) waiting for %s" % (len(rows), cfg["device"])))
    for record in rows:
        print("  " + describe(record))
    if not args.all:
        print("Receive: %s receive <id>   (or: receive all)" % CMD)
    return EXIT_OK


# ---------------------------------------------------------------- receive

def download_transfer(rclone, record, dest, overwrite):
    """Download every file of `record` to temporary names, verify all MD5s, then move them into `dest`."""
    files = record.files
    if not files:
        raise AktarError("transfer %s lists no files" % record.id)
    parts, verified = [], []
    try:
        for index, entry in enumerate(files):
            drive_path, name = entry.get("drive_path"), entry.get("name")
            if not isinstance(drive_path, str) or not drive_path or not isinstance(name, str) or not name:
                raise AktarError("transfer %s has a file entry without name or drive_path" % record.id)
            part = dest / (".aktar-%s-%d.part" % (record.id, index))
            parts.append(part)
            if part.exists():
                part.unlink()
            print("aktar: downloading %s (%s) ..." % (name, size_text(entry.get("size"))), flush=True)
            rclone.download(drive_path, part)
            if not part.is_file():
                raise AktarError("the download of %s produced no file" % name)
            expected = entry.get("md5")
            got = md5_file(part)
            if isinstance(expected, str) and expected:
                if got != expected.lower():
                    raise AktarError("MD5 mismatch for %s: expected %s, got %s; nothing was saved"
                                     % (name, expected.lower(), got))
            else:
                warn("transfer %s has no MD5 for %s; not verified" % (record.id, name))
            verified.append((part, entry))
        placed, reserved = [], set()
        for part, entry in verified:
            name = safe_local_name(entry["name"])
            target = dest / name
            if target.exists() and (not overwrite or target.is_dir()) or fold(name) in reserved:
                target = free_path(dest, name, reserved)
            reserved.add(fold(target.name))
            os.replace(str(part), str(target))
            placed.append(target)
        return placed
    finally:
        for part in parts:
            try:
                if part.exists():
                    part.unlink()
            except OSError:
                pass


def cmd_receive(args):
    cfg = require_config()
    rclone = Rclone(cfg).require()
    writer = Writer(cfg)
    vault = cfg["vault_path"]
    behind = pull_vault(vault)
    records = load_records(cfg)
    # A vault that could not be brought up to date: what its upstream already has (as last fetched) explains
    # a transfer that is missing here, or one already received elsewhere. Records are only ever written
    # where they exist in the working tree.
    remote = {record.id: record for _, record in upstream_records(cfg)} if behind else {}
    lag = "this vault copy is behind its remote, because %s" % behind
    failures = 0
    if args.ident.strip().lower() == "all":
        chosen = [record for record in records if record.pending_for(cfg["device"])]
        local = {record.id for record in records}
        missing = sorted((ident for ident, record in remote.items()
                          if ident not in local and record.pending_for(cfg["device"])), reverse=True)
        if missing:
            print("aktar: error: %d more transfer(s) for %s are on the vault's remote but not in the vault yet (%s): "
                  "%s. Bring the vault up to date (its background sync, or fix that and `git pull`), then run "
                  "receive again." % (len(missing), cfg["device"], ", ".join(missing), lag), file=sys.stderr)
            failures += 1
        if not chosen:
            if not missing:
                print("aktar: nothing is waiting for %s." % cfg["device"])
            return EXIT_ERROR if failures else EXIT_OK
    else:
        try:
            chosen = [find_record(records, args.ident)]
        except AktarError:
            ident = args.ident.strip()
            here = any(record.id == ident or (len(ident) >= 6 and record.id.startswith(ident)) for record in records)
            upstream = None
            if remote and not here:  # only when nothing here matches (an ambiguous prefix is its own error)
                try:
                    upstream = find_record(list(remote.values()), ident)
                except AktarError:
                    upstream = None
            if upstream is None:
                raise
            raise AktarError("transfer %s is on the vault's remote but not in the vault yet: %s. Bring the vault "
                             "up to date (its background sync, or fix that and `git pull`), then run receive again"
                             % (upstream.id, lag))
    dest = absolute(args.dest) if args.dest else cfg["receive_path"]
    dest.mkdir(parents=True, exist_ok=True)
    changed = []
    for record in chosen:
        received = record.meta.get("received") if isinstance(record.meta.get("received"), dict) else {}
        ahead = remote.get(record.id)
        if ahead is not None and record.status_is(STATUS_PENDING) and not ahead.status_is(STATUS_PENDING):
            print("aktar: error: %s is already %s on the vault's remote; %s. Not downloaded and the record was "
                  "left as it is: bring the vault up to date first." % (record.id, ahead.status or "?", lag),
                  file=sys.stderr)
            failures += 1
            continue
        if record.status_is(STATUS_DELETED):
            print("aktar: %s was already removed from Drive (status %s); nothing to download." % (record.id, record.status))
            failures += 1
            continue
        if record.status_is(STATUS_RECEIVED) and not args.again:
            print("aktar: %s was already received by %s at %s (%s); skipped. Use --again to download it again." % (
                record.id, received.get("device") or "?", human(parse_stamp(received.get("at"))),
                ", ".join(p for p in received.get("paths") or [] if isinstance(p, str)) or "-"))
            continue
        if not (record.status_is(STATUS_PENDING) or record.status_is(STATUS_RECEIVED)):
            print("aktar: %s has an unknown status %r; skipped." % (record.id, record.status))
            failures += 1
            continue
        if fold(record.to) not in (ANY, fold(cfg["device"])):
            warn("%s is addressed to %s; receiving it on %s anyway" % (record.id, record.to, cfg["device"]))
        try:
            placed = download_transfer(rclone, record, dest, args.overwrite)
        except AktarError as exc:
            print("aktar: error: %s: %s" % (record.id, exc), file=sys.stderr)
            failures += 1
            continue
        at = now()

        def mark(meta, placed=placed, at=at):
            meta["status"] = STATUS_RECEIVED
            meta["received"] = dict(actor(cfg, args.account, at), paths=[str(path) for path in placed])

        print("aktar: received %s from %s, MD5 verified:" % (record.id, record.sender or "?"))
        for path in placed:
            print("  " + str(path))
        try:
            changed.append(update_record(cfg, writer, record, mark))
        except (AktarError, OSError) as exc:
            print("aktar: error: %s: the files are saved, but the record could not be marked received: %s"
                  % (record.id, exc), file=sys.stderr)
            failures += 1
        if any(entry.get("zipped_from") for entry in record.files):
            print("  (a folder was sent as a .zip; unzip it where the user wants it)")
    if changed:
        pushed = publish(vault, changed, "aktar: %s alındı (%s)" % (", ".join(r.split("/")[-1][:20] for r in changed),
                                                                    cfg["device"]))
        print("aktar: record(s) %s" % ("updated, committed and pushed" if pushed else "updated; see the warning above"))
    return EXIT_ERROR if failures else EXIT_OK


# ---------------------------------------------------------------- cleanup

def own_drive_path(rclone, record, drive_path):
    """True for <drive_root>/<YYYY-MM>/<transfer id>_<name>: the only shape cleanup ever deletes."""
    if not isinstance(drive_path, str) or not drive_path or "\\" in drive_path:
        return False
    parts = drive_path.split("/")
    if any(part in ("", ".", "..") for part in parts):
        return False
    root = [part for part in rclone.root.split("/") if part]
    if parts[:len(root)] != root or len(parts) != len(root) + 2:
        return False
    month, name = parts[len(root)], parts[-1]
    return re.fullmatch(r"\d{4}-\d{2}", month) is not None and name.startswith(record.id + "_") and \
        len(name) > len(record.id) + 1

def cmd_cleanup(args):
    if args.days < 0:
        raise AktarError("--days must be 0 or more")
    cfg = require_config()
    vault = cfg["vault_path"]
    pull_vault(vault)
    cutoff = now() - timedelta(days=args.days)
    candidates = []
    for record in load_records(cfg):
        if not record.status_is(STATUS_RECEIVED):
            continue
        received = record.meta.get("received") if isinstance(record.meta.get("received"), dict) else {}
        when = parse_stamp(received.get("at")) or parse_stamp(record.meta.get("created"))
        if when is not None and when <= cutoff:
            candidates.append((record, when))
    if not candidates:
        print("aktar: nothing to clean up (no transfer was received more than %d day(s) ago)." % args.days)
        return EXIT_OK
    count = sum(len(record.files) for record, _ in candidates)
    print("aktar: %d transfer(s), %d Drive file(s) received more than %d day(s) ago:" % (len(candidates), count, args.days))
    for record, when in candidates:
        print("  %s  received %s  %s" % (record.id, human(when), ", ".join(
            "%s (%s)" % (entry.get("name", "?"), size_text(entry.get("size"))) for entry in record.files)))
    if not args.yes:
        print("Dry run: nothing deleted. With the user's OK, `%s cleanup --days %d --yes` moves these files to the "
              "Drive trash and marks the records deleted." % (CMD, args.days))
        return EXIT_OK
    rclone = Rclone(cfg).require()
    writer = Writer(cfg)
    changed, failures = [], 0
    for record, _ in candidates:
        done = True
        foreign = [entry.get("drive_path") for entry in record.files
                   if not own_drive_path(rclone, record, entry.get("drive_path"))]
        if foreign:
            print("aktar: error: %s: refusing to delete %s: not a file this transfer uploaded (it must be "
                  "<drive_root>/<YYYY-MM>/%s_<name>)" % (record.id, ", ".join(map(str, foreign)), record.id),
                  file=sys.stderr)
            failures += 1
            continue
        for entry in record.files:
            drive_path = entry.get("drive_path")
            try:
                rclone.delete(drive_path)
            except AktarError as exc:
                try:
                    gone = rclone.stat(drive_path) is None
                except AktarError:
                    gone = False
                if not gone:
                    print("aktar: error: %s: %s" % (record.id, exc), file=sys.stderr)
                    done = False
                    break
        if not done:
            failures += 1
            continue
        at = now()

        def mark(meta, at=at):
            meta["status"] = STATUS_DELETED
            meta["deleted"] = actor(cfg, None, at)

        try:
            changed.append(update_record(cfg, writer, record, mark))
        except (AktarError, OSError) as exc:
            print("aktar: error: %s: the Drive files are in the trash, but the record could not be marked "
                  "deleted: %s" % (record.id, exc), file=sys.stderr)
            failures += 1
            continue
        print("aktar: %s moved to the Drive trash; record marked %s." % (record.id, STATUS_DELETED))
    if changed:
        pushed = publish(vault, changed, "aktar: %d aktarım Drive'dan silindi (%s)" % (len(changed), cfg["device"]))
        print("aktar: record(s) %s" % ("committed and pushed" if pushed else "updated; see the warning above"))
    return EXIT_ERROR if failures else EXIT_OK


# ---------------------------------------------------------------- doctor and init

def cmd_doctor(_args):
    problems_found = 0

    def ok(text):
        print("  OK   " + text)

    def bad(text):
        nonlocal problems_found
        problems_found += 1
        print("  !!   " + text)

    def info(text):
        print("  --   " + text)

    def caution(text):
        print("  WARN " + text)

    print("aktar doctor")
    cfg, problems = load_config()
    if not cfg["exists"]:
        bad("config: %s does not exist -> run `%s init --device <name>` (e.g. pc or mac)" % (config_path(), CMD))
    elif problems:
        bad("config: " + "; ".join(problems) + " -> fix %s" % config_path())
    else:
        ok("config: %s" % config_path())
    if cfg["device"]:
        ok("device name: %s%s" % (cfg["device"], ("; known devices: " + ", ".join(cfg["devices"]))
                                  if cfg["devices"] else ""))
    else:
        bad("no device name -> `%s init --device <name>` (each device needs its own name)" % CMD)
    rclone = Rclone(cfg)
    if not rclone.base:
        bad("rclone not found -> " + INSTALL_HINT % config_path())
    else:
        try:
            code, out, err = rclone.run(["version"], timeout=30)
            version = (out.strip().splitlines() or ["?"])[0]
            if code == 0:
                ok("rclone: %s (%s)" % (" ".join(rclone.base), version))
            else:
                bad("rclone at %s does not run: %s" % (" ".join(rclone.base), tail(err)))
                rclone.base = None
        except AktarError as exc:
            bad(str(exc))
            rclone.base = None
    if rclone.base:
        try:
            code, out, err = rclone.run(["listremotes"], timeout=30)
            remotes = [line.strip().rstrip(":") for line in out.splitlines() if line.strip()]
            if code != 0:
                bad("rclone listremotes failed: %s" % tail(err))
            elif rclone.remote not in remotes:
                bad('remote "%s:" is not configured (found: %s) -> with your own Google OAuth client (the same '
                    'client ID on every device; see the skill\'s setup): `rclone config create %s drive client_id=<id> client_secret=<secret> scope=drive.file`, '
                    'or set "remote" in %s%s'
                    % (rclone.remote, ", ".join(r + ":" for r in remotes) or "none", rclone.remote, config_path(),
                       windows_config_hint().replace(" -> on Windows", ". If `rclone listremotes` in a normal "
                                                     "terminal does list it: on Windows", 1)))
            else:
                ok('remote "%s:" configured' % rclone.remote)
                settings = remote_settings(rclone)
                if settings is not None and not str(settings.get("client_id") or "").strip():
                    caution('remote "%s:" has no client_id: it uses rclone\'s shared Google client, which is being '
                            'retired during 2026 -> create your own OAuth client (same ID on every device), then '
                            '`rclone config update %s client_id=<id> client_secret=<secret>` and '
                            '`rclone config reconnect %s:`; under drive.file older uploads become invisible, so '
                            'start with an empty drive_root' % (rclone.remote, rclone.remote, rclone.remote))
                folder = rclone.target(rclone.root)
                code, out, err = rclone.run(["lsjson", "--max-depth", "1", "--no-mimetype", folder], timeout=120)
                if code == 0:
                    try:
                        entries = len(json.loads(out or "[]"))
                    except ValueError:
                        entries = "?"
                    ok("Drive root %s listable (%s entries)" % (folder, entries))
                elif code == 3:
                    code2, _, err2 = rclone.run(["lsf", "--max-depth", "1", "--dirs-only", rclone.target("")],
                                                timeout=120)
                    if code2 == 0:
                        info("Drive root %s does not exist yet; the first send creates it (with the drive.file "
                             "scope rclone only sees folders it created itself)" % folder)
                    else:
                        bad("remote %s is not listable: %s%s" % (rclone.target(""), tail(err2), token_hint(
                            rclone.remote, err2) or " -> check the login: `rclone config reconnect %s:`" % rclone.remote))
                else:
                    bad("Drive root %s is not listable: %s%s" % (folder, tail(err), token_hint(rclone.remote, err) or
                        " -> check the login: `rclone config reconnect %s:`" % rclone.remote))
        except AktarError as exc:
            bad(str(exc))
    vault = cfg["vault_path"]
    if not vault.is_dir():
        bad('vault not found at %s -> set "vault" in %s' % (vault, config_path()))
    elif not is_git_repo(vault):
        bad("vault %s is not a git repository: records would not reach the other device" % vault)
    else:
        writer = "beyin note-edit" if (vault / "beyin.py").is_file() and cfg["vault_writer"] != "direct" else "direct"
        ok("vault: %s (git; records in %s/, written with %s)" % (vault, cfg["records_dir"], writer))
        if cfg["device"]:
            pending = [r for r in load_records(cfg) if r.pending_for(cfg["device"])]
            info("%d transfer(s) waiting for %s in the local vault copy" % (len(pending), cfg["device"]))
    print("aktar: %s" % ("ready" if not problems_found else "%d problem(s); fix them in order and run doctor again"
                                                           % problems_found))
    return EXIT_OK if not problems_found else EXIT_ERROR


def cmd_init(args):
    path = config_path()
    data = {}
    if path.is_file():
        try:
            data = json.loads(path.read_text(encoding="utf-8-sig"))
        except (OSError, ValueError) as exc:
            raise AktarError("cannot read the existing %s (%s); fix or remove it first" % (path, exc))
        if not isinstance(data, dict):
            raise AktarError("%s is not a JSON object; fix or remove it first" % path)
    if args.device is not None:
        device = nfc(args.device).strip()
        if not DEVICE_RE.fullmatch(device) or fold(device) == ANY:
            raise AktarError('device name %r: use 1-32 letters, digits, ".", "_" or "-" (not "any")' % device)
        data["device"] = device
    for option, key in (("remote", "remote"), ("drive_root", "drive_root"), ("vault", "vault"),
                        ("receive_dir", "receive_dir"), ("records_dir", "records_dir")):
        value = getattr(args, option)
        if value is not None:
            if key in ("vault", "receive_dir") and not value.strip().startswith("~"):
                value = str(absolute(value))
            data[key] = value
    if args.devices is not None:
        data["devices"] = [name.strip() for name in args.devices.split(",") if name.strip()]
    if not data.get("device"):
        raise AktarError("--device is required the first time (a short name such as pc or mac)")
    atomic_write(path, json.dumps(data, ensure_ascii=False, indent=2) + "\n")
    cfg, problems = load_config()
    print("aktar: wrote %s" % path)
    for key in ("device", "devices", "remote", "drive_root", "records_dir", "receive_dir"):
        print("  %s: %s" % (key, cfg[key]))
    print("  vault: %s" % cfg["vault_path"])
    for problem in problems:
        warn(problem)
    print("Next: %s doctor" % CMD)
    return EXIT_ERROR if problems else EXIT_OK


# ---------------------------------------------------------------- session-start notice

def pending_notice(limit=NOTICE_MAX_FILES, deadline=None):
    """One short paragraph about transfers waiting for this device, else None.

    Bounded: reads the config, at most `limit` record notes of the working tree, and the same folders of
    the vault's upstream branch after a read-only `git fetch` that waits at most "notice_fetch_s" seconds;
    all within NOTICE_TOTAL_S and `deadline` (time.monotonic(); the caller's own limit) (see notice_records).
    Never touches the working tree, the index or HEAD, never prompts for credentials, never raises: the
    vault-live SessionStart hook calls it."""
    try:
        cfg, problems = load_config()
        if not cfg["exists"] or problems or not cfg["device"] or not cfg["vault_path"].is_dir():
            return None
        device = cfg["device"]
        pending = pending_versions(notice_records(cfg, limit, deadline), device)
        if not pending:
            return None
        items = []
        for number, record in enumerate(pending[:NOTICE_ITEMS], 1):
            files = record.files
            name = clean_text(str(files[0].get("name", "?")) if files else "?", 60).replace("`", "'")
            text = "%d) `%s`%s from %s" % (number, name, " (+%d)" % (len(files) - 1) if len(files) > 1 else "",
                                           clean_text(record.sender, 32) or "?")
            note = clean_text(record.meta.get("note") or "", 80).replace('"', "'")
            if note:
                text += ', note "%s"' % note
            items.append(text + ", id %s" % clean_text(record.id, 40))
        more = len(pending) - len(items)
        return ("aktar: %d file transfer(s) from another device are waiting for this device (%s): %s%s. "
                "Tell the user; to receive, use the skill `aktar`: `%s receive <id>` (or `receive all`), which pulls "
                "the vault, downloads and verifies MD5. Ask before moving a received file into a project folder."
                % (len(pending), device, "; ".join(items),
                   ("; and %d more (`%s list`)" % (more, CMD)) if more > 0 else "", CMD))
    except Exception:
        return None


def cmd_notice(_args):
    text = pending_notice()
    if text:
        print(text)
    return EXIT_OK


# ---------------------------------------------------------------- main

def build_parser():
    parser = argparse.ArgumentParser(prog="aktar", description="Send files between your devices through Google "
                                                               "Drive (rclone), recorded in the notes vault.")
    sub = parser.add_subparsers(dest="command")
    send = sub.add_parser("send", help="upload files/folders for another device")
    send.add_argument("paths", nargs="+", help="files or folders (folders are zipped)")
    send.add_argument("--to", help="target device name (default: any device except this one)")
    send.add_argument("--project", help="project name, for the record")
    send.add_argument("--note", help="one line for the receiver")
    send.add_argument("--account", help="Claude account/plan label of this session (optional)")
    send.add_argument("--allow-sensitive", action="store_true", help="send files that look like secrets anyway")
    listing = sub.add_parser("list", help="transfers waiting for this device")
    listing.add_argument("--all", action="store_true", help="every transfer in the vault, any status")
    listing.add_argument("--json", action="store_true", help="JSON output")
    listing.add_argument("--no-pull", action="store_true", help="read the local vault copy without git pull")
    receive = sub.add_parser("receive", help="download and verify a transfer")
    receive.add_argument("ident", metavar="id|all", help="transfer id (or a unique prefix of 6+ chars), or all")
    receive.add_argument("--dest", help="folder to save into (default: receive_dir from the config)")
    receive.add_argument("--again", action="store_true", help="download a transfer that was already received "
                         "(saved under a free name unless --overwrite)")
    receive.add_argument("--overwrite", action="store_true", help="replace existing files of the same name")
    receive.add_argument("--account", help="Claude account/plan label of this session (optional)")
    cleanup = sub.add_parser("cleanup", help="move old received files to the Drive trash (dry run without --yes)")
    cleanup.add_argument("--days", type=int, default=30, help="received more than N days ago (default 30)")
    cleanup.add_argument("--yes", action="store_true", help="really delete (to the Drive trash)")
    sub.add_parser("doctor", help="check rclone, remote, Drive root, vault and device name")
    init = sub.add_parser("init", help="write the local config")
    init.add_argument("--device", help="this device's name, e.g. pc or mac")
    init.add_argument("--devices", help="comma-separated names of all devices (optional, catches --to typos)")
    init.add_argument("--remote", help="rclone remote name (default gdrive)")
    init.add_argument("--drive-root", dest="drive_root", help="Drive folder for transfers (default claude-aktar)")
    init.add_argument("--vault", help="notes vault path (default: $SECOND_BRAIN_DIR or ~/second_brain)")
    init.add_argument("--receive-dir", dest="receive_dir", help="default download folder (default ~/Downloads/aktar)")
    init.add_argument("--records-dir", dest="records_dir", help="vault folder for records (default aktarim)")
    sub.add_parser("notice", help="print the session-start notice (local vault copy and its fetched upstream)")
    return parser


def main(argv=None):
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except (AttributeError, ValueError):
            pass
    parser = build_parser()
    args = parser.parse_args(argv)
    commands = {"send": cmd_send, "list": cmd_list, "receive": cmd_receive, "cleanup": cmd_cleanup,
                "doctor": cmd_doctor, "init": cmd_init, "notice": cmd_notice}
    if args.command not in commands:
        parser.print_help()
        return EXIT_USAGE
    try:
        return commands[args.command](args)
    except AktarError as exc:
        print("aktar: error: %s" % exc, file=sys.stderr)
        return EXIT_ERROR
    except OSError as exc:  # permissions, a read-only or missing folder, an unreadable file
        where = " (%s)" % exc.filename if getattr(exc, "filename", None) else ""
        print("aktar: error: %s%s" % (exc.strerror or exc, where), file=sys.stderr)
        return EXIT_ERROR
    except KeyboardInterrupt:
        print("aktar: interrupted", file=sys.stderr)
        return 130


if __name__ == "__main__":
    sys.exit(main())
