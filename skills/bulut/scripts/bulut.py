#!/usr/bin/env python3
"""bulut: a permanent file depot on the user's own Google Drive (rclone), organized by product and topic,
that coding agents drop files into and the user browses later in the Drive app.

Layout: <remote>:<root>/<Product>/<Topic>/[<batch>/]<files>. Paths on the command line are relative to the
root and "/"-separated, any depth >= 1. Every folder name is matched against what is already there
case-, diacritic- and whitespace-insensitively (Turkish I/i included) and the existing name is reused; two
matching folders (Drive allows duplicate names) are refused, never guessed.

Commands (through bulut.sh; every command takes --json):
  ls [PATH] [--depth 2]
                 the tree under the root (or root/PATH): folders first, files with size and modified time
  put <local paths...> --to PATH [--batch LABEL | --flat] [--overwrite] [--allow-sensitive]
                 upload into PATH/<YYYY-MM-DD[ LABEL]>/ (PATH itself with --flat); folders keep their
                 structure (.git/, .DS_Store, Thumbs.db, desktop.ini skipped); every file goes through aktar's
                 secret filter first (a hit refuses the whole put, exit 3); a remote file with the same MD5 is
                 skipped, a different one gets a free name "name (2).ext" unless --overwrite (replaced in
                 place; old revisions kept forever); a name another session takes meanwhile is never replaced;
                 every upload is MD5-verified (status uploaded/renamed/overwritten/skipped/failed/unverified;
                 exit 1 when any failed or is unverified)
  get PATH [--dest DIR] [--overwrite]
                 download a file or folder, verify every MD5, then move it into place (free name unless
                 --overwrite)
  link [PATH]    the Drive web link of a folder or file (the root without PATH)
  doctor         aktar, config, rclone, remote and root, with next steps

There is no delete. The only thing bulut ever removes is a file it created in the same run whose MD5 did not
match, and that goes to the Drive trash; every rclone call carries --drive-use-trash=true.
No vault records, no device names: Drive itself is the source of truth.

Reuses the sibling skill aktar (../../aktar/scripts/aktar.py, else ~/.claude/skills/aktar/scripts): rclone
discovery, MD5 checks, the secret filter, name helpers.
Config: remote and rclone come from aktar's config (~/.claude/aktar/config.json; AKTAR_HOME overrides the
folder); the optional ~/.claude/bulut/config.json (BULUT_HOME overrides the folder) wins, keys: root (default
"Claude"), remote (default "gdrive"), rclone, get_dir (default ~/Downloads/bulut).
Env for tests: BULUT_HOME, BULUT_NOW (clock, epoch seconds); aktar's AKTAR_HOME, AKTAR_RCLONE,
AKTAR_RETRY_SCALE also apply. Exit codes: 0 ok, 1 error, 2 usage, 3 refused (sensitive file).
Python 3.9+, standard library only; Windows and macOS.
"""
import argparse
from datetime import datetime, timezone
import importlib.util
import json
import os
from pathlib import Path
import shutil
import sys
import tempfile
import unicodedata

sys.dont_write_bytecode = True

CMD = "bash ~/.claude/skills/bulut/scripts/bulut.sh"
DEFAULTS = {"root": "Claude", "remote": "gdrive", "rclone": "", "get_dir": "~/Downloads/bulut"}
EXIT_OK, EXIT_ERROR, EXIT_USAGE, EXIT_REFUSED = 0, 1, 2, 3
LIST_TIMEOUT = 300
MKDIR_TIMEOUT = 120
FIND_RETRY_DELAYS = (1.0, 3.0)  # a folder just created may be missing from the next listing
VERIFY_RETRY_DELAYS = (1.0, 2.0, 4.0, 8.0)  # a Drive listing can lag (or show the old MD5) right after an upload
NAME_RETRIES = 5  # uploads under a name another session took between our listing and our upload
NO_TRANSFER = 9  # rclone exit code with --error-on-no-transfer: nothing was copied (--ignore-existing skipped it)
SAFE_FLAGS = ["--drive-use-trash=true"]  # any delete rclone does on its own (a failed hash check) goes to the trash
NO_REMOTE_COMMANDS = ("version", "listremotes", "config")
JUNK_FILES = {".ds_store", "thumbs.db", "desktop.ini"}
SKIP_DIRS = {".git"}
FOLDER_URL = "https://drive.google.com/drive/folders/%s"
FILE_URL = "https://drive.google.com/file/d/%s/view"


# ---------------------------------------------------------------- aktar

def aktar_candidates():
    """Where aktar's scripts may be: next to this skill (the resolved path first: skills are linked into
    ~/.claude/skills as symlinks or junctions), then the installed skill."""
    out = []
    here = Path(__file__)
    for parent in (here.resolve().parent, Path(os.path.abspath(str(here))).parent):
        candidate = parent.parent.parent / "aktar" / "scripts"
        if candidate not in out:
            out.append(candidate)
    installed = Path.home() / ".claude" / "skills" / "aktar" / "scripts"
    if installed not in out:
        out.append(installed)
    return out


def load_aktar():
    """(module, path, error). Loads exactly aktar.py from the first candidate folder that has it."""
    tried = []
    for folder in aktar_candidates():
        script = folder / "aktar.py"
        tried.append(str(script))
        if not script.is_file():
            continue
        try:
            spec = importlib.util.spec_from_file_location("aktar", str(script))
            module = importlib.util.module_from_spec(spec)
            sys.modules["aktar"] = module
            spec.loader.exec_module(module)
            return module, script, None
        except Exception as exc:  # report it; doctor says what to do
            sys.modules.pop("aktar", None)
            return None, script, "cannot import %s: %s" % (script, exc)
    return None, None, ("the aktar skill was not found (looked for %s). bulut uses its scripts: install the "
                        "aktar skill next to bulut (run install.sh in the skills repo)" % ", ".join(tried))


aktar, AKTAR_PATH, AKTAR_PROBLEM = load_aktar()
Error = aktar.AktarError if aktar else RuntimeError


class UsageError(Error):
    """A bad command line (exit 2)."""


class NotFound(Error):
    """A path that is not in the depot."""


# ---------------------------------------------------------------- names and paths

def key(name):
    """Comparison key for folder and file names: NFC, Turkish dotted/dotless i folded to i, case-folded,
    diacritics dropped, whitespace collapsed."""
    text = unicodedata.normalize("NFC", name or "").replace("İ", "i").replace("ı", "i")
    text = unicodedata.normalize("NFKD", text.casefold())
    text = "".join(ch for ch in text if not unicodedata.combining(ch))
    return " ".join(text.split())


def clean_segment(raw):
    return " ".join(unicodedata.normalize("NFC", raw).split())


def parse_path(raw, what="path", allow_empty=False):
    """Segments of a depot path: "/"-separated, NFC, each stripped (inner whitespace collapsed); no empty
    segment, no "." or "..", no control characters, no backslash. A leading or trailing "/" is ignored."""
    text = unicodedata.normalize("NFC", raw or "").strip()
    if "\\" in text:
        raise UsageError('%s %r: separate folders with "/", not "\\"' % (what, raw))
    text = text.strip("/").strip()
    if not text:
        if allow_empty:
            return []
        raise UsageError("%s is empty: give at least one folder, e.g. MyApp/Screenshots" % what)
    segments = []
    for part in text.split("/"):
        segment = clean_segment(part)
        if not segment:
            raise UsageError("%s %r has an empty folder name (\"//\" or a blank segment)" % (what, raw))
        if segment in (".", ".."):
            raise UsageError('%s %r: "." and ".." are not allowed' % (what, raw))
        if any(unicodedata.category(ch)[0] == "C" for ch in segment):
            raise UsageError("%s %r contains control characters" % (what, raw))
        segments.append(segment)
    return segments


def join(*parts):
    return "/".join(part for part in parts if part)


def split_name(name):
    stem, extension = os.path.splitext(name)
    return (stem, extension) if stem else (name, "")


def free_remote_name(name, items):
    used = {key(item.get("Name", "")) for item in items}
    stem, extension = split_name(name)
    number = 2
    while True:
        candidate = "%s (%d)%s" % (stem, number, extension)
        if key(candidate) not in used:
            return candidate
        number += 1


def free_local(folder, name, is_dir, reserved=()):
    stem, extension = (name, "") if is_dir else split_name(name)
    for number in range(2, 10000):
        candidate = folder / ("%s (%d)%s" % (stem, number, extension))
        if not os.path.lexists(str(candidate)) and aktar.fold(candidate.name) not in reserved:
            return candidate
    raise Error("no free name for %s in %s" % (name, folder))


def junk(name):
    return unicodedata.normalize("NFC", name).casefold() in JUNK_FILES


def now():
    raw = os.environ.get("BULUT_NOW")
    if raw:
        try:
            return datetime.fromtimestamp(float(raw), timezone.utc).astimezone()
        except (ValueError, OverflowError, OSError):
            pass
    return datetime.now().astimezone()


def item_link(item):
    ident = item.get("ID") if isinstance(item, dict) else None
    if not isinstance(ident, str) or not ident:
        return None
    return (FOLDER_URL if item.get("IsDir") else FILE_URL) % ident


# ---------------------------------------------------------------- config

def home_dir():
    custom = os.environ.get("BULUT_HOME")
    return Path(custom).expanduser() if custom else Path.home() / ".claude" / "bulut"


def config_path():
    return home_dir() / "config.json"


def read_json(path, problems):
    if not path.is_file():
        return None
    try:
        raw = json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError) as exc:
        problems.append("cannot read %s (%s)" % (path, exc))
        return None
    if not isinstance(raw, dict):
        problems.append("%s is not a JSON object" % path)
        return None
    return raw


def load_config():
    """(config, problems). Defaults < aktar's config (remote, rclone) < bulut's own config."""
    cfg = dict(DEFAULTS)
    sources = {name: "default" for name in DEFAULTS}
    problems = []
    layers = [("aktar", aktar.config_path(), ("remote", "rclone")), ("bulut", config_path(), tuple(DEFAULTS))]
    for label, path, keys in layers:
        raw = read_json(path, problems) or {}
        for name in keys:
            if name not in raw:
                continue
            value = raw[name]
            if name == "rclone":
                ok = isinstance(value, str) or (isinstance(value, list) and value
                                                and all(isinstance(item, str) for item in value))
                if not ok:
                    problems.append('%s: "rclone" must be a path or a list of command words' % path)
                    continue
            elif not isinstance(value, str):
                problems.append('%s: "%s" must be a string' % (path, name))
                continue
            else:
                value = unicodedata.normalize("NFC", value).strip()
                if not value and name != "rclone":
                    continue
            cfg[name] = value
            sources[name] = label
    cfg["remote"] = cfg["remote"].rstrip(":") or DEFAULTS["remote"]
    try:
        cfg["root"] = "/".join(parse_path(cfg["root"], "root"))
    except UsageError as exc:
        problems.append('%s: "root": %s' % (config_path(), exc))
        cfg["root"] = DEFAULTS["root"]
    cfg["get_path"] = aktar.config_dir_value(cfg["get_dir"] or DEFAULTS["get_dir"])
    cfg["sources"] = sources
    return cfg, problems


def require_config():
    cfg, problems = load_config()
    if problems:
        raise Error("config: " + "; ".join(problems))
    return cfg


# ---------------------------------------------------------------- rclone

def rclone_hint(remote, err):
    hint = aktar.token_hint(remote, err)
    if hint or not aktar.MISSING_SECTION.search(err or ""):
        return hint
    return aktar.windows_config_hint().replace("started by aktar", "started by bulut") or (
        " -> rclone, as started by bulut, has no remote \"%s:\" in its config; `rclone config file` shows which "
        "file it reads; run `%s doctor`" % (remote, CMD))


class Remote(aktar.Rclone if aktar else object):
    """aktar's rclone runner (command discovery, run, target) with the listing, folder and transfer calls
    bulut needs. Uploads and downloads have no time limit."""

    def __init__(self, cfg):
        super().__init__({"remote": cfg["remote"], "drive_root": cfg["root"], "rclone": cfg["rclone"]})

    def require(self):
        if not self.base:
            raise Error("rclone not found: " + aktar.INSTALL_HINT % config_path())
        return self

    def run(self, args, timeout=None):
        """aktar's runner, with --drive-use-trash=true on every call that touches the remote, whatever the
        remote's own use_trash setting: nothing rclone removes is ever deleted permanently."""
        args = list(args)
        if args and args[0] not in NO_REMOTE_COMMANDS:
            args = args[:1] + SAFE_FLAGS + args[1:]
        return super().run(args, timeout)

    def fail(self, what, err):
        lines = [line for line in (err or "").splitlines() if "ERROR" in line or "Failed" in line]
        text = "\n".join(lines) if lines else err
        raise Error("%s: %s%s" % (what, aktar.tail(text), rclone_hint(self.remote, err)))

    def list(self, path, depth=0, hashes=True, files_only=False):
        """lsjson entries of the folder at `path` (depth 0: its children; N: N levels; None: everything);
        None when the folder does not exist."""
        args = ["lsjson", "--no-mimetype"]
        if hashes:
            args += ["--hash", "--hash-type", "md5"]
        if files_only:
            args.append("--files-only")
        if depth is None:
            args.append("-R")
        elif depth > 1:
            args += ["-R", "--max-depth", str(depth)]
        code, out, err = self.run(args + [self.target(path)], timeout=LIST_TIMEOUT)
        if code == 3:  # rclone: directory not found
            return None
        if code != 0:
            self.fail("cannot list %s" % self.target(path), err)
        try:
            items = json.loads(out or "[]")
        except ValueError:
            raise Error("rclone lsjson returned no JSON for %s" % self.target(path))
        return [item for item in items if isinstance(item, dict) and isinstance(item.get("Name"), str)] \
            if isinstance(items, list) else []

    def stat(self, path):
        """The lsjson entry of the file at `path` (exact name), None when absent (aktar.verified_stat uses it)."""
        folder, _, name = path.rpartition("/")
        wanted = unicodedata.normalize("NFC", name)
        for item in self.list(folder, files_only=True) or []:
            if unicodedata.normalize("NFC", item["Name"]) == wanted and not item.get("IsDir"):
                return item
        return None

    def mkdir(self, path):
        code, _, err = self.run(["mkdir", self.target(path)], timeout=MKDIR_TIMEOUT)
        if code != 0:
            self.fail("cannot create the folder %s" % self.target(path), err)

    def upload(self, local, path, replace=False):
        """Upload `local` to `path`; True when rclone copied it, judged by the exit code alone (never the log text).
        Without `replace` an existing file of that name is never touched: --ignore-existing plus
        --error-on-no-transfer, so exit 9 (False here) means the name was taken meanwhile. With `replace` the file
        is replaced in place; --ignore-checksum --ignore-size keep rclone from removing the destination on a hash
        mismatch of its own (bulut verifies the MD5 itself). Replaced revisions are kept forever."""
        args = ["copyto", "--drive-keep-revision-forever"]
        args += ["--ignore-times", "--ignore-checksum", "--ignore-size"] if replace else ["--ignore-existing",
                                                                                         "--error-on-no-transfer"]
        code, _, err = self.run(args + [str(local), self.target(path)])
        if code == NO_TRANSFER and not replace:
            return False
        if code != 0:
            self.fail("upload to %s failed" % self.target(path), err)
        return True

    def download(self, path, local):
        code, _, err = self.run(["copyto", self.target(path), str(local)])
        if code != 0:
            self.fail("download of %s failed" % self.target(path), err)

    def delete(self, path):
        """Move one file to the Drive trash (forced, whatever the remote's config); never a permanent delete."""
        code, _, err = self.run(["deletefile", self.target(path)], timeout=LIST_TIMEOUT)  # run() adds the trash flag
        if code != 0:
            self.fail("could not move %s to the Drive trash" % self.target(path), err)


# ---------------------------------------------------------------- the depot

class Depot:
    """Folder lookups under the root, by real names, with one listing per folder per run."""

    def __init__(self, cfg, rclone):
        self.rclone = rclone
        self.root = cfg["root"]
        self.cache = {}
        self.created = []
        self.made = {}  # parent rel -> {name: entry} of the folders this run created (listings can lag)

    def full(self, rel):
        return join(self.root, rel)

    def show(self, rel):
        return self.rclone.target(self.full(rel))

    def items(self, rel, refresh=False):
        """The folder's entries; folders this run created are always included, seen by the listing or not."""
        if refresh or rel not in self.cache:
            listing = self.rclone.list(self.full(rel))
            made = self.made.get(rel)
            if listing is None and (rel in self.created or made):
                listing = []
            if made:
                seen = {unicodedata.normalize("NFC", item["Name"]) for item in listing if item.get("IsDir")}
                listing = listing + [entry for name, entry in made.items() if name not in seen]
            self.cache[rel] = listing
        return self.cache[rel]

    def forget(self, rel):
        self.cache.pop(rel, None)

    def root_item(self):
        """The root folder's lsjson entry (from its parent's listing), None when it does not exist yet."""
        parent, _, name = self.root.rpartition("/")
        for item in self.rclone.list(parent, hashes=False) or []:
            if item.get("IsDir") and unicodedata.normalize("NFC", item["Name"]) == name:
                return item
        return None

    def ensure_root(self):
        item = self.root_item()
        if item is not None:
            return item
        self.rclone.mkdir(self.root)
        self.created.append("")
        self.cache[""] = []
        for delay in (0,) + FIND_RETRY_DELAYS:
            aktar.pause(delay)
            item = self.root_item()
            if item is not None:
                return item
        return {"Name": self.root.rpartition("/")[2], "IsDir": True}

    def matches(self, rel, name, dirs_only):
        wanted = key(name)
        return [item for item in self.items(rel) or []
                if key(item["Name"]) == wanted and (item.get("IsDir") or not dirs_only)]

    def step(self, rel, segment, create, dirs_only=True):
        """(rel of the child, its entry): the one existing child matching `segment`, else a new folder."""
        found = self.matches(rel, segment, dirs_only)
        if len(found) > 1:
            names = ", ".join('"%s"' % item["Name"] for item in found)
            raise Error('ambiguous: %d items under %s match "%s": %s (Drive allows duplicate names). Not '
                        "guessing: ask the user which one to use; they can rename or merge them in the Drive app"
                        % (len(found), self.show(rel), segment, names))
        if found:
            return join(rel, found[0]["Name"]), found[0]
        if not create:
            raise NotFound('nothing named "%s" in %s; `%s ls` shows what is there' % (segment, self.show(rel), CMD))
        child = join(rel, segment)
        self.rclone.mkdir(self.full(child))
        self.created.append(child)
        # From here on this run knows the folder exists, even while the parent's listing does not show it yet:
        # a second mkdir would make a twin folder on Drive.
        made = self.made.setdefault(rel, {})
        made[segment] = {"Name": segment, "IsDir": True, "_made": True}
        self.forget(rel)
        self.cache[child] = []
        return child, self.lookup(rel, segment) or made[segment]

    def lookup(self, rel, name, delays=FIND_RETRY_DELAYS):
        """The listed entry (with its Drive id) of the folder `name` this run created in `rel`, else None."""
        for delay in (0,) + tuple(delays):
            aktar.pause(delay)
            self.forget(rel)
            for entry in self.items(rel) or []:
                if entry.get("IsDir") and not entry.get("_made") and unicodedata.normalize("NFC", entry["Name"]) == name:
                    self.made.get(rel, {}).pop(name, None)
                    return entry
        return None

    def folder_item(self, rel, item):
        """`item`, or its listed entry when it is a folder this run created that was not listed yet."""
        if item is None or not item.get("_made") or not rel:
            return item
        parent, _, name = rel.rpartition("/")
        return self.lookup(parent, name, delays=()) or item

    def walk(self, segments, create=False, base="", last_any=False):
        rel, item = base, None
        for index, segment in enumerate(segments):
            last = index == len(segments) - 1
            rel, item = self.step(rel, segment, create, dirs_only=not (last and last_any))
        return rel, item


def require_root(depot):
    item = depot.root_item()
    if item is None:
        raise NotFound("the depot root %s does not exist yet; the first put creates it"
                       % depot.rclone.target(depot.root))
    return item


# ---------------------------------------------------------------- output

class Out:
    def __init__(self, as_json):
        self.json = as_json

    def say(self, text=""):
        print(text, file=sys.stderr if self.json else sys.stdout, flush=True)

    def data(self, value):
        print(json.dumps(value, ensure_ascii=False, indent=2))


def warn(text):
    print("bulut: warning: " + text, file=sys.stderr, flush=True)


def size_text(size):
    return aktar.size_text(size) if isinstance(size, int) and size >= 0 else "-"


def time_text(value):
    moment = aktar.parse_stamp(value)
    return moment.astimezone().strftime("%Y-%m-%d %H:%M") if moment else "?"


# ---------------------------------------------------------------- ls

def tree_order(entries):
    children = {}
    for entry in entries:
        children.setdefault(entry["path"].rpartition("/")[0], []).append(entry)
    ordered = []

    def emit(parent):
        for entry in sorted(children.get(parent, []), key=lambda e: (e["type"] != "folder", key(e["name"]),
                                                                     e["name"])):
            ordered.append(entry)
            if entry["type"] == "folder":
                emit(entry["path"])

    roots = {entry["path"].rpartition("/")[0] for entry in entries}
    known = {entry["path"] for entry in entries}
    for parent in sorted(roots - known, key=lambda p: (p.count("/"), p)):
        emit(parent)
    return ordered


def entry_of(rel, item, base_depth):
    entry = {"path": rel, "name": item["Name"], "type": "folder" if item.get("IsDir") else "file",
             "depth": rel.count("/") + 1 - base_depth}
    if not item.get("IsDir"):
        entry["size"] = item.get("Size")
    if item.get("ModTime"):
        entry["modified"] = item.get("ModTime")
    if item.get("ID"):
        entry["id"] = item["ID"]
        entry["link"] = item_link(item)
    return entry


def cmd_ls(args):
    out = Out(args.json)
    if args.depth < 1:
        raise UsageError("--depth must be 1 or more")
    segments = parse_path(args.path or "", "PATH", allow_empty=True)
    cfg = require_config()
    rclone = Remote(cfg).require()
    depot = Depot(cfg, rclone)
    result = {"ok": True, "remote": cfg["remote"], "root": cfg["root"], "path": "", "exists": False,
              "depth": args.depth, "link": None, "entries": []}
    root = depot.root_item()
    if root is None:
        if out.json:
            out.data(result)
        else:
            print("bulut: the depot root %s does not exist yet; the first put creates it." % rclone.target(cfg["root"]))
        return EXIT_OK
    rel, item = (depot.walk(segments, last_any=True) if segments else ("", root))
    base_depth = rel.count("/") + 1 if rel else 0
    result.update(path=rel, exists=True, type="folder" if item.get("IsDir") else "file", link=item_link(item))
    if item.get("IsDir"):
        listing = rclone.list(depot.full(rel), depth=args.depth, hashes=False) or []
        entries = [entry_of(join(rel, it.get("Path") or it["Name"]), it, base_depth) for it in listing]
        result["entries"] = tree_order(entries)
    else:
        result["entries"] = [entry_of(rel, item, base_depth - 1)]
    if out.json:
        out.data(result)
        return EXIT_OK
    print("bulut: %s%s" % (depot.show(rel), "  (depth %d)" % args.depth if item.get("IsDir") else ""))
    if item.get("IsDir") and not result["entries"]:
        print("  (empty)")
    for entry in result["entries"]:
        indent = "  " * max(entry["depth"], 1)
        if entry["type"] == "folder":
            print("%s%s/" % (indent, entry["name"]))
        else:
            print("%s%s  %s  %s" % (indent, entry["name"], size_text(entry.get("size")),
                                    time_text(entry.get("modified"))))
    if result["link"]:
        print("Link: %s" % result["link"])
    return EXIT_OK


# ---------------------------------------------------------------- put

def collect(paths):
    """([(local file, [remote sub-folders], name)], [skipped junk]). A folder keeps its own name and structure."""
    files, skipped = [], []
    for path in paths:
        if path.is_dir():
            base = clean_segment(Path(os.path.abspath(str(path))).name) or "folder"
            for folder, dirs, names in os.walk(str(path)):
                dirs[:] = sorted(name for name in dirs if name.casefold() not in SKIP_DIRS)
                sub = [clean_segment(part) or "_" for part in Path(folder).relative_to(path).parts]
                for name in sorted(names):
                    local = Path(folder) / name
                    if junk(name):
                        skipped.append(local)
                    elif local.is_file():
                        files.append((local, [base] + sub, unicodedata.normalize("NFC", name)))
        elif path.is_file():
            if junk(path.name):
                skipped.append(path)
            else:
                files.append((path, [], unicodedata.normalize("NFC", path.name)))
        else:
            raise Error("not a file or folder: %s" % path)
    return files, skipped


def refuse(out, hits):
    rows = [{"path": str(path), "reason": reason} for path, reason in hits]
    if out.json:
        out.data({"ok": False, "exit": EXIT_REFUSED, "refused": rows,
                  "error": "files that look like secrets; nothing was uploaded"})
    print("bulut: refused: these look like secrets and are never uploaded by default (nothing was uploaded):",
          file=sys.stderr)
    for row in rows[:20]:
        print("  %s  (%s)" % (row["path"], row["reason"]), file=sys.stderr)
    if len(rows) > 20:
        print("  ... and %d more" % (len(rows) - 20), file=sys.stderr)
    print("Remove them (or upload without them). Only if the user explicitly confirms the file holds no secret, "
          "rerun with --allow-sensitive.", file=sys.stderr)
    return EXIT_REFUSED


def verify(rclone, drive_path, md5):
    """The lsjson entry of the uploaded file, asked again with a growing delay (about 15 s in all) while it is
    missing or its MD5 is missing or different: right after an upload a Drive listing can lag."""
    info = None
    for delay in (0,) + VERIFY_RETRY_DELAYS:
        aktar.pause(delay)
        info = rclone.stat(drive_path)
        if info is not None and aktar.remote_md5(info) == md5:
            break
    return info


def put_one(depot, rclone, folder_rel, local, name, overwrite, entry):
    """Upload one file into `folder_rel` and verify it; fills `entry` (status, remote, id, link, error).
    Only a file this call created is ever moved to the Drive trash; a replaced file is never touched again."""
    md5 = entry["md5"]
    for _ in range(NAME_RETRIES):
        items = depot.items(folder_rel) or []
        same = [item for item in items if key(item["Name"]) == key(name)]
        twin = next((item for item in same if not item.get("IsDir") and aktar.remote_md5(item) == md5), None)
        if twin is not None:
            entry.update(status="skipped", remote=join(folder_rel, twin["Name"]), note="already there, same MD5")
            if twin.get("ID"):
                entry.update(id=twin["ID"], link=item_link(twin))
            return
        replace = False
        if not same:
            remote_name, status = name, "uploaded"
        elif overwrite:
            files = [item for item in same if not item.get("IsDir")]
            if len(same) != 1 or len(files) != 1:
                entry.update(status="failed", remote=join(folder_rel, name),
                             error="ambiguous: %d items named like %s in %s; not overwritten (ask the user which one)"
                             % (len(same), name, depot.show(folder_rel)))
                return
            remote_name, status, replace = files[0]["Name"], "overwritten", True
        else:
            remote_name, status = free_remote_name(name, items), "renamed"
        entry["remote"] = join(folder_rel, remote_name)
        try:
            copied = rclone.upload(local, depot.full(entry["remote"]), replace=replace)
        except Error as exc:
            depot.forget(folder_rel)
            entry.update(status="failed", error=str(exc))
            return
        if copied or replace:
            break
        # The name was taken meanwhile (another session): never replace it. The same content counts as already
        # there; anything else makes this run pick a free name, even while the listing does not show the newcomer.
        info = rclone.stat(depot.full(entry["remote"]))
        if info is not None and aktar.remote_md5(info) == md5:
            entry.update(status="skipped", note="already there (uploaded meanwhile), same MD5")
            if info.get("ID"):
                entry.update(id=info["ID"], link=item_link(info))
            depot.forget(folder_rel)
            return
        depot.forget(folder_rel)
        listed = depot.items(folder_rel)
        if listed is not None and not any(unicodedata.normalize("NFC", item["Name"]) == remote_name for item in listed):
            listed.append(info or {"Name": remote_name, "IsDir": False})
    else:
        entry.update(status="failed", error="every free name was taken by other uploads meanwhile; nothing was "
                                            "uploaded, try again")
        return
    drive_path = depot.full(entry["remote"])
    depot.forget(folder_rel)
    info = verify(rclone, drive_path, md5)
    if info is not None and info.get("ID"):
        entry.update(id=info["ID"], link=item_link(info))
    reported = aktar.remote_md5(info) if info is not None else ""
    if info is not None and reported == md5:
        entry["status"] = status
        return
    if info is None:
        problem = "uploaded, but not visible on Drive yet, so not verified; check it with `%s ls`" % CMD
    elif not reported:
        problem = "uploaded, but Drive reports no MD5 for it, so not verified"
    elif status == "overwritten":
        problem = ("replaced in place, but Drive still reports MD5 %s instead of %s, so not verified. It was left "
                   "as it is; the previous content is under \"Manage versions\" in Drive (kept forever)"
                   % (reported, md5))
    else:
        problem = "MD5 mismatch: local %s, Drive %s" % (md5, reported)
        try:
            # rclone checked the MD5 of its own upload already, so this may be another session's file of the same
            # name: trash only when exactly one file has that exact name (deletefile could pick either one).
            named = [item for item in rclone.list(depot.full(folder_rel), files_only=True) or []
                     if unicodedata.normalize("NFC", item["Name"]) == unicodedata.normalize("NFC", remote_name)]
            if len(named) != 1:
                problem += ("; %d files are named %s there (another session may have uploaded one at the same "
                            "time), so nothing was moved to the trash" % (len(named), remote_name))
            else:
                rclone.delete(drive_path)
                entry.pop("link", None)
                entry.update(status="failed", error=problem + "; this new upload was moved to the Drive trash",
                             trashed=True)
                return
        except Error as exc:
            problem += ("; moving this new upload to the Drive trash failed (%s), so the unverified file may still "
                        "be there" % exc)
    entry.update(status="unverified", error=problem)


def cmd_put(args):
    out = Out(args.json)
    segments = parse_path(args.to, "--to")
    label = None
    if args.batch is not None:
        label = aktar.clean_text(args.batch, 80)
        if not label or "/" in label or "\\" in label:
            raise UsageError("--batch LABEL must be a short name without / or \\")
    paths = [Path(raw).expanduser() for raw in args.paths]
    for path in paths:
        if not path.exists():
            raise Error("not found: %s" % path)
    hits = [hit for path in paths for hit in aktar.sensitive_hits(path)]
    if hits and not args.allow_sensitive:
        return refuse(out, hits)
    files, skipped = collect(paths)
    if not files:
        raise Error("nothing to upload%s" % (" (only %s)" % ", ".join(p.name for p in skipped) if skipped else ""))
    cfg = require_config()
    rclone = Remote(cfg).require()
    depot = Depot(cfg, rclone)
    depot.ensure_root()
    target, item = depot.walk(segments, create=True)
    batch = None
    if not args.flat:
        batch = now().strftime("%Y-%m-%d") + (" " + label if label else "")
        target, item = depot.walk([batch], create=True, base=target)
    out.say("bulut: putting %d file(s) into %s" % (len(files), depot.show(target)))
    entries = []
    for local, sub, name in files:
        size = local.stat().st_size
        entry = {"local": os.path.abspath(str(local)), "name": name, "size": size, "md5": aktar.md5_file(local)}
        entries.append(entry)
        try:
            folder_rel = depot.walk(sub, create=True, base=target)[0] if sub else target
            out.say("bulut: uploading %s (%s) ..." % (join(*(sub + [name])), size_text(size)))
            put_one(depot, rclone, folder_rel, local, name, args.overwrite, entry)
        except Error as exc:
            entry.update(status="failed", error=str(exc))
            entry.setdefault("remote", join(target, *(sub + [name])))
    counts = {}
    for entry in entries:
        counts[entry["status"]] = counts.get(entry["status"], 0) + 1
    failed = counts.get("failed", 0) + counts.get("unverified", 0)
    link = item_link(depot.folder_item(target, item))
    result = {"ok": not failed, "remote": cfg["remote"], "root": cfg["root"], "target": target, "batch": batch,
              "link": link, "created_folders": [rel or "." for rel in depot.created], "counts": counts,
              "files": entries, "ignored": [str(path) for path in skipped]}
    if out.json:
        out.data(result)
        return EXIT_ERROR if failed else EXIT_OK
    for rel in depot.created:
        print("  created folder  %s" % depot.show(rel))
    for entry in entries:
        status, shown = entry["status"], entry.get("remote", "")
        if status == "failed":
            print("  failed       %s: %s" % (entry["local"], entry.get("error", "?")))
        elif status == "unverified":
            print("  unverified   %s -> %s: %s%s" % (entry["local"], shown, entry.get("error", "?"),
                                                    "  " + entry["link"] if entry.get("link") else ""))
        elif status == "skipped":
            print("  skipped      %s: already there with the same MD5 (%s)" % (entry["local"], shown))
        else:
            print("  %-12s %s (%s) -> %s%s" % (status, entry["local"], size_text(entry["size"]), shown,
                                               "  (a different file had that name)" if status == "renamed" else ""))
    if skipped:
        print("  ignored      %s" % ", ".join(str(path) for path in skipped))
    summary = ", ".join("%d %s" % (counts[name], name) for name in
                        ("uploaded", "renamed", "overwritten", "skipped", "failed", "unverified")
                        if counts.get(name))
    notes = []
    if counts.get("failed"):
        notes.append("the failed file(s) are not on Drive")
    if counts.get("unverified"):
        notes.append("the unverified file(s) may be on Drive but are not verified")
    print("bulut: %s; %s" % (summary, "; ".join(notes) or "every file is on Drive, MD5-verified"))
    print("Folder: %s" % (link or depot.show(target)))
    return EXIT_ERROR if failed else EXIT_OK


# ---------------------------------------------------------------- get

def unique_local(folder, name, is_dir, reserved):
    """A safe local name in a fresh staging folder, distinct from the names already used there."""
    safe = aktar.safe_local_name(name)
    if aktar.fold(safe) in reserved:
        safe = free_local(folder, safe, is_dir, reserved).name
    reserved.add(aktar.fold(safe))
    return safe


def cmd_get(args):
    out = Out(args.json)
    segments = parse_path(args.path, "PATH")
    cfg = require_config()
    rclone = Remote(cfg).require()
    depot = Depot(cfg, rclone)
    require_root(depot)
    rel, item = depot.walk(segments, last_any=True)
    is_dir = bool(item.get("IsDir"))
    dest = aktar.absolute(args.dest) if args.dest else cfg["get_path"]
    dest.mkdir(parents=True, exist_ok=True)
    stage = Path(tempfile.mkdtemp(prefix=".bulut-get-", dir=str(dest)))
    saved = []
    try:
        top_name = aktar.safe_local_name(item["Name"])
        top = stage / top_name
        plan = []
        if is_dir:
            top.mkdir()
            reserved = {}
            for entry in sorted(rclone.list(depot.full(rel), depth=None, files_only=True) or [],
                                key=lambda e: e.get("Path", "")):
                parts = (entry.get("Path") or entry["Name"]).split("/")
                local = top
                for index, part in enumerate(parts):
                    names = reserved.setdefault(str(local), set())
                    last = index == len(parts) - 1
                    if last:
                        local = local / unique_local(local, part, False, names)
                    else:
                        safe = aktar.safe_local_name(part)
                        names.add(aktar.fold(safe))
                        local = local / safe
                plan.append((join(rel, entry.get("Path") or entry["Name"]), entry, local))
        else:
            plan.append((rel, item, top))
        for remote, entry, local in plan:
            local.parent.mkdir(parents=True, exist_ok=True)
            out.say("bulut: downloading %s (%s) ..." % (remote, size_text(entry.get("Size"))))
            rclone.download(depot.full(remote), local)
            if not local.is_file():
                raise Error("the download of %s produced no file" % remote)
            got = aktar.md5_file(local)
            expected = aktar.remote_md5(entry)
            if expected and got != expected:
                raise Error("MD5 mismatch for %s: remote %s, downloaded %s; nothing was saved" % (remote, expected, got))
            if not expected:
                warn("the remote reports no MD5 for %s; not verified" % remote)
            saved.append({"remote": remote, "size": local.stat().st_size, "md5": got, "verified": bool(expected),
                          "staged": local})
        target = dest / top_name
        if not os.path.lexists(str(target)):
            os.replace(str(top), str(target))
            merged = False
        elif args.overwrite and is_dir and target.is_dir():
            merged = True
        elif args.overwrite and not is_dir and target.is_file():
            os.replace(str(top), str(target))
            merged = False
        else:
            target = free_local(dest, top_name, is_dir)
            os.replace(str(top), str(target))
            merged = False
        for row in saved:
            relative = row.pop("staged").relative_to(top)
            final = target / relative if is_dir else target
            if merged:
                final.parent.mkdir(parents=True, exist_ok=True)
                if final.is_dir():
                    final = free_local(final.parent, final.name, False)
                os.replace(str(top / relative), str(final))
            row["local"] = str(final)
    finally:
        shutil.rmtree(str(stage), ignore_errors=True)
    result = {"ok": True, "path": rel, "type": "folder" if is_dir else "file", "local": str(target),
              "files": saved}
    if out.json:
        out.data(result)
        return EXIT_OK
    print("bulut: saved %s%s, %d file(s), MD5 verified:" % (target, "/" if is_dir else "", len(saved)))
    for row in saved:
        print("  %s  (%s)%s" % (row["local"], size_text(row["size"]), "" if row["verified"] else "  NOT verified"))
    return EXIT_OK


# ---------------------------------------------------------------- link

def cmd_link(args):
    out = Out(args.json)
    segments = parse_path(args.path or "", "PATH", allow_empty=True)
    cfg = require_config()
    rclone = Remote(cfg).require()
    depot = Depot(cfg, rclone)
    root = require_root(depot)
    rel, item = depot.walk(segments, last_any=True) if segments else ("", root)
    link = item_link(item)
    if not link:
        raise Error("the remote reports no Drive id for %s (is \"%s:\" a Google Drive remote?)"
                    % (depot.show(rel), cfg["remote"]))
    if out.json:
        out.data({"ok": True, "path": rel, "type": "folder" if item.get("IsDir") else "file", "id": item["ID"],
                  "link": link})
    else:
        print(link)
    return EXIT_OK


# ---------------------------------------------------------------- doctor

def cmd_doctor(args):
    out = Out(args.json)
    checks = []

    def note(status, text):
        checks.append({"status": status, "text": text})
        if not out.json:
            print("  %-4s %s" % ({"ok": "OK", "problem": "!!", "info": "--", "warn": "WARN"}[status], text))

    if not out.json:
        print("bulut doctor")
    note("ok", "aktar: %s" % AKTAR_PATH)
    cfg, problems = load_config()
    if problems:
        note("problem", "config: %s -> fix the file" % "; ".join(problems))
    note("info", "config: %s (%s); aktar config: %s (%s)" % (
        config_path(), "found" if config_path().is_file() else "not present, defaults used",
        aktar.config_path(), "found" if aktar.config_path().is_file() else "not present"))
    note("info", "remote %s: (from %s), root %s (from %s), get_dir %s" % (
        cfg["remote"], cfg["sources"]["remote"], cfg["root"], cfg["sources"]["root"], cfg["get_path"]))
    rclone = Remote(cfg)
    if not rclone.base:
        note("problem", "rclone not found -> " + aktar.INSTALL_HINT % config_path())
    else:
        try:
            code, text, err = rclone.run(["version"], timeout=30)
            if code == 0:
                note("ok", "rclone: %s (%s)" % (" ".join(rclone.base), (text.strip().splitlines() or ["?"])[0]))
            else:
                note("problem", "rclone at %s does not run: %s" % (" ".join(rclone.base), aktar.tail(err)))
                rclone.base = None
        except Error as exc:
            note("problem", str(exc))
            rclone.base = None
    if rclone.base:
        try:
            code, text, err = rclone.run(["listremotes"], timeout=30)
            remotes = [line.strip().rstrip(":") for line in text.splitlines() if line.strip()]
            if code != 0:
                note("problem", "rclone listremotes failed: %s" % aktar.tail(err))
            elif rclone.remote not in remotes:
                note("problem", 'remote "%s:" is not configured (found: %s) -> set it up as in the aktar skill '
                     '(your own Google OAuth client, scope drive.file), or set "remote" in %s%s'
                     % (rclone.remote, ", ".join(r + ":" for r in remotes) or "none", config_path(),
                        aktar.windows_config_hint().replace("started by aktar", "started by bulut")))
            else:
                note("ok", 'remote "%s:" configured' % rclone.remote)
                depot = Depot(cfg, rclone)
                try:
                    root = depot.root_item()
                    if root is None:
                        note("info", "depot root %s does not exist yet; the first put creates it (with the "
                                     "drive.file scope rclone only sees folders it created itself)"
                             % rclone.target(cfg["root"]))
                    else:
                        entries = rclone.list(cfg["root"], hashes=False)
                        note("ok", "depot root %s listable (%d entries)%s" % (
                            rclone.target(cfg["root"]), len(entries or []),
                            ", " + item_link(root) if item_link(root) else ""))
                except Error as exc:
                    note("problem", "depot root %s is not listable: %s%s" % (
                        rclone.target(cfg["root"]), exc, "" if "->" in str(exc) else
                        " -> check the login: `rclone config reconnect %s:`" % rclone.remote))
        except Error as exc:
            note("problem", str(exc))
    problems_found = sum(1 for check in checks if check["status"] == "problem")
    if out.json:
        out.data({"ok": not problems_found, "checks": checks})
    else:
        print("bulut: %s" % ("ready" if not problems_found else
                             "%d problem(s); fix them in order and run doctor again" % problems_found))
    return EXIT_OK if not problems_found else EXIT_ERROR


# ---------------------------------------------------------------- main

class Parser(argparse.ArgumentParser):
    """argparse that raises a usage error (exit 2, JSON with --json) instead of exiting on its own."""

    def error(self, message):
        raise ArgumentError("%s (%s)" % (message, " ".join(self.format_usage().split())))


class ArgumentError(Exception):
    pass


def build_parser():
    parser = Parser(prog="bulut", description="A permanent file depot on your Google Drive "
                                                               "(rclone), organized by product and topic.")
    sub = parser.add_subparsers(dest="command")
    ls = sub.add_parser("ls", help="the tree under the depot root or under PATH")
    ls.add_argument("path", nargs="?", default="", help="folder or file, relative to the root (default: the root)")
    ls.add_argument("--depth", type=int, default=2, help="levels to show (default 2)")
    put = sub.add_parser("put", help="upload files or folders into a depot folder")
    put.add_argument("paths", nargs="+", help="local files or folders (folders keep their structure)")
    put.add_argument("--to", required=True, help="depot folder, e.g. MyApp/Screenshots (created when missing)")
    batch = put.add_mutually_exclusive_group()
    batch.add_argument("--batch", metavar="LABEL", help='batch subfolder "YYYY-MM-DD LABEL" instead of "YYYY-MM-DD"')
    batch.add_argument("--flat", action="store_true", help="no batch subfolder: straight into --to")
    put.add_argument("--overwrite", action="store_true", help="replace a different remote file of the same name in "
                     "place (its old content stays under Manage versions in Drive, kept forever) instead of "
                     "uploading under a free name")
    put.add_argument("--allow-sensitive", action="store_true", help="upload files that look like secrets anyway")
    get = sub.add_parser("get", help="download a depot file or folder and verify it")
    get.add_argument("path", help="file or folder, relative to the root")
    get.add_argument("--dest", help="local folder (default: get_dir, ~/Downloads/bulut)")
    get.add_argument("--overwrite", action="store_true", help="replace local files of the same name")
    link = sub.add_parser("link", help="the Drive web link of a folder or file")
    link.add_argument("path", nargs="?", default="", help="folder or file, relative to the root (default: the root)")
    doctor = sub.add_parser("doctor", help="check aktar, config, rclone, remote and root")
    for command in (ls, put, get, link, doctor):
        command.add_argument("--json", action="store_true", help="machine-readable JSON on stdout")
    return parser


def main(argv=None):
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except (AttributeError, ValueError):
            pass
    parser = build_parser()
    raw = list(sys.argv[1:] if argv is None else argv)
    try:
        args = parser.parse_args(raw)
    except ArgumentError as exc:
        if "--json" in raw:
            print(json.dumps({"ok": False, "exit": EXIT_USAGE, "error": str(exc)}, ensure_ascii=False, indent=2))
        print("bulut: error: %s" % exc, file=sys.stderr)
        return EXIT_USAGE
    commands = {"ls": cmd_ls, "put": cmd_put, "get": cmd_get, "link": cmd_link, "doctor": cmd_doctor}
    if args.command not in commands:
        parser.print_help()
        return EXIT_USAGE
    as_json = getattr(args, "json", False)

    def failed(message, code):
        if as_json:
            print(json.dumps({"ok": False, "exit": code, "error": message}, ensure_ascii=False, indent=2))
        print("bulut: error: %s" % message, file=sys.stderr)
        return code

    if aktar is None:
        return failed(AKTAR_PROBLEM, EXIT_ERROR)
    try:
        return commands[args.command](args)
    except UsageError as exc:
        return failed(str(exc), EXIT_USAGE)
    except Error as exc:
        return failed(str(exc), EXIT_ERROR)
    except OSError as exc:  # permissions, a read-only or missing folder, an unreadable file
        where = " (%s)" % exc.filename if getattr(exc, "filename", None) else ""
        return failed("%s%s" % (exc.strerror or exc, where), EXIT_ERROR)
    except KeyboardInterrupt:
        print("bulut: interrupted", file=sys.stderr)
        return 130


if __name__ == "__main__":
    sys.exit(main())
