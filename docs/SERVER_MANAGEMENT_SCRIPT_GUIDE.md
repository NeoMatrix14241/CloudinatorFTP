# 🖥️ manage.sh — Server Management Script Guide

**Last Updated**: 2026-10-22
**Works on**: Windows (Git Bash), Linux, and Android (Termux)
**Checked against**: `manage.sh` itself (commands, menu numbers, and behaviour below are read from the script, not from memory)

`manage.sh` runs the Cloudinator server in the **background** so your terminal stays free, and gives you one entry point for the maintenance utilities (users, config, SMB, share links, version engine, SRI hash checking, the automated quality checks, the folder-tree and route-snapshot tools, and so on).

## 📋 Table of Contents

1. [Quick Start](#quick-start)
2. [Platform Notes (Windows / Linux / Termux)](#platform-notes)
3. [Server Commands](#server-commands)
4. [Log Commands](#log-commands)
5. [Utility Commands](#utility-commands)
6. [Quality Assurance Commands](#quality-assurance-commands)
7. [Developer Tools Commands](#developer-tools-commands)
8. [security.txt Command](#securitytxt-command)
9. [Interactive Menu](#interactive-menu)
10. [Files and Folders It Uses](#files-and-folders-it-uses)
11. [How Background Mode and Ctrl-C Work](#how-background-mode-and-ctrl-c-work)
12. [How `stop` Works](#how-stop-works)
13. [WebDAV Is a Separate Process](#webdav-is-a-separate-process)
14. [Environment Variables: PYTHON and STOP_GRACE_SECS](#environment-variables-python-and-stop_grace_secs)
15. [Troubleshooting](#troubleshooting)

---

## Quick Start

Run everything from the project folder (the one that contains `manage.sh`).

```bash
chmod +x manage.sh          # once (or run it as: bash manage.sh <command>)
./manage.sh                 # dashboard: what is running + quick commands
./manage.sh start server    # start the production server in the background
./manage.sh status          # PID, uptime, last 5 log lines
./manage.sh logs server -f  # follow live logs (Ctrl-C detaches, server keeps running)
./manage.sh stop            # stop it
```

Running `./manage.sh` with no arguments is the same as `./manage.sh dashboard`. `./manage.sh help` prints the full built-in command list, and an unknown command prints an error followed by that same help text.

---

## Platform Notes

The script detects where it is running and adjusts. You do not have to tell it.

| | Windows | Linux | Android (Termux) |
|---|---|---|---|
| **Shell** | Git Bash (the script detects `msys`/`cygwin`) | bash | bash |
| **Stopping the server** | Graceful request through a stop file, then `taskkill //F //T` on the whole process tree if it has not exited within `STOP_GRACE_SECS` (default 45 s) | The same stop file, plus a `SIGTERM` for the production server, then `kill -9` on the process group after `STOP_GRACE_SECS` | Same as Linux |
| **Uptime in `status`** | Shows just `running` | Real uptime from `ps` | Real uptime from `ps` |
| **Port sweep for orphaned WebDAV** | Uses `netstat` | Uses `lsof` **if it is installed** (skipped silently otherwise) | Same as Linux, so it needs `lsof` |
| **`termux-setup`** | Explains it is Android-only and points to `pip install -r requirements.txt` | Explains it is Android-only and points to `LINUX_DEPLOYMENT.md` | Runs `termux_setup.sh` |
| **`update-modules`** | Relaunches itself as Administrator (UAC prompt) and adds a Windows Defender exclusion for your Python folder | Runs normally | Runs normally |

Termux is detected by the folder `/data/data/com.termux` or the `termux-setup-storage` command.

> 💡 **Windows:** run it from **Git Bash**, not PowerShell or `cmd`. The script is a bash script.

---

## Server Commands

Only **one** server can run at a time (production *or* dev). Trying to start the other one shows which is running and how to stop it.

| Command | What it does |
|---|---|
| `./manage.sh start server` | Start `prod_server.py` (Hypercorn) in the background |
| `./manage.sh start dev_server` | Start `dev_server.py` (Quart) in the background |
| `./manage.sh stop` | Ask the running server to shut down gracefully, force it after `STOP_GRACE_SECS` (default 45), then clean up WebDAV and the Version Engine (see [How `stop` Works](#how-stop-works)) |
| `./manage.sh restart` | Stop and start again whichever server is running |
| `./manage.sh restart-webdav` | Restart **only** WebDAV, without touching the main server |
| `./manage.sh status` | Shows both servers as running/stopped, PID, uptime, log file name, and the last 5 log lines |

Details worth knowing:

- **Start** waits about 0.8 seconds and checks the process is still alive. If it died right away it prints `crashed immediately` and tells you to run `python prod_server.py` (or `dev_server.py`) in the foreground to see the real error.
- **Start** first cleans up any leftover WebDAV process from a previous crash, so a stale one cannot block the ports.
- **Stop** is graceful first: the server gets the same shutdown as a first Ctrl+C and stops its helpers itself, so a stop can take several seconds; it is forced only after `STOP_GRACE_SECS`. Details in [How `stop` Works](#how-stop-works).
- **Restart** needs a server to be running. If none is, it tells you to use `start` instead. It is `stop`, a 0.5 second pause, then `start` of the same server, so it waits for the graceful shutdown too.
- **restart-webdav** needs a running server and a WebDAV PID file. It kills the WebDAV process and waits up to about 10 seconds for the server's own watchdog to respawn it, then reports the new PID. Use it to recover a stuck WebDAV listener (for example after a large cancelled download) without disconnecting web users.

---

### Startup messages are not shown in background mode

`start` runs the server detached with its console output thrown away. Startup banners that the code `print()`s (for example the WebDAV HTTPS line that tells you where to fetch the certificate) **do not appear** when you use `./manage.sh start server`. To see them, run the server in the foreground instead:

```bash
python prod_server.py     # or: python dev_server.py
```

What does reach the log files is whatever goes through the app's logger (request timing, errors, protocol events, uncaught exceptions). The certificate itself is always at `db/webdav.crt`, and on a default install it can also be downloaded from `https://HOST:8443/webdav.crt`.

---

## Log Commands

| Command | What it does |
|---|---|
| `./manage.sh logs` | Last 50 lines of the running server's log |
| `./manage.sh logs server` | Last 50 lines of the production log |
| `./manage.sh logs dev_server` | Last 50 lines of the dev log |
| `./manage.sh logs server -f` | Follow live (shows the last 20 lines first, then new lines as they arrive) |
| `./manage.sh logs dev_server -f` | Same for the dev server |
| `./manage.sh clean-logs` | List log files with sizes, then delete them after a `y` confirmation |

- With no server named, `logs` uses the one that is running. If none is running, it asks you to name one.
- **Ctrl-C while following** detaches you and leaves the server running. It works the same on Windows, Linux, and Termux.
- `clean-logs` deletes every `*_server_*.log` file **except** the current log of a running server. Anything other than `y` cancels.
- If today's log does not exist yet, `logs` just says no log file was found.

---

## Utility Commands

Utilities run in the **foreground** and are safe to use while the server is up. Any extra arguments you add are passed straight to the script. Ctrl-C cancels the utility and returns you to your prompt.

| Command | Runs | Purpose |
|---|---|---|
| `version-manage` | `tools/version_manage.py` | Version Engine: list, restore, delete file versions, shrink the WAL file, object-compression tools (no arguments opens its own menu) |
| `purge-versions` | `tools/purge_missing_versions.py` | Version Engine: free the storage of versions whose file no longer exists on disk. No arguments on a terminal: its own menu (1 report, 2 soft-delete, 3 soft-delete and free now, 4 undo, 5 minimum age, 6 scope check, 7 `--force`, 8 exit; asks before changing anything; the report reconciles database rows, files on disk and the tracked folder). Arguments keep the command line: `--menu` (the menu with starting settings), `--report` never asks, `--apply [--yes]`, `--free-now` (skip the 24 h grace), `--min-age-days N` (default 30), `--force` (also files on an unavailable drive, share or tracked folder), `--undo <file>.json` |
| `setup-smb` | `tools/smb_setup.py` | One-time SMB setup (see `SMB_PROTOCOL_DEPLOYMENT.md`) |
| `kick-sessions` | `tools/kick_sessions.py` | Force logout of every active session (server must be running) |
| `config` | `config.py` | Interactive configuration (see `CONFIG_PY_REFERENCE.md`); Version Engine > Engine settings > 13 edits the Version Engine compression settings (5.47.7) |
| `manage-users` | `tools/manage_users.py` | Manage user credentials |
| `reset-db` | `tools/reset_db.py` | Reset the database |
| `setup-storage` | `tools/setup_storage.py` | Configure storage |
| `update-modules [-y]` | `setup_pymodules.sh` | Update Python packages (alias: `setup-modules`) |
| `revoke-shares` | `tools/revoke_sharing.py` | Share link management |
| `validate-sri [--fix]` | `tools/sri_validator.py` | Check (or repair) the Subresource Integrity hashes in the templates |
| `termux-setup` | `termux_setup.sh` | First-time setup, Android/Termux only |

When a utility finishes, the script prints whether it finished, was interrupted (Ctrl-C), or exited with an error code.

### version-manage

Per the script's built-in help:

```bash
./manage.sh version-manage                                   # interactive menu (option 7 = object compression)
./manage.sh version-manage list                              # every tracked file + version count
./manage.sh version-manage list <path>                       # one file's version history
./manage.sh version-manage restore <id> <dest>               # restore a version
./manage.sh version-manage restore <id> <dest> --overwrite   # replace an existing file
./manage.sh version-manage delete <id>                       # permanently delete a version
./manage.sh version-manage delete <id> --run-gc-now
./manage.sh version-manage wal                               # sizes of the database, -wal and -shm files (changes nothing)
./manage.sh version-manage wal --checkpoint                  # shrink the -wal file (PRAGMA wal_checkpoint(TRUNCATE))
./manage.sh version-manage wal --checkpoint --if-larger-mb 64 --timeout 30
./manage.sh version-manage compress --probe                  # READ-ONLY: what would zstd save on the real object store?
./manage.sh version-manage compress --probe --samples 200 --seconds 600 --busy-percent 25
./manage.sh version-manage compress --status                 # READ-ONLY: compressed so far, backlog, thread state
./manage.sh version-manage compress --sweep                  # remove raw copies whose compressed copy verifies
./manage.sh version-manage compress --verify                 # hash-check every compressed object (changes nothing)
./manage.sh version-manage compress --decompress             # the way back: every object a raw file again
```

`--overwrite` and `delete` ask you to type a confirmation phrase.

**`wal`** (5.45.1; also option 6 of the `version-manage` menu, which asks before it runs the checkpoint). SQLite keeps the changes of `version_engine.sqlite3` in a side file, `version_engine.sqlite3-wal`, and never shrinks it by itself; after a big purge and GC it reached 2.9 GB. `wal` prints the three file sizes and the engine's limit (`VERSION_WAL_SIZE_LIMIT_MB`, default 64, never above 64). With `--checkpoint` it merges the log into the database and cuts the file to zero bytes, printing the before and after sizes. A checkpoint cannot lose data, so it asks for no confirmation, and it is safe while the server runs. Options (all need `--checkpoint`, otherwise exit code 2): `--mode passive|full|restart|truncate` (default `truncate`, the only one that shrinks the file), `--timeout SECONDS` (how long to wait for readers and writers, 0 to 600, default 10), `--if-larger-mb N` (do nothing unless the `-wal` file is above N MB, 0 to 64). Exit code 0 = shown, done or nothing to do; 1 = the database stayed busy within the timeout (repeat it, raise `--timeout`, or `./manage.sh stop` first), a failure, or no database. The engine runs the same checkpoint by itself at the end of a GC or purge pass when the file is above its limit.

**`compress --probe`** (5.46; also entry 2 of the compression sub-menu since 5.47.7). A READ-ONLY measurement of what zstd compression would do to the stored objects, run BEFORE `VERSION_COMPRESSION_ENABLED` is ever switched on. It opens `version_engine.sqlite3` read-only and the object files read-only, takes a random sample of raw objects (400 by default; every object is hash-verified, a damaged or missing one is reported as a finding, never an error), compresses each in memory at the levels `1,3,9,15,19,22`, and prints: the size and the compress / decompress speed per level, how many objects do not shrink at all (JPG, ZIP, many PDFs), the result per file extension, an ESTIMATE for the whole store (space saved and how long a migration would take at the engine thread's own duty cycle, `VERSION_COMPRESSION_BUSY_PERCENT`, not the probe's), a trained-dictionary test and the previous-version delta test, and the level it suggests. It writes nothing into the store, sleeps between samples (`--busy-percent`, default 50) so it is safe while the server runs, and stops cleanly on `--seconds` / `--max-bytes` or Ctrl-C (the partial report is still printed). `--seed` repeats a sample, `--levels 3,19` picks levels, `--no-dictionary` / `--no-delta` skip those tests, `--db` / `--objects` aim it at a copy. It needs Python 3.14 (or `pip install backports.zstd`); without zstd it says so and exits 1. Exit codes: 0 report printed, 1 cannot run, 130 interrupted.

**Compression in the `version-manage` menu (5.47.7).** Option 7 of the menu opens a sub-menu with the five hand tools: 1 Status and 2 Probe (both read-only), 3 Sweep (asks `y/N` first, because it removes raw files; the command line does not ask), 4 Verify and 5 Decompress (asks for the same typed phrase as the command line, `decompress <n> objects`, and is refused while compression is switched on or the compress thread is running). Each entry calls the same function as the matching `compress --...` command with that command's defaults, so the results are identical; the options (`--samples`, `--grace`, `--yes`, `--force`, ...) stay command-line only. The sub-menu prints the seven compression settings read-only; they are edited in `./manage.sh config` > Version Engine > Engine settings > 13 (see `CONFIG_PY_REFERENCE.md`) and need a restart of the Version Engine. The old Exit moved from 7 to 8 (`q` still exits). Entry 6 (WAL) did not move, and `manage.sh` has no new number: menu 9 only got a longer line.

**`compress --status | --sweep | --verify | --decompress`** (5.47). The Version Engine compresses the stored objects in the background (its own `ve-compress` thread) only when `"VERSION_COMPRESSION_ENABLED": true` is set in `server_config.json` (OFF by default; restart the Version Engine after changing it); the level defaults to 22, the maximum. These are the hand tools. **`--status`** only reads: the settings (including whether the previous-version delta is on), whether the thread reported running (and, if the setting is ON but it has not, that the engine has to be restarted), how many objects are compressed, how much space that saved, how many are stored as a delta against how many bases (5.47.1), the backlog still to look at, and any object marked `failed`. **`--sweep`** removes the raw copy of every compressed object, but only after the compressed copy was decoded and its SHA-256 compared again (the thread does the same 5 minutes after compressing; `--grace SECONDS` limits it to objects compressed at least that long ago). **`--verify`** re-reads every compressed object and compares size and SHA-256; it changes nothing and exits 1 if any object has no good copy (look for "possible disk corruption" in the Version Engine log). **`--decompress`** is the way back to the 5.45.1 layout: every compressed object becomes a plain raw file again, verified while it is written; it also turns every delta back into a plain raw file (a base is kept until nothing needs it), it refuses while compression is still switched on (switch it off and restart the engine first; `--force` only if you know the engine is stopped), refuses when the free space is too small, and asks you to type `decompress N objects` unless `--yes`. All four are safe to interrupt with Ctrl-C and to run again; `--busy-percent` adds pauses (defaults: verify 50, sweep and decompress 100). Exit codes: 0 done, 1 a problem was reported, 2 wrong options, 130 interrupted.

### revoke-shares

```bash
./manage.sh revoke-shares                                    # interactive menu
./manage.sh revoke-shares list
./manage.sh revoke-shares revoke <token> [--yes]
./manage.sh revoke-shares revoke-path <path> [--yes]
./manage.sh revoke-shares revoke-all [--yes]                 # asks for a typed code; --yes skips only the y/N
./manage.sh revoke-shares edit <token> --mode passkey --generate-passkey --expires-in 7d
./manage.sh revoke-shares edit-path <path> --never-expire
./manage.sh revoke-shares requests                           # pending access requests
./manage.sh revoke-shares approve <id> --max-downloads 3
./manage.sh revoke-shares deny <id>
```

Edit options: `--mode public|passkey|approval`, `--passkey KEY` (implies passkey mode unless a mode is already set), `--generate-passkey`, `--clear-passkey`, `--expires-in 1h|2d|30m|7d|SECONDS`, `--never-expire`. `approve` allows **1** download unless you pass `--max-downloads N`.

### validate-sri

Your HTML templates load scripts and stylesheets with an `integrity="sha384-..."` hash. If the hash does not match the file, the browser **silently refuses to run the script** (and ignores the stylesheet), so a forgotten update breaks a page with no visible error. This command compares every hash with the file on disk.

```bash
./manage.sh validate-sri          # check only; exit code 1 if any hash is wrong or missing
./manage.sh validate-sri --fix    # write the correct hashes into the templates
```

- It reads every `<script src>` and `<link href>` in `templates/` that points at a file in `static/` (written as `{{ url_for('static', filename='...') }}` or `/static/...`).
- The report lists each tag as `OK`, `STALE` (hash differs from the file), `NONE` (no `integrity` yet), `MISS` (the file is not in `static/`), or `skip` (an inline script or an external URL, which cannot be hashed).
- `--fix` only changes `integrity` values. Line endings and the rest of each template stay exactly as they were.
- It always looks in the `templates/` and `static/` folders next to `manage.sh`, wherever you run it from. `--templates DIR` and `--static DIR` override that.
- **When to run it:** after you edit any JS or CSS under `static/` (including `bg_audio.js`, whose hash is repeated in four templates), and after you change a third-party file such as pdf.js. Then open each page once and look for blocked-script errors in the browser console.
- **From the interactive menu (`./manage.sh menu`, option 21)** it runs the check, and if any hash is stale or missing it asks `Fix the stale/missing hashes now? [y/N]`. `y` runs the same repair as `--fix`; Enter or `n` leaves everything unchanged (and reminds you of the shell command). The question appears only when the check found a fixable problem, not when everything is OK, when you press Ctrl-C, or when the `templates/` or `static/` folder is missing.
- Because it exits with 1 when something is wrong, you can also use it in a script or git pre-commit hook: `./manage.sh validate-sri || exit 1`.

Limits: browsers only enforce the hash on `<script>` tags and on stylesheet/preload links (icon and `locale.json` links accept the attribute but ignore it). Tags that JavaScript adds at runtime are not in any template, so they are not checked. The hash must match the bytes the **server** sends, so if git converts line endings on checkout, run the command on the server's copy.

### update-modules

```bash
./manage.sh update-modules        # asks before doing anything
./manage.sh update-modules -y     # skips that first question (for scripts)
```

It runs `setup_pymodules.sh`, which rewrites `requirements.txt` and `constraints.txt`, runs a pip dry-run to check the versions fit together, and asks once more before installing or upgrading. Ctrl-C at the first question cancels with nothing changed.

---

## Quality Assurance Commands

The `qa` commands run the project's automated checks. Every one of them is a single call to `tests/qa.py`, the same runner the GitHub **Tests** workflow uses, so a green run here means the same commands passed that GitHub runs. They run in the **foreground** and are safe while a server is up: the tests copy the project into a temporary folder and start their own server there on a free port, so they never touch your real `db/`, `cache/`, `versions/` or storage folders.

| Command | What it runs |
|---|---|
| `qa` or `qa quick` | `smoke.py`, `check.py`, the SRI check, `node --check` on the first-party JavaScript (skipped if Node.js is not installed) and every pytest layer |
| `qa static` | Only the static checks above (no pytest) |
| `qa tests` | Only pytest, on every `tests/<layer>` folder that exists |
| `qa layer <name>` | One layer: `unit`, `integration`, `application`, `protocols`, `property`, `reliability`, `performance` or `frontend` |
| `qa ci` | Same as `quick`, and writes JUnit XML into `./artifacts` (what GitHub runs) |
| `qa --version` | Prints which copy of `tests/qa.py` you have |

Extra arguments go straight to `qa.py`: `--skip-packages` (do not warn about packages that are not installed), `--out DIR` (write JUnit XML into `DIR`) and `--fail-fast` (stop at the first failing step).

```bash
./manage.sh qa                    # everything
./manage.sh qa layer unit         # one layer
./manage.sh qa quick || exit 1    # usable from a script or git hook: exit code 1 means a step failed
```

- **Slow tests:** `qa layer performance` runs the end-to-end download test only when `CLOUDINATOR_SLOW_TESTS=1` is set in the environment (about 85 s); otherwise it is reported as skipped.
- **One-time setup:** the test packages are not in `requirements.txt`. Run `python -m pip install -r requirements-dev.txt` once.
- **SKIP is not PASS:** a step that cannot run (Node.js missing, a layer folder that does not exist yet) is reported as `SKIP` with the reason and does not fail the run. A `FAIL` does.
- **Misplaced test files:** a `test_*.py` file directly inside `tests/` runs in no layer, so `qa` reports it as a `FAIL` and tells you to move it into `tests/unit/` or `tests/application/`.
- **Exit codes:** `0` all steps passed or were skipped, `1` at least one step failed, `2` unknown mode or layer, `130` Ctrl-C.

---

## Developer Tools Commands

Two small tools from the `tests/` folder have their own commands. They only **read** source files and folder names (they never start the app or touch your database, cache or storage), so they are safe while a server is up. They run in the foreground, and Ctrl-C cancels them.

| Command | Runs | Purpose |
|---|---|---|
| `dir-tree` | `tests/dir_tree.py` | Print the project folder tree and save it to `docs/DIRECTORY_TREE.md` |
| `smoke [options]` | `tests/smoke.py` | Fast static safety net. `--save` writes the route snapshot `tests/smoke_routes.json` |

`build` is the third Developer Tools command but not one of these read-only tests/ tools: it runs the local Nuitka build and writes inside `build/` (see [build](#build)).

### dir-tree

```bash
./manage.sh dir-tree
```

- Prints the tree and writes it to `docs/DIRECTORY_TREE.md`, creating `docs/` if it is missing. The file is overwritten every time and never lists itself.
- Folders come first, then files, each sorted A to Z ignoring case.
- **Hidden completely:** `__pycache__`, `.git`, `.venv`, `venv`, `env`, `.pytest_cache`, `.manage_pids` and `logs`.
- **Shown but not opened** (printed as `... (reason)`): `images`, `cmaps`, `iccs`, `locale`, `standard_fonts`, `wasm`, `uploads` and `webfonts`. They are matched by folder **name** only, so any folder with one of those names is collapsed, including a project-root `images/` folder.
- Vendored files get a short note after their name (`pdf.mjs`, `pdf.worker.mjs`, `viewer.mjs`, `viewer.css`, `video.js`, `video.css`, `all.min.js`). The lists are at the top of `tests/dir_tree.py` if you want to change them.
- It takes **no options**; anything typed after the command is ignored.
- **When to run it:** after files are added, moved or removed, then commit `docs/DIRECTORY_TREE.md`.

### smoke

```bash
./manage.sh smoke            # run every check (a few seconds)
./manage.sh smoke --save     # run every check, then write the route snapshot
./manage.sh smoke -v         # also print the route table
./manage.sh smoke --files    # also list every .py file that was scanned
```

Anything after `smoke` goes straight to `tests/smoke.py`. The checks, in short:

- every `.py` file parses (syntax), and `pyflakes` finds undefined names (skipped with a hint if `pyflakes` is not installed);
- the route table: one function per endpoint name, and no URL and method registered twice;
- every `url_for('x')` and endpoint-name list refers to a real endpoint;
- hooks (`before_request`, `after_request`, error handlers, and so on) exist only in `middleware.py`;
- import rules: no `from x import *`, only the launchers import `app`, no import cycles, route modules do not import each other (except the documented pairs), `helpers/` modules stay small leaf utilities, and `app.py` imports every `routes/*.py`;
- every script in `tools/` puts the project root on `sys.path` before its first project import;
- `manage.sh` launches only files that exist, and `bash -n manage.sh` passes;
- the route snapshot (below).

Exit code `1` means at least one check **FAIL**ed. A `SKIP` is not a pass of that check. `qa quick` runs `smoke.py` as well; use `smoke` on its own when you only want the quick answer.

**The route snapshot.** `tests/smoke_routes.json` lists every route (methods, URL and endpoint). Check 11 **fails** if a route in the snapshot has disappeared from the code (`LOST`), so a route cannot vanish unnoticed. Routes that are not in the snapshot yet only produce a warning (`11b`). Run `--save` after a green run when you added or removed a route **on purpose**, then commit the file. Before the first `--save`, check 11 is reported as `SKIP`.

- `--save` runs **all** the checks first and then saves the snapshot **even if one of them failed**, so read the report before you commit the file.
- **From the interactive menu (option 28)** it first warns, then asks `Save the route snapshot? [y/N]`. Saving after a route was lost by mistake would hide the loss, so Enter or `n` leaves the file unchanged and reminds you of the shell command. From the shell, `smoke --save` does not ask.

### build

```bash
./manage.sh build --fetch-tools   # find or download ffmpeg, ffprobe and a RAR tool into build/bin
./manage.sh build                 # the whole pipeline: preflight, compile, bundle, self-test, smoke
./manage.sh build --offline --zip # never download; zip + SHA-256 once the tests pass
./manage.sh build --help          # every option of build/build.py
```

`build/` holds the build tooling, in the repository since 5.50.15 (before that it was local and untracked): a Nuitka build that turns the app into a standalone program for the operating system you run it on; Nuitka cannot cross-compile, so build on Linux for Linux and on Windows for Windows. If the folder is missing (a partial copy), `./manage.sh build` prints `build/build.py not found` and exits with 1. Everything after `build` goes straight to `build/build.py`. Menu option 32 asks what to do first (tools / full / tests) because the full pipeline compiles for a long time.

The programs the app shells out to are too big for git (ffmpeg is about 110 MB per program on Windows and 180 MB on Linux), so `build/fetch_tools.py` finds or downloads them: first your own files in `build/bin`, then installed copies that are portable, then a pinned, SHA-256-checked download from GitHub releases into `build/bin`. `ffplay` is never needed or bundled. `--fetch-tools` runs only that step, and `python build/fetch_tools.py --verify-sources` checks every pinned download for every platform. Nuitka prints thousands of lines, so the console shows a filtered view (warnings, the compile summary, one progress line in 50) and the whole output goes to `build/out/nuitka.log`; `--verbose` shows everything, and a failed compile prints the last 40 log lines. Building on Linux, arm64, WSL2 or CI: [BUILD_OTHER_PLATFORMS.md](./BUILD_OTHER_PLATFORMS.md). The build refuses to start if a file in `build/` has the name of a repo module or package (for example `build/tools.py` would hide the `tools/` package inside the exe). The Windows RAR tool is not downloaded: use `winget install --id 7zip.7zip -e` or put `UnRAR.exe` (or `7z.exe` + `7z.dll`) in `build/bin`.

---

## security.txt Command

Edits `static/.well-known/security.txt` (RFC 9116).

```bash
./manage.sh security-txt        # interactive prompts (blank keeps the current value)
./manage.sh security-txt show   # print the current file
./manage.sh security-txt --contact you@example.com --expires 2030-09-03 --preferred-lang en,fil --canonical https://yourdomain.com/.well-known/security.txt
./manage.sh security-txt --expires-in-days 365    # change only Expires (365 days from now, UTC)
```

| Flag | Meaning |
|---|---|
| `--contact` | Email, or a `mailto:`, `https:`, or `tel:` URL. A bare email gets `mailto:` added |
| `--expires` | `YYYY-MM-DD`, or a full ISO datetime. A date-only value becomes `23:00:00.000Z` that day |
| `--expires-in-days N` | Relative expiry, computed in UTC |
| `--preferred-lang` | Comma-separated language codes (`--preferred-languages` also works) |
| `--canonical` | The public URL of the file |

Only the flags you pass are changed. Existing fields and any extra custom fields are kept. The file must end up with all four required fields (Contact, Expires, Preferred-Languages, Canonical), otherwise the script reports which are missing and writes nothing. Ctrl-C during the interactive prompts leaves the file untouched.

---

## Interactive Menu

```bash
./manage.sh menu
```

Shows whether a server is running, then a numbered list. Every number is the same as a shell command. The numbers run 1 to 32 in the order they are printed (32 `build` was added last in 5.50; since 5.44.7; before that the purge tool was 31 and everything after 9 was one lower, so typed numbers 10 to 31 changed; the shell commands did not).

| # | Command | Group |
|---|---|---|
| 1 | `start server` | Servers |
| 2 | `start dev_server` | Servers |
| 3 | `stop` | Servers |
| 4 | `restart` | Servers |
| 5 | `status` | Servers |
| 6 | `logs` (asks which server and whether to follow) | Servers |
| 7 | `clean-logs` | Servers |
| 8 | `restart-webdav` | Servers |
| 9 | `version-manage` | Version Engine |
| 10 | `purge-versions` (interactive menu) | Version Engine |
| 11 | `config` | Utilities |
| 12 | `setup-smb` | Utilities |
| 13 | `kick-sessions` | Utilities |
| 14 | `manage-users` | Utilities |
| 15 | `reset-db` | Utilities |
| 16 | `setup-storage` | Utilities |
| 17 | `update-modules` | Utilities |
| 18 | `revoke-shares` | Utilities |
| 19 | `security-txt` | Utilities |
| 20 | `termux-setup` (shown dimmed when not on Termux) | Utilities |
| 21 | `validate-sri` (checks, then asks y/N before fixing) | Utilities |
| 22 | `qa quick` | Quality Assurance |
| 23 | `qa static` | Quality Assurance |
| 24 | `qa tests` | Quality Assurance |
| 25 | `qa layer` (asks which layer, default unit) | Quality Assurance |
| 26 | `qa ci` | Quality Assurance |
| 27 | `dir-tree` | Developer Tools |
| 28 | `smoke --save` (warns, then asks y/N) | Developer Tools |
| 29 | `qa audit` (pip-audit; needs network) | Developer Tools |
| 30 | `qa coverage` (slow) | Developer Tools |
| 31 | `qa lint` (Ruff, report only) | Developer Tools |
| 32 | `build` (asks: tools / full / tests; needs the local `build/` folder) | Developer Tools |

Type `q` to quit. After each action it waits for Enter before redrawing.

**Ctrl-C in the menu:** during an action it cancels that action and returns to the menu. At the `Choose an option` prompt it quits cleanly.

---

## Files and Folders It Uses

| Path | Purpose |
|---|---|
| `.manage_pids/prod.pid`, `dev.pid` | PID of the running server |
| `.manage_pids/prod.stop`, `dev.stop` | The graceful-stop request: `stop` creates it, the server deletes it (= acknowledged) and shuts down. Normally it exists for under a second |
| `.manage_pids/webdav.pid` | PID of the WebDAV process (written by the server, not by `manage.sh`) |
| `.manage_pids/version_engine.pid` | PID of the Version Engine worker (written by `version_engine.py`) |
| `logs/prod_server_YYYY-MM-DD.log`, `logs/dev_server_YYYY-MM-DD.log` | One log per day per server type, written by the app's own logger. It rolls to a new file at midnight without a restart |
| `static/.well-known/security.txt` | Edited by `security-txt` |
| `templates/*.html`, `static/` | Read by `validate-sri`; the templates are rewritten only when you add `--fix` |
| `tests/qa.py` | The runner every `qa` command calls |
| `tests/dir_tree.py` | The tool `dir-tree` runs |
| `docs/DIRECTORY_TREE.md` | Written by `dir-tree` (overwritten each run; commit it after files change) |
| `tests/smoke.py` | The tool `smoke` runs (`qa` runs it too) |
| `tests/smoke_routes.json` | The route snapshot written by `smoke --save` (commit it) |
| `artifacts/` | JUnit XML written by `qa ci` (not committed; add it to `.gitignore`) |
| a temporary folder (system temp) | The scratch copy of the project the tests run in; removed by pytest afterwards |

Because background mode discards raw console output (see [Startup messages](#startup-messages-are-not-shown-in-background-mode)), the log files are where diagnostics live.

---

## How Background Mode and Ctrl-C Work

The server is launched as a fully detached process:

- **Windows:** new process group and no console, so it cannot receive Ctrl-C events.
- **Linux / Termux:** its own session, so it is immune to the terminal's Ctrl-C.
- **Inside the process:** Ctrl-C signals are ignored before the server script loads, so no framework can turn them back on.
- The environment variable `CLOUDINATOR_BG=1` is set so the servers know they are managed (the dev server turns off its auto-reloader).

The practical result: closing a log view or pressing Ctrl-C **never** stops the server. Only `./manage.sh stop` (or `restart`) does.

---

## How `stop` Works

`./manage.sh stop` (and the stop half of `restart`) shuts the server down in two stages, the same two stages as pressing Ctrl+C in the foreground (once = graceful, twice = force quit). Pressing Ctrl+C never reaches a background server (see above), so `stop` has to ask in another way.

**Stage 1 - graceful (up to `STOP_GRACE_SECS`, default 45 seconds)**

1. `stop` creates the *stop file* `.manage_pids/prod.stop` (or `dev.stop`). A file is used because Windows cannot deliver a catchable signal to a detached process that has no console.
2. For the **production server on Linux / Termux** it also sends a plain `SIGTERM`, which the server treats as the same graceful stop. The dev server does not get the signal (Quart's own `SIGTERM` handling would skip its cleanup).
3. The server checks for the file about twice a second, deletes it (that is how `stop` knows it was understood) and starts shutting down. Its own shutdown code then stops WebDAV, SFTP / FTP / SMB and the Version Engine, so open transfers and the database get a chance to finish cleanly.
4. `stop` checks every half second whether the process has exited and prints `Server shut down gracefully.` as soon as it has.

**Stage 2 - forced**

- If the server is still alive when `STOP_GRACE_SECS` run out, `stop` prints `Server did not exit gracefully` and kills the **whole process tree**: `taskkill //F //T` on Windows, `kill -9` on the process group (then on the PID) on Linux / Termux.
- If the stop file is **still there after about 6 seconds**, the running server was started before this feature existed and never reads it. `stop` says `Server ignored the stop request (started before this manage.sh version?)`, stops waiting at once instead of idling for the full grace time, and goes straight to the forced stage. This happens at most once, for a server that was started with an older `manage.sh`.

**Cleanup after either stage**

`stop` removes the stop file and the server's PID file, then makes sure nothing is left behind:

1. **WebDAV:** kills the process in `webdav.pid`, then sweeps the WebDAV ports (see [WebDAV Is a Separate Process](#webdav-is-a-separate-process)).
2. **Version Engine:** kills the process in `version_engine.pid`, then every process whose command line contains `version_engine.py` and `--worker` (found with PowerShell on Windows, `pgrep` or `ps` elsewhere). Only Python processes are ever killed.

**When no server is running**

`stop` still looks for leftovers. If a Version Engine worker, a `version_engine.pid` or a `webdav.pid` is found it cleans them up and says so; otherwise it prints `No server is currently running.`

**Related behaviour**

- `start` also deletes a stale stop file and kills orphaned WebDAV / Version Engine processes before it launches (the production server clears a stale stop file when it boots too), so a stop file left by a crashed run cannot shut a new server down at once.
- A long `STOP_GRACE_SECS` only matters when the server is slow to stop; a healthy server exits in a few seconds. See [Environment Variables](#environment-variables-python-and-stop_grace_secs) to change it.

---

## WebDAV Is a Separate Process

WebDAV runs as its own operating-system process next to the main server, tracked by `.manage_pids/webdav.pid`. Killing the main server does not automatically kill it, so `stop` and `start` also clean it up:

1. Kill the process in `webdav.pid`.
2. Sweep the two WebDAV ports. Whatever is listening there is killed **only if it is a Python process**, so unrelated programs on those ports are left alone.

**Which ports:** `WEBDAV_PORT` and `WEBDAV_HTTPS_PORT` from `server_config.json` (the file `python config.py` saves to), otherwise the defaults **8080** and **8443**. The script reads that JSON file directly, and any problem (no file, unreadable file, a value that is not a valid port number) falls back to the default for that port, so this lookup can never break `stop`, `start` or `restart`. One limit: if you change a port only by editing the constant inside `config.py` and never save it through `python config.py`, `manage.sh` does not see it and still checks 8080 and 8443 (the normal PID-file cleanup still works).

If a stale process ever holds a port or a log file open (a common Windows complaint), running `./manage.sh stop` and `./manage.sh start server` again clears it.

---

## Environment Variables: PYTHON and STOP_GRACE_SECS

### PYTHON

By default the script uses `python` from your PATH, falling back to `python3`. To force a specific interpreter:

```bash
PYTHON=python3.11 ./manage.sh start server
```

This applies to the servers and every utility.

### STOP_GRACE_SECS

How long `stop` (and `restart`) waits for the graceful shutdown before it forces the server down. Default **45** seconds. Use a **whole number of seconds**; the value is not validated, so something like `1.5` or `abc` breaks the wait.

```bash
STOP_GRACE_SECS=90 ./manage.sh stop       # give a busy server more time
STOP_GRACE_SECS=10 ./manage.sh restart    # impatient: force after 10 seconds
```

Raise it if the server is usually busy with large transfers or a Version Engine scan when you stop it; lower it if you would rather force quickly. It applies only to that one command, set it again (or export it) when you want it every time. See [How `stop` Works](#how-stop-works).

---

## Troubleshooting

| Symptom | What it means and what to do |
|---|---|
| `Launcher returned no PID` | The `python` the script found is not working. Check `python --version`, or set `PYTHON=...` |
| `crashed immediately` | The server died on startup (often an import error before logging began). Run `python prod_server.py` in the foreground to see the real error |
| `Only one server can run at a time` | The other server is running. Run `./manage.sh stop` first |
| `No log file found` | Nothing has been logged today for that server. Start it, or check the folder `logs/` |
| `Server ignored the stop request (started before this manage.sh version?)` | The running server predates the stop-file feature and never reads it. `stop` forces it down straight away; the next `start` will be a current server |
| `Server did not exit gracefully — forcing the whole process tree down…` | The server did not finish shutting down within `STOP_GRACE_SECS`. Nothing is wrong with the command; if it keeps happening, look at the end of the server log for what was still running, or raise `STOP_GRACE_SECS` |
| `stop` takes a long time | It is waiting for the graceful shutdown (up to `STOP_GRACE_SECS`, default 45 s). Open transfers, WebDAV and the Version Engine are being closed. Wait, or force it sooner with a smaller `STOP_GRACE_SECS` |
| `No server is running, but leftover helper processes or PID files were found` | A previous server died and left WebDAV or a Version Engine worker behind. `stop` cleans them up by itself |
| `No WebDAV PID file found` (restart-webdav) | WebDAV did not start. Check `WEBDAV_ENABLED` and `WEBDAV_HTTPS_ENABLED` in `config.py`, and the server log |
| `WebDAV did not come back within 10s` | The respawn failed. Read the server log for the actual error |
| `Script not found` | A utility file is missing from the project folder |
| A page loads but a script or stylesheet does nothing; console shows an integrity error | A stale SRI hash. Run `./manage.sh validate-sri --fix`, then reload (hard refresh) |
| `qa exited with code 1` | At least one step failed. Read the `FAIL` lines in the summary at the end, then the output of that step above it |
| `pytest is not installed` (from `qa`) | Run `python -m pip install -r requirements-dev.txt` |
| `qa` says `SKIP: node is not installed` | Not an error. Install Node.js if you want the JavaScript syntax check |
| `qa` reports a `layout` FAIL | A `test_*.py` file sits directly in `tests/`. Move it into `tests/unit/` or `tests/application/` |
| `smoke exited with code 1` | At least one smoke check FAILed. Read the `[FAIL]` lines in its report |
| `smoke` reports `[FAIL] 11 no route lost` with `LOST` lines | A route that is in `tests/smoke_routes.json` is gone from the code. If you removed it on purpose, run `./manage.sh smoke --save`; if not, put the route back |
| `smoke` reports `[WARN] 11b ... not in the snapshot` | New routes. Not an error; run `./manage.sh smoke --save` once you are sure they are intended |
| `smoke` reports `[SKIP] 11 route snapshot` | There is no `tests/smoke_routes.json` yet. Run `./manage.sh smoke --save` once after a green run |
| `smoke` reports `[SKIP] 2 pyflakes` | `pyflakes` is not installed. Run `python -m pip install pyflakes` (this is the check that finds missing imports) |
| `sri_validator exited with code 1` | `validate-sri` found a stale, missing or unresolvable hash. Read the report above it, then run with `--fix` |
| `Permission denied` running `./manage.sh` | Run `chmod +x manage.sh`, or use `bash manage.sh <command>` |
| `termux-setup` says Android-only | You are not on Termux. Follow the message for your platform |
| Windows: stale Python process locks a log file | Run `./manage.sh stop`, then start again. The script also clears leftover WebDAV processes on every start |

---

**See also:** [README](../README.md) · [Configuration Reference](./CONFIG_PY_REFERENCE.md) · [SMB Setup](./SMB_PROTOCOL_DEPLOYMENT.md) · [User Guide](./USER_GUIDE.md)