# yadaumur-skills

A personal set of [Claude Code](https://docs.claude.com/en/docs/claude-code) skills, four lean subagents and three hooks, published as-is. They are what I use every day, not a polished product: read them, take what is useful, adapt the rest.

- **Skills:** `agent-budget`, `usage-limits`, `codex`, `vault-live`, `devir`, `aktar`, `bulut`, `disk-cleanup`
- **Third-party skills (vendored):** `ai-search-visibility`, `best-of-list-inclusion`, `seo-content-brief`, `seo-content-qa`, `title-meta-ctr`, from [RomeoSEO/seo-skills](https://github.com/RomeoSEO/seo-skills) (MIT)
- **Agents:** `coder`, `scout`, `reviewer`, `researcher`
- **Hooks:** the agent-budget guard (PreToolUse), the vault-live checkpoint hooks (Stop, SessionStart) and the disk-cleanup reminder (SessionStart, UserPromptSubmit; macOS only)

Two of the skills, `vault-live` and `devir`, are built around my own notes vault (a Git-synced Markdown "second brain") and its private `beyin.py` CLI (`note-read`, `note-edit`, `receipt`, `sync`, `context`). That CLI is not part of this repo, so those two are a reference for building something similar, not plug-and-play. `aktar` also keeps its records in that vault, but it only needs a Git-synced folder of Markdown notes (it uses `beyin.py` when it is there and writes the notes directly otherwise). The other skills and the agents work on their own.

I work in Turkish, so some example lines in the skills (status lines, templates, trigger phrases) are Turkish. Where they define the output the skill should produce, they are kept as they are.

## Requirements

- Claude Code (the desktop app's Code tab gives `usage-limits` and `agent-budget` the live limit numbers; the terminal `claude` works with fewer features)
- Bash: macOS bash 3.2+ or Git Bash on Windows
- Python 3.9+, standard library only (Windows: `py -3`; macOS: `/opt/homebrew/bin/python3` or any `python3` >= 3.9)
- Optional: Node.js 18+ and the Codex CLI with a ChatGPT login (for `codex` and the Codex half of `usage-limits`)

## Install

```bash
git clone https://github.com/ShortsAlpha/yadaumur-skills.git claude-skills
bash claude-skills/install.sh            # or: bash claude-skills/install.sh --no-codex
```

`install.sh` works from wherever the repo is cloned. It:

1. links each `skills/<name>` folder to `~/.claude/skills/<name>` (symlink on macOS, junction on Windows);
2. links `agents/` to `~/.claude/agents`;
3. installs the vault-live hooks into `~/.claude/settings.json`, but only when a vault with `beyin.py` is found (same lookup as the hook: `$VAULT_LIVE_VAULT`, else `$SECOND_BRAIN_DIR`, else `~/second_brain`, else `C:\second_brain` on Windows); otherwise it skips them with a one-line message;
4. always installs the agent-budget guard hook into `~/.claude/settings.json` (it does not need a vault);
5. on macOS only, installs the disk-cleanup reminder hook into `~/.claude/settings.json` (elsewhere it prints a skip line);
6. optionally makes sure the Codex CLI is installed and logged in and installs OpenAI's official Claude Code plugin (`codex@openai-codex`). This step never fails the install: it is skipped with a message when npm or the `claude` CLI is missing, or with `--no-codex`.

It is idempotent: a second run changes nothing. Links that point somewhere else (for example to an older checkout) are re-pointed to this clone. A real folder with content at `~/.claude/skills/<name>` or `~/.claude/agents` is never deleted: the script warns and skips it. Because the skills are linked, `git pull` in the clone updates them in place; start a new Claude Code session afterwards.

## Skills

### agent-budget

Decides, before and during multi-step work, how much quota a job may use and which model and effort each subagent gets (Haiku / Sonnet / Opus, low to xhigh), from the live Claude and Codex limits and the burn rate. Classifies the budget as Green / Yellow / Red by "pace gap" (used % minus elapsed % of each window), estimates the job size, picks model and effort per subagent from a table, and reports the plan in one line or asks when the budget is tight. A tight budget brings a warning or a question, never an automatic switch to cheaper models: those are used only when the user asks to save quota. It also holds the work-mode rules: once per session, right before the first code change, it asks whether to work solo (the main agent does it itself) or as a team (the main agent delegates code work to the lean agents and reads their reports). And it says how to write briefs for each model.

- **Triggers:** the start of any task that will spawn subagents, run a workflow or a big Codex/image batch, or take more than a few minutes; again before each new wave of subagents.
- **Depends on:** `usage-limits`; `devir` for the handoff threshold; optionally `codex` for offloading.
- **Hook:** `scripts/agent_guard.py` (see Hooks).
- Optional calibration log: `calibration-<hostname>.log` next to the skill. It is per-device local data (one file per machine, appended after big jobs) and is gitignored, so it never leaves the device.

### usage-limits

Reads the live subscription limits: Claude (5-hour, weekly all-models, weekly per-model windows, extra usage) through the desktop app's `get_usage` tool, and Codex (5-hour and weekly windows, reset credits) through the Codex app-server (`scripts/codex-limits.sh`, read-only, spends no usage).

- **Triggers:** questions about limits/usage/quota, and before heavy work; other skills call it for pacing.
- **Depends on:** the Claude desktop app for Claude limits; Node.js 18+ and a logged-in Codex for Codex limits.

### codex

Uses OpenAI Codex as a sub-agent (second opinions, adversarial review, parallel research, contained implementation) and generates images with Codex's built-in image tool, through the user's ChatGPT login (no API key). `scripts/codex-run.sh` finds the CLI on PATH or inside the ChatGPT/Codex desktop app; `scripts/codex-image.sh` generates one image.

- **Triggers:** "ask Codex/GPT", a second opinion from another model, or an image from ChatGPT/OpenAI.
- **Depends on:** the Codex CLI (npm `@openai/codex` or the desktop app) logged in with ChatGPT.

### vault-live

Keeps a Markdown notes vault current during very long sessions: checkpoint the project's version/branch note, project card and receipts at milestones (meaningful commit, feature done, decision, release, user correction), and whenever its hook says a checkpoint is due or the context was just compacted.

- **Triggers:** any session working on a project that has (or should have) a card in the vault.
- **Depends on:** the vault and its `beyin.py` CLI (not included). Vault location: `$SECOND_BRAIN_DIR`, else `~/second_brain`, else `C:\second_brain` on Windows (`VAULT_LIVE_VAULT` overrides it for the hook). It expects the vault layout described in its `SKILL.md` (Turkish folder names such as `projects/<folder>/`, `📥 000-Inbox/`).
- **Hooks:** Stop and SessionStart (see Hooks).

### devir

"Devir" is Turkish for handover. Writes one handoff note per project in the vault when a Claude limit is about to run out, when switching account or device, or when the context is nearly full; a new session picks it up and continues. Also sends a push notification when a decision is needed or a long job finished.

- **Triggers:** the agent-budget handoff threshold, a near-full context, or the user saying they are switching ("devir", "devret", ...).
- **Depends on:** the same vault and `beyin.py` CLI as `vault-live`; the vault-live SessionStart hook points new sessions at an open handoff note.

### aktar

"Aktar" is Turkish for transfer. Sends binary files (a generated logo, a render, a screenshot, a folder as zip) to the user's other device through their own Google Drive with [rclone](https://rclone.org), and records each transfer as a small note in the Git-synced vault; the agent on the other device sees the record, downloads the file and verifies its MD5. Text and decisions stay vault notes, files that belong to a project go into its git repo, and binaries never go into the vault.

```bash
bash ~/.claude/skills/aktar/scripts/aktar.sh send <path...> [--to DEVICE] [--project NAME] [--note TEXT]
bash ~/.claude/skills/aktar/scripts/aktar.sh list [--all] | receive <id|all> [--dest DIR] [--again] [--overwrite]
bash ~/.claude/skills/aktar/scripts/aktar.sh cleanup [--days 30] [--yes] | doctor | init --device NAME
```

`send` refuses files that look like secrets (`.env*`, keys, certificates, credential/token files, private-key contents) unless `--allow-sensitive`, uploads to `<remote>:<drive_root>/<YYYY-MM>/<id>_<name>`, and writes the record only after the MD5 Drive reports matches; then it commits only that record in the vault and pushes. aktar never rebases, stashes or resets the vault: it updates it with `git fetch` + `git merge --ff-only` (skipped while another git operation runs; refused without touching anything when local edits clash or history diverged), and a rejected or offline push only warns and is left to the vault's background sync. `receive` pulls the vault, verifies every MD5 before saving, never overwrites an existing file without `--overwrite` (`--again` downloads an already received transfer again), and marks the record received; when the vault cannot be fast-forwarded and the transfer is only on the vault's remote, it says the vault is behind and why. `cleanup` is a dry run unless `--yes`, and only moves the Drive files of transfers received more than N days ago to the Drive trash, and only paths that transfer itself uploaded. Records live in `<vault>/aktarim/<YYYY-MM>/` with JSON frontmatter (`status`: `bekliyor` / `alındı` / `silindi`). Settings are machine-local in `~/.claude/aktar/config.json` (`device`, `devices`, `remote`, `drive_root`, `vault`, `records_dir`, `receive_dir`, `rclone`, `vault_writer`, `notice_fetch_s`; see `config.example.json`). Each device configures its own rclone remote with your own Google OAuth client (rclone's shared client is being retired during 2026), the same client ID on every device: `rclone config create gdrive drive client_id=… client_secret=… scope=drive.file`. Publish the app "In production" (Google requires homepage, privacy and terms URLs on an authorized domain first), or keep it in Testing and run `rclone config reconnect gdrive:` when the 7-day token expires. Switching a remote to a new client (`rclone config update` + `reconnect`) hides earlier uploads under `drive.file`, so start with an empty `drive_root`. `doctor` warns about a remote without its own client and points expired tokens to `reconnect`. On Windows keep the config at `~/.config/rclone/rclone.conf` (the Microsoft Store Python virtualizes `%APPDATA%` for child processes, so rclone started by aktar would miss `%APPDATA%\rclone\rclone.conf`); `rclone config file` shows which file is used. The skill never creates remotes or touches credentials.

- **Triggers:** "Windows'a at", "Mac'e gönder", "diğer cihaza aktar", "Drive üzerinden öbür cihaza at", a file the user needs on the other device, and the session-start notice about waiting transfers.
- **Depends on:** rclone with a Google Drive remote on each device, git, and a Git-synced notes vault; optional `beyin.py` for writing the notes.
- **Hook:** none of its own; the vault-live SessionStart hook lists transfers waiting for this device (see Hooks).

### bulut

"Bulut" is Turkish for cloud. A permanent file depot on the user's own Google Drive (`<remote>:<root>/<Product>/<Topic>/[<YYYY-MM-DD>/]<files>`, root `Claude` by default) that agents drop files into and the user browses later in the Drive app: `ls` the tree, `put <paths...> --to MyApp/Screenshots [--batch LABEL | --flat] [--overwrite]`, `get`, `link`, `doctor` (all with `--json`). Folder names are matched case-, diacritic- and whitespace-insensitively and reused (duplicates are refused, never guessed), every upload and download is MD5-verified, a remote file with the same MD5 is skipped and a different one gets a free name (`--overwrite` replaces it in place and Drive keeps the old revisions forever), a name another session takes meanwhile is never replaced, secrets are refused as in `aktar`, and nothing is ever deleted: the only thing bulut removes is a file it just created whose MD5 did not match, and that goes to the Drive trash (every rclone call carries `--drive-use-trash=true`). No vault records: Drive is the source of truth. It reuses `aktar`'s scripts and rclone remote (`~/.claude/bulut/config.json` optional: `root`, `remote`, `rclone`, `get_dir`).

### disk-cleanup

macOS only. Finds what coding agents and dev tools leave on the disk, shows it, and deletes only what the user approves. `scripts/disk-cleanup.sh scan` is read-only: it measures a catalog of targets and groups them by tier. **A** is cache that comes back by itself (Xcode DerivedData of deleted or long-unbuilt projects, XCTest clones, unavailable simulators, old device support files, SwiftUI previews, CoreSimulator caches, SwiftPM, CocoaPods, Homebrew, npm, pnpm, Yarn, Bun, pip, uv, Go, Gradle, node-gyp and Electron caches, old Claude Code temp folders). **B** can be rebuilt but costs real time or is a judgment call (DerivedData of recent projects, simulator runtimes no device uses, Playwright/Puppeteer browsers, Hugging Face models, `node_modules`/`.next`/`Pods`/`.build`/`target`/`.venv` and similar folders of projects with no activity for 30 days, stale agent worktrees under `<repo>/.claude/worktrees/`). A project is the folder that holds the artifact and its marker file (`package.json`, `Podfile`, `Cargo.toml`, ...); a `project_roots` entry itself is never one. Its activity is the newest file anywhere in its source tree plus the repo's git activity, including linked worktrees. Inside a git repo a folder is listed only when git ignores it and it holds no tracked file. Outside git, `build` is listed only next to an `*.xcodeproj`, `*.xcworkspace` or `build.gradle*`, because an npm project's `build/` can hold real sources. A worktree is removed only when it has no uncommitted changes and no git-ignored files other than build artifacts. **C** does not come back or belongs to another app (Xcode archives, runtimes still in use, Claude Code transcripts, Codex sessions, the Trash, files of 1 GB or more in Downloads older than 30 days); the Claude desktop VM and Time Machine local snapshots are listed for information only. Each scan also shows which items grew since the last scan and how free space changed since the last scan or cleanup. A scan takes at most about 2.5 minutes; a size not finished in time is shown as a lower bound.

```bash
bash ~/.claude/skills/disk-cleanup/scripts/disk-cleanup.sh scan [--json] [--include-active]
bash ~/.claude/skills/disk-cleanup/scripts/disk-cleanup.sh clean <id>... [--yes] [--permanent]   # dry run without --yes
bash ~/.claude/skills/disk-cleanup/scripts/disk-cleanup.sh status | snooze [--days N] | config
```

`clean` without `--yes` prints the exact paths and commands. With `--yes` it uses only ids from a scan younger than 24 hours. Before deleting, it checks each path again: the path must still match its rule, sit inside the home folder (temp items: inside `$TMPDIR/claude` or one of the user's own `/private/tmp/claude*` folders), and be neither protected nor excluded. On macOS, paths are compared case-insensitively and Unicode-normalised, and relative `exclude` / `project_roots` entries are taken from the home folder. Links are removed as links. Items are skipped while Xcode, the Simulator or their tool is running. When the tool is installed, its own command is used (`brew cleanup`, `npm cache clean`, `xcrun simctl`, `git worktree remove`). Tier C also needs `--permanent`, whether the item was C in the scan or is C now. The real gain is measured as the change in free space, because `du` counts APFS clones twice. Settings live in `~/.claude/disk-cleanup/config.json`: `interval_days` 7, `min_free_gb` 25, `min_free_pct` 10, `critical_free_gb` 10, `nag_hours` 20, `critical_nag_hours` 2, `stale_days` 30, `project_roots` (default: whichever of `~/Developer`, `~/Projects`, `~/code`, `~/src`, `~/dev`, `~/repos` exist), `exclude` (paths never touched) and `hide` (item ids never listed).

- **Triggers:** the hook's "storage check due" note, the user asking about disk space, or a "No space left on device" error.
- **Depends on:** macOS; Xcode command line tools for the simulator items; each package manager only for its own command (without it, the cache folder is removed directly).
- **Hook:** SessionStart and UserPromptSubmit (see Hooks).

### Third-party SEO skills (RomeoSEO)

Five skills vendored from [RomeoSEO/seo-skills](https://github.com/RomeoSEO/seo-skills) at commit `d02c9dd` (MIT, Copyright (c) 2026 Kourosh Ghaffari; each folder carries the upstream `LICENSE`). They are Markdown only, no scripts. The text is upstream's, with one added note at the end of each `SKILL.md` saying where it came from and that the library's other skills are not installed here.

| Skill | What it does |
|---|---|
| `ai-search-visibility` | Runs a buyer prompt set on AI answer engines, measures mention and citation rates, and routes the fixes |
| `best-of-list-inclusion` | Finds the third-party "best X" lists AI engines cite, scores them, and drafts factual pitches and corrections for a human to send |
| `seo-content-brief` | Turns a chosen opportunity into a brief a writer can follow and QA can fail a draft against |
| `seo-content-qa` | Scores a draft against its brief out of 40, with critical-fail checks and a PASS/FAIL verdict |
| `title-meta-ctr` | Finds pages with impressions but weak clicks in Search Console and writes title/meta variants with a 28-day test plan |

Each was read in full before it was added: no instructions aimed at the agent beyond the task, no required paid service (the DataForSEO sections are optional and ask for the user's OK before any paid call), and their ground rules reject spam tactics. To update one, copy the new upstream `SKILL.md` over it, read the diff, and keep the note.

## Agents

Lean subagent definitions in `agents/`, linked as `~/.claude/agents`. Each loads only the tools it needs, so it starts with a much smaller context than `general-purpose`.

| Agent | Role | Tools | Default |
|---|---|---|---|
| `coder` | writes and edits code/scripts from a self-contained brief, runs the relevant tests | Read, Edit, Write, Glob, Grep, Bash, PowerShell | opus · high |
| `scout` | read-only search and summaries of code, files, logs | Read, Glob, Grep, Bash, PowerShell | opus · high |
| `reviewer` | independent check of another agent's work: diff, tests, bugs | Read, Glob, Grep, Bash, PowerShell | opus · xhigh |
| `researcher` | web and documentation research with sources | WebSearch, WebFetch, Read, Grep, Glob | opus · high |

`agent-budget` passes an explicit model and effort on every spawn; the frontmatter defaults are only a fallback.

## Hooks

The hooks are written into `~/.claude/settings.json` by their own installers, which `install.sh` calls: the guard always, the vault-live hooks only when a vault with `beyin.py` exists, the disk-cleanup hook only on macOS. They call the scripts through the `~/.claude/skills/...` links, so they follow the clone. All of them fail open: any error allows the action silently. Existing hooks from other tools are left alone, and a backup of `settings.json` (`settings.json.agent-guard.bak` / `settings.json.vault-live.bak` / `settings.json.disk-cleanup.bak`) is written before a change.

**Agent-budget guard** (`PreToolUse`, matcher `Agent|Task|Workflow`): denies a subagent spawn without an explicit `model`, a Fable model unless the user's latest message asks for Fable, a fork while the main session runs on Fable, and a workflow script that puts an agent on Fable.

```bash
AGENT_GUARD_OFF=1                                                        # emergency switch: allow everything
bash ~/.claude/skills/agent-budget/scripts/agent-guard.sh status
bash ~/.claude/skills/agent-budget/scripts/agent-guard.sh uninstall-hook
```

**vault-live** (`Stop`, `SessionStart`): counts new commits and active working minutes per project since the last `mark`; at 3 commits or 90 active minutes with changes it stops the turn once with "vault checkpoint due". After a compaction it asks for a checkpoint; on startup it points at an open handoff note and, in any folder, lists file transfers waiting for this device (skill `aktar`; silent until aktar is set up). For that it runs a short read-only `git fetch --no-write-fetch-head` in the vault (git 2.29+; at most 1.5 s, `notice_fetch_s` in aktar's config, `0` = off; the whole notice within 2 s; a slower fetch finishes in the background; never a merge, never a credential prompt) and reads the records of both the working tree and the vault's upstream branch, so a transfer pushed a minute ago shows up before the vault's own sync pulls it. It ignores the vault itself, the home folder, scratch folders and subagents. Non-git folders count as projects only under the `roots` listed in `~/.claude/vault-live/config.json` (e.g. `{"roots": ["~/code"]}`; thresholds can be set there too). State is machine-local in `~/.claude/vault-live/`.

```bash
bash ~/.claude/skills/vault-live/scripts/vault-live.sh status
bash ~/.claude/skills/vault-live/scripts/vault-live.sh uninstall-hooks
```

**disk-cleanup** (`SessionStart`, `UserPromptSubmit`; macOS only): reads only the free space and the state file, never scans. It adds a "storage check due" note to the context when the last scan or cleanup is `interval_days` old or free space is below `min_free_gb` / `min_free_pct`. The note tells the agent to finish the current request first and then offer the skill. It stays quiet while snoozed, and at most once per `nag_hours` across all sessions. Below `critical_free_gb` it ignores the snooze, repeats every `critical_nag_hours` and asks the agent to tell the user right away. It ignores `SessionStart` after a compaction. State is machine-local in `~/.claude/disk-cleanup/`.

```bash
bash ~/.claude/skills/disk-cleanup/scripts/disk-cleanup.sh status
bash ~/.claude/skills/disk-cleanup/scripts/disk-cleanup.sh uninstall-hook
```

## Uninstall

```bash
bash ~/.claude/skills/agent-budget/scripts/agent-guard.sh uninstall-hook
bash ~/.claude/skills/vault-live/scripts/vault-live.sh uninstall-hooks
bash ~/.claude/skills/disk-cleanup/scripts/disk-cleanup.sh uninstall-hook   # macOS
# then remove the links (only the links, not their targets):
#   macOS:   rm ~/.claude/skills/{agent-budget,aktar,bulut,codex,devir,disk-cleanup,usage-limits,vault-live,ai-search-visibility,best-of-list-inclusion,seo-content-brief,seo-content-qa,title-meta-ctr} ~/.claude/agents
#   Windows: in PowerShell, (Get-Item -Force <link>).Delete() for each of them
```

## Tests

```bash
# from the repo root; Windows: py -3 instead of python3
python3 skills/agent-budget/scripts/test_agent_guard.py
python3 skills/vault-live/scripts/test_vault_live.py
python3 skills/aktar/scripts/test_aktar.py
python3 skills/bulut/scripts/test_bulut.py
python3 skills/disk-cleanup/scripts/test_disk_cleanup.py
```

The suites use temporary folders only; they never touch the real `~/.claude`, `settings.json` or vault. The disk-cleanup suite runs against a synthetic home with fake free space and never runs `xcrun`, `brew` or `npm` (git runs only on temporary repos). Its test-only environment overrides take effect only with `DISK_CLEANUP_TEST=1`. The aktar suite uses a fake rclone and temporary git clones of a bare repository (so commit, pull and push run for real); when rclone is installed it also runs one round trip through rclone's local backend with a temporary rclone config, never the user's remotes or Drive.

## Known limits

- `vault-live` and `devir` need the author's private vault tooling (`beyin.py`) and vault layout; without them they are documentation of an approach, not working tools.
- The skills assume the Claude desktop app for live Claude limits; in the terminal they fall back to asking you to run `/usage`.
- Model names in the skills (Opus, Sonnet, Haiku, Fable) and their rules reflect my own setup at the time of writing.
- The agent guard's Fable override is a plain text match: a negation ("don't use Fable") also unlocks it. Workflows that call `agent()` through an alias are not recognised.
- `install.sh` is tested on Windows (Git Bash) and written for macOS bash 3.2; Linux should work but is untested.
- `aktar` has been tested with a fake rclone and with rclone's local backend on Windows, not yet against a real Google Drive or on a Mac.
- `bulut` has been tested with rclone's local backend (plus a wrapper that fakes Drive ids and corrupted transfers) and against a real Google Drive on Windows (folder creation, re-upload skip, rename on conflict, case-insensitive folder reuse, `ls`, `get`, `link`); not yet on a Mac, and concurrent puts from two devices only in the local tests.
- `disk-cleanup` has so far been tested only with synthetic fixtures on Windows, not on a real Mac. Its `du` sizing, the `xcrun simctl` / `brew` / `npm` / `tmutil` commands, the process check and the Full Disk Access cases still need checking on a real Mac.

## License

MIT, see [LICENSE](LICENSE). The five vendored SEO skills are MIT too, under their own copyright: see the `LICENSE` file in each of their folders.
