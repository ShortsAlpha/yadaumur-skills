---
name: bulut
description: Keep files in the user's own Google Drive "cloud depot" through rclone, organised as <Product>/<Topic>/ folders the user browses later from the Drive app on phone or web, and fetch them back. Use when the user says "buluta gönder", "buluta at", "buluta yükle", "clouda gönder", "Drive'a koy", "Drive'a yükle", "bulutta sakla", "bulutta ne var", "buluttaki ... getir", "Drive linkini ver", "upload to the cloud", "put it in Drive"; when you produced files the user wants to keep or look at later (App Store Connect screenshots, logos, renders, exports, PDFs, videos); and when you need a file that an earlier session put in the depot. Not for sending a file to the user's other device (that is aktar), text or decisions (vault notes), or files that belong in a project's git repo.
---

# bulut: the user's cloud depot on Google Drive

The user wants one place in their own Google Drive where agents put the files they make and where the user finds them later from any device. bulut uploads to `<remote>:<root>/<Product>/<Topic>/[<batch>/]` (root `Claude` by default), reuses existing folders, creates missing ones, verifies every upload's MD5 and returns the Drive link of the folder. Drive itself is the index: there are no records anywhere else, no device names and no cleanup.

Script: `bash ~/.claude/skills/bulut/scripts/bulut.sh <command>`. It runs on the rclone remote that the `aktar` skill sets up (same remote, same OAuth client, `drive.file` scope) and loads aktar's helpers, so aktar must be installed and its remote configured on the device. Optional machine-local settings in `~/.claude/bulut/config.json` (`root`, `remote`, `rclone`, `get_dir`; example: `config.example.json` next to this file); `remote` and `rclone` otherwise come from aktar's config.

## When to use it, and when not

- **A file the user wants to keep or look at later** → bulut. This is the default home for agent-made binaries: store screenshots, logos, renders, exports, PDFs, videos.
- **A file the user needs on the other device now** → `aktar` (it tracks delivery and the other device picks it up). If the file should also be kept, put it in bulut and tell the user the other device can `get` it.
- **Text, decisions, plans** → vault notes. **A file the project's code uses** → the project's git repo.
- **Never upload secrets.** Every file passes aktar's secret filter before anything is uploaded; `--allow-sensitive` only after the user confirms a clear false positive.

## Commands

```bash
B="bash ~/.claude/skills/bulut/scripts/bulut.sh"
$B ls [PATH] [--depth 2] [--json]
$B put <local paths...> --to PATH [--batch LABEL | --flat] [--overwrite] [--allow-sensitive] [--json]
$B get PATH [--dest DIR] [--overwrite] [--json]
$B link [PATH]
$B doctor
```

PATH is relative to the root, `/`-separated (`MyApp/App Store Connect`). Every segment is matched to an existing folder or file ignoring case, accents, Turkish ı/i and extra spaces, and the existing name is kept.

- **ls**: the tree under the root or PATH, folders first, files with size and modified time, default depth 2. A root that does not exist yet is reported and exits 0 (the first `put` creates it); a missing PATH exits 1.
- **put**: walks `--to` from the root, reusing matching folders and creating missing ones; two folders that match the same segment stop it with exit 1 and an error starting `ambiguous:`. By default files go into a dated batch subfolder (`2026-12-05`, or `2026-12-05 <LABEL>` with `--batch LABEL`; a second put the same day reuses it); `--flat` puts them straight into `--to`. A local folder is uploaded recursively and keeps its own name, like `cp -r` (`put shots --to X` gives `X/<batch>/shots/...`); pass the files themselves to upload without the folder. `.git/`, `.DS_Store`, `Thumbs.db` and `desktop.ini` are skipped. Per file: same name and same MD5 already there → `skipped`; same name, different content → uploaded as `name (2).ext` (`renamed`), or replaced with `--overwrite` (`overwritten`; every upload is kept as a revision forever, so the old content stays under "Manage versions" in Drive; kept revisions count against the user's storage and Drive allows 200 per file, after which an overwrite fails). A name that another session takes while this one uploads is handled the same way, never silently replaced. Every upload's MD5 is checked against the local file (re-checked for ~15 s while Drive's listing catches up). `failed` means the file is not on Drive: the upload errored, or a new upload did not match and was moved to the Drive trash. `unverified` means it may be on Drive but its MD5 could not be confirmed (not visible yet, no MD5 from Drive, or an overwrite that does not match, which bulut leaves in place: the previous content is under "Manage versions"). The other files stay; any `failed` or `unverified` file makes the command exit 1. The output lists every file with its status and link and ends with the folder's Drive link. Long uploads: use a 10-minute Bash timeout or run in the background.
- **get**: downloads a file or folder to `--dest` (default `~/Downloads/bulut`), verifies every MD5 before saving anything (all or nothing), never overwrites: an existing local name gets a free one (`name (2).ext`, `Folder (2)`); `--overwrite` replaces files and merges into an existing folder without deleting local files.
- **link**: prints the Drive web link of PATH (the root without PATH).
- **doctor**: checks aktar, both configs, rclone, the remote and the root; each problem comes with the next step.

`--json` gives exact output: `put` → `{ok, target, batch, link, created_folders, counts, files[{local, name, size, md5, status, remote, link?, error?, trashed?}], ignored}`; `ls` → `{ok, exists, path, link, entries[{path, name, type, size?, modified?, link?}]}`; errors, usage errors included → `{ok: false, exit, error}`. Exit codes: 0 ok, 1 error (also when any file failed), 2 usage, 3 refused because a file looks like a secret.

## Choosing the folder

1. **Product**: the name the user uses for the product, app or channel (its store name, not the code folder). When only the code folder is known, look the product name up in the user's project notes. Things that belong to no product go under a plain topic folder at the root.
2. **Topic**: short and human, the way the user would look for it, in the user's language: `App Store Connect`, `Logo`, `Videos`, `Docs`, `Design`.
3. **Run `ls` first** (`ls` for the products, `ls <Product>` for its topics) and reuse an existing folder that means the same thing even when the words differ (`App Store screenshots` vs `App Store Connect`): pass the existing name to `--to`. Matching only ignores spelling differences, not meaning; that judgement is yours. Create a new folder only when nothing fits, and say so in your reply.
4. **Batch**: keep the dated default for sets (screenshots of a release, renders of one job) so a new set never mixes with an old one; add `--batch "v1.4"` when the set belongs to a version or occasion. Use `--flat` for a single file meant to be found directly (the current logo), with `--overwrite` only when the user wants the old one replaced.

## Rules for the agent

1. Before `put`, tell the user in one line what you upload and where (`App Store Connect screenshots → MyApp/App Store Connect/2026-12-05 v1.4`).
2. After `put`, give the folder link and the counts (uploaded / already there / renamed / failed / unverified). Say which files failed (not in the depot) or are unverified (check them with `ls` in a minute; if still wrong, put them again) and why.
3. On `ambiguous:` (two folders or files that match the same name), stop and ask the user which to keep; they merge or rename them in the Drive app. Never pick one yourself.
4. **Folders made by hand in the depot are invisible to bulut.** With `drive.file`, rclone only sees what it created itself, so a folder the user makes in the Drive app would get a twin with the same name. Renaming, deleting, downloading and moving agent-made files between agent-made folders are fine. Tell the user this once if they mention organising the depot themselves.
5. Write to the depot only through bulut (not a Drive connector or the web UI), so every device sees the same tree. Reading it with a Drive connector is fine.
6. bulut never deletes; there is no delete command. If the user wants something removed, they do it in Drive.
7. If something fails, run `doctor` and follow its hint; don't edit the rclone config or tokens yourself.
