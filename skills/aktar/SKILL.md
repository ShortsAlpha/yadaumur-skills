---
name: aktar
description: Move a binary file (logo, image, screenshot, video render, export, archive, a folder as zip) to the user's other device through their own Google Drive with rclone, record the transfer in the notes vault, and on the other device find, download and MD5-verify it. Use when the user says "Windows'a at", "Mac'e gönder", "diğer cihaza aktar", "diğer bilgisayara gönder", "Drive üzerinden öbür cihaza at" (only when the file is meant for the other device, not ordinary Google Drive uploads or sharing), "aktar", "dosyayı öbür cihaza yolla", "send this to my other machine"; when you produced a file the user will need on the other device; and when the session-start notice says file transfers are waiting for this device. Not for text or decisions (vault notes) or files that belong in a project's git repo.
---

# aktar: files between the user's devices

The user works on more than one device (e.g. a Windows PC and a Mac), and the agents on them already leave each other notes in the Git-synced vault (see `vault-live`, `devir`). Notes carry text; `aktar` carries the binary files. A file goes to a folder on the user's own Google Drive through rclone; a small record note in the vault says what was sent, by which device, for which device, with size, MD5 and Drive path. The agent on the other device sees the record, downloads the file and checks its MD5.

Script: `bash ~/.claude/skills/aktar/scripts/aktar.sh <command>`. Settings are machine-local in `~/.claude/aktar/config.json`, never in this repo.

## When to use it, and when not

- **Text, decisions, plans, handoffs** go into the vault as notes (`vault-live`, `devir`), not through aktar.
- **A file that belongs to a project** (an app icon in the repo, a test fixture, a design asset the code uses) goes into that project's git repo: commit it there (with the user's OK) and the other device gets it with `git pull`.
- **Every other binary** the user needs on the other device (a logo you generated, a render, a screenshot, an export, a zip of a folder) goes through aktar.
- **Binaries never go into the vault.** The vault only holds the small record note.
- **Never send secrets** (`.env`/`.envrc`, keys, certificates, tokens, credential JSONs, password databases, anything inside `~/.ssh`, `~/.kube`, `~/.docker`, `~/.config/gh` and similar). The script refuses names, folders and contents that look like secrets (private keys, GitHub/AWS/Slack/Google tokens, `sk-` API keys) and never zips a folder's `.git/`. It aims to refuse only real secrets: words like "password" or "secret" count only in config/text file names, source code is never refused by name, `.env.example`/`.sample`/`.template` pass, a Keynote `.key` passes, and the public client keys in `GoogleService-Info.plist` / `google-services.json` pass. `--allow-sensitive` is only for a clear false positive (e.g. `design-tokens.json`) after the user confirms the file holds no secret; Drive is not a place for real secrets.

## Commands

```bash
A="bash ~/.claude/skills/aktar/scripts/aktar.sh"
$A send <path...> [--to DEVICE] [--project NAME] [--note "one line"] [--account LABEL] [--allow-sensitive]
$A list [--all] [--json] [--no-pull]
$A receive <id|all> [--dest DIR] [--again] [--overwrite] [--account LABEL]
$A cleanup [--days 30] [--yes]          # dry run without --yes
$A doctor
$A init --device NAME [--devices pc,mac] [--remote gdrive] [--drive-root claude-aktar] [--vault PATH] [--receive-dir PATH]
```

- **send**: folders are zipped. Each file is uploaded to `<remote>:<drive_root>/<YYYY-MM>/<id>_<name>`; the MD5 Drive reports must match the local one, otherwise the upload goes to the Drive trash and no record is written. If the listing lags right after the upload, the check is repeated a couple of times first. Then the record is written (a write that failed but landed counts; a busy writer is retried; the upload is trashed only if the record is still absent, and kept if something else now sits at the record's path), only that file is committed in the vault, and `git push` runs (see "Vault git" below). If the push fails or is rejected (offline, or the remote has newer commits), the record stays committed locally with a warning and the command still succeeds: the vault's background sync (every ~15 min) pushes it later. `--to` defaults to "any device except this one". Pass `--note` with one useful line for the receiver ("yeni logo, 1024px, App Store için"), `--project` when it belongs to a project, and `--account` with the Claude account/plan label if you know it (as `devir` writes it from `get_usage`); the session id is taken from `CLAUDE_CODE_SESSION_ID`. Long uploads: use a 10-minute Bash timeout or run in the background.
- **list**: pulls the vault, then shows transfers waiting for this device (records addressed to it or to any device, not sent by itself, status `bekliyor`). `--all` shows every record with its status; `--json` for exact values.
- **receive**: pulls the vault, downloads to temporary files, verifies every MD5, and only then moves the files into `--dest` (default `receive_dir`, `~/Downloads/aktar`). An existing file is never overwritten: a free name like `logo (2).png` is used instead; `--overwrite` replaces it. A transfer that was already received is skipped; `--again` downloads it again (still under a free name unless `--overwrite` is given too). `--dest` relative paths are taken from the current folder; the record stores absolute paths. If one transfer fails (download, MD5, record write), the others still go through and the command exits 1. The record becomes `alındı` with the device, time and local paths, and is committed and pushed. `receive all` takes everything waiting for this device. A zipped folder arrives as `.zip`: unzip it where the user wants it.
- **cleanup**: lists transfers received more than `--days` ago (default 30). With `--yes` it deletes their Drive files into the Drive trash (forced with `--drive-use-trash=true`; never use `--drive-use-trash=false`) and marks the records `silindi`. Pending transfers are never touched, and only paths of the form `<drive_root>/<YYYY-MM>/<transfer id>_<name>` are ever deleted (anything else in a record is refused).
- **doctor**: checks the config, device name, rclone and its version, the remote, whether the Drive root is listable (or not created yet) and the vault; each problem comes with the next step.

Exit codes: 0 ok (also when only the push failed), 1 error, 2 usage, 3 refused because a file looks like a secret.

## Rules for the agent

1. Before `send`, check the rule above: text → note, project file → project repo, other binary → aktar. Tell the user in one line what you send and to which device.
2. After `send`, say the id and that the other device can take it ("Gönderildi: 20261128-143005-a1b2, Mac'te `aktar receive` ile alınır.").
3. When the session-start notice lists waiting transfers, tell the user in one line at a natural point. Receive when the user wants the file or the current task needs it; the default folder is safe.
4. **Ask before moving a received file into a project folder** (or anywhere outside the receive folder) and before committing it to a repo.
5. **Ask before `cleanup --yes`**: show the dry run first, then run it with the user's OK.
6. Never pass `--allow-sensitive` on your own; never put secrets in `--note`.
7. If something fails, run `doctor` and follow its hint; don't edit the rclone config or tokens yourself.

**Vault git.** aktar never rebases, stashes or resets the vault, and commits only its record files. `send`, `list`, `receive` and `cleanup` start with `git fetch` + `git merge --ff-only @{u}`: unrelated local edits stay as they are, and when local edits touch files the remote changed, or local commits are not pushed yet, the fast-forward is refused without touching anything; aktar then goes on with the local copy and warns that newer records may not be visible yet. While another git operation runs (`index.lock`, a rebase, merge, cherry-pick or revert) or without an upstream, the update is skipped with a warning. After committing a record it only runs `git push`; a rejected push is left to the vault's background sync.

The session-start notice reads the local vault copy before your start-of-session `git pull`, so a transfer sent minutes ago may only show up after the pull: when the user mentions the other device, run `list` (it pulls).

## Records in the vault

One note per transfer: `<vault>/aktarim/<YYYY-MM>/<id>_<name>.md` (`records_dir` changes the folder). JSON frontmatter like the vault's other notes: `kind: "note"`, `type: "aktarım"`, `title`, `transfer_id`, `status` (`bekliyor` / `alındı` / `silindi`), `sender` (`device`, optional `account`, `session`), `to` (a device or `any`), `project`, `note`, `files` (`name`, `size`, `md5`, `drive_path`, `drive_id`, `zipped_from` for a zipped folder), `created`, `received` (`device`, `at`, `paths`, ...), `deleted`, `visibility: "internal"`, `updated`. The body is a short Turkish summary generated from the frontmatter and rewritten on every update: don't hand-edit records. Text is normalized to NFC when read (macOS can write NFD). When the vault has `beyin.py`, records are written with `beyin note-edit` (expected hash, retried on a conflict), like the other agents' notes; otherwise directly (`"vault_writer": "direct"` forces that).

## First-time setup (once per device)

1. **rclone**: Windows `winget install Rclone.Rclone` (then open a new terminal), macOS `brew install rclone`.
2. **Your own Google OAuth client** (rclone's shared client is being retired during 2026): in Google Cloud enable the Drive API and create an OAuth client of type "Desktop app" (rclone docs, "Making your own client_id"). Save the client secret in a password manager: Google shows it only once. Use **the same client ID on every device**: with `drive.file` (rclone sees only files it created itself) a device sees only uploads made through the same client.
3. **Publish the app "In production"**, or its refresh tokens expire after 7 days. Google's Auth Platform keeps "Publish app" disabled until Branding has homepage, privacy policy and terms URLs on a domain listed under Authorized domains. If publishing stays blocked: keep it in Testing, add your Google account as a test user, and run `rclone config reconnect gdrive:` on each device when the token expires (about weekly; `doctor` and failing commands say so).
4. **Drive remote** on each device: `rclone config create gdrive drive client_id=<id> client_secret=<secret> scope=drive.file` (a browser opens to sign in; name it `gdrive` or set `"remote"`). `scope=drive` with a `root_folder_id` also works if every device points at the same folder. An existing remote on the shared client: `rclone config update gdrive client_id=<id> client_secret=<secret>`, then `rclone config reconnect gdrive:`; uploads made with the old client become invisible under `drive.file`, so start with an empty `drive_root`. The token stays in rclone's own config on that device: never copy it into this repo, the vault or a note. **Windows:** keep the config at `~/.config/rclone/rclone.conf` (`%USERPROFILE%\.config\rclone\rclone.conf`), not under `%APPDATA%`: the Microsoft Store Python virtualizes `%APPDATA%` for the programs it starts, so rclone run by aktar would not find the remote ("didn't find section in config file"). `rclone config file` shows which file is used.
5. **Don't create the Drive folder by hand.** With `drive.file`, rclone cannot see a folder made in the Drive web UI; let the first `send` create `claude-aktar` (or your `drive_root`). With `root_folder_id`, every device must point at the same folder.
6. **Local config**: `aktar.sh init --device pc --devices pc,mac` on the PC, `aktar.sh init --device mac --devices pc,mac` on the Mac. It writes `~/.claude/aktar/config.json` (example: `config.example.json` next to this file). Keys: `device` (this device's name, required), `devices` (all names, optional: catches `--to` typos), `remote` (default `gdrive`), `drive_root` (default `claude-aktar`), `vault` (default `$SECOND_BRAIN_DIR`, else `~/second_brain`, else `C:\second_brain` on Windows), `records_dir` (default `aktarim`), `receive_dir` (default `~/Downloads/aktar`), `rclone` (path, only if it is not found on PATH or in the usual install folders), `vault_writer` (`auto` / `beyin` / `direct`).
7. **`aktar.sh doctor`** until it says ready (it also warns when the remote still uses rclone's shared client), then a test: send a small file from one device and receive it on the other.

The session-start notice comes from the `vault-live` SessionStart hook (installed by `install.sh` when a vault exists); it is local only (no network, no git), reads only the newest three month folders within a fraction of a second (`list` reads everything), and is silent until aktar is set up on the device.
