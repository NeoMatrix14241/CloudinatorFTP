# 🪟 Compiled build on Windows (x64)

> **Status in one paragraph (2026-12-23).** Windows x64 is the platform the compiled build was made on: the owner built it, and the self-test (30 of 30) and the live smoke test (44 of 44 at 5.50.2, 45 expected since `purge-versions`) passed on his PC; the menu opens on a double-click. On 2026-12-23 the owner also reported `qa quick` green on Windows (Git Bash) and the compiled Windows build working on the 5.50.x line (counts not sent). Not done yet: a tool download on a clean Windows setup (the new 7-Zip MSI step and the `winget` detection have only been tested with stand-ins), a run on a PC **without Python or the repo**, and the GPL notice if an archive with ffmpeg is published. Windows on ARM is untested (section 6). Other systems: [BUILD_OTHER_PLATFORMS.md](./BUILD_OTHER_PLATFORMS.md) (Linux, arm64, WSL2, CI, Termux). **macOS is not supported.**
>
> The build tooling is the folder `build/`, **in the repository since 5.50.15** (see [CLAUDE.md](./CLAUDE.md), section *Compiled build*). Only its bulky parts are not: `build/bin` (the downloaded tools, apart from its `ReadMe.txt`), `build/cache`, `build/out`, `build/run` and `build/build-log.txt`.

---

## 1. What it is

A Nuitka *standalone* build: one folder with `cloudinator.exe`, the compiled modules, `bin\` (ffmpeg, ffprobe, a RAR tool), `templates\`, `static\`, `config.py` as plain source you can edit, `manage.cmd` and `manage.sh`. **Nothing has to be installed on the PC that runs it** (no Python, no packages). Nuitka cannot cross-compile, so a Windows exe has to be built on Windows x64. The rules and the pipeline are the same as on Linux: [BUILD_OTHER_PLATFORMS.md, section 1](./BUILD_OTHER_PLATFORMS.md).

## 2. Build it

In a venv with standard (GIL) Python 3.14, from the repo root, with the local `build/` folder in place (Git Bash or PowerShell):

```bash
python -m venv .venv
.venv/Scripts/python.exe -m pip install -r requirements.txt "pyvips[binary]" nuitka
.venv/Scripts/python.exe build/build.py 2>&1 | tee build/build-log.txt      # the whole pipeline
.venv/Scripts/python.exe build/build.py --zip                               # same, then build/cloudinator-windows-amd64.zip + .sha256
```

* The pipeline: preflight, compile, bundle the tools, self-test, smoke test, and only with `--zip` the archive, and only if both test stages passed. The console view is filtered; all of Nuitka's output is in `build/out/nuitka.log`.
* The first compile is the slow one. Later builds reuse `build/cache`.
* **A C compiler:** Nuitka picks one itself (Visual Studio's if it finds it, otherwise it can download MinGW64, and `--assume-yes-for-downloads` is on). Which one the owner's PC used is not recorded here.
* `python build/fetch_tools.py --verify-sources` downloads and checks every pinned tool for every platform (a few hundred MB the first time).
* Other options (`--fetch-tools`, `--offline`, `--test-only`, `--clean`, `--verbose`): the table in section 1 of the other-platforms page. From a source checkout, `./manage.sh build` (menu 32) runs the same script.
* Result: `build/out/entry.dist/cloudinator.exe`. **Do not run it there**: it writes its database, keys and logs next to itself, and `--zip` then refuses to pack it. Tests use a staged copy in `build/run`.

## 3. The tools that come with it

| Tool | Where it comes from |
|---|---|
| ffmpeg, ffprobe (video previews, HLS) | Gyan.dev 9.1 "essentials", pinned and SHA-256 checked, downloaded into `build/bin` by `build.py --fetch-tools` (or by the normal run). Your own files in `build/bin` always win. The pinned download was checked on 2026-12-27 (hash and contents) |
| a RAR tool (for `rarfile`) | first your own file in `build/bin`, then an installed **7-Zip** (`winget install --id 7zip.7zip -e`) or **WinRAR** (`winget install --id RARLab.WinRAR -e`, its `UnRAR.exe`); if there is none, the official 7-Zip 26.06 MSI is downloaded (pinned) and `7z.exe` + `7z.dll` are taken out with `msiexec /a`, which installs nothing. ⚠️ the `msiexec` step has not been run on a real Windows PC yet |

The ffmpeg builds are GPL: an archive you publish needs the source or a link to it. From a WinRAR install take only `UnRAR.exe` (freeware); WinRAR itself is shareware.

## 4. Use it

There is no installer on Windows: unpack the `.zip` into a folder you can write to (for example `C:\CloudinatorFTP`, **not** under `Program Files`: the program writes its database, keys, certificates, logs and `server_config.json` next to itself).

* **Double-click `cloudinator.exe`** (or `manage.cmd`): the manage menu opens and stays open: start, stop, status, logs, users, config and so on. With input or output redirected (a scheduler, a pipe) the same program runs the production server instead.
* From a terminal: `cloudinator start | stop | restart | status | logs -f | config | help`; `cloudinator run` is the foreground server (Ctrl+C once stops it gracefully, twice forces it).
* `config.py` next to the exe is plain source: edit it and restart the server. `cloudinator config get|set|list` changes `server_config.json`.
* WebDAV and the Version Engine run as hidden child processes (no extra console windows); their output is merged into the server's log, tagged `[webdav:OUT]` and `[version_engine:OUT]`.
* Not in the build because they need a source tree: the dev server, `update-modules`, `termux-setup`, `validate-sri`, `qa`, `smoke`, `dir-tree`, `build`. The menu says so when you pick one.
* ⚠️ The exe is **not code-signed**, so Windows SmartScreen or an antivirus may warn about a freshly built, unknown program. Nothing in these notes has recorded it either way.
* ⚠️ Running it as a Windows service or as a scheduled task is not documented or tried; the "redirected start runs the server" behaviour is what such a wrapper would use.

To move to a new version: stop the server, keep the old folder's `db`, `cache`, `logs`, `versions`, `server_config.json`, `storage_config.json` and `config.py`, unpack the new zip beside it, and copy those back (Linux has `install.sh` for this; Windows does not).

## 5. Test it

`python build/build.py` runs both stages for you: the **self-test** (every dependency does real work inside the compiled program) and the **smoke test** (boots the real exe, talks HTTPS, SFTP, FTPS and WebDAV, drives the manage commands, checks that `config.py` edits reach the app). `--test-only` repeats them on the existing build. The smoke test's installer phase is Linux only and prints SKIP here.

Still worth doing once, by hand, on a PC **without Python or the repo**: unpack, double-click, log in from a browser, upload and download a file, stop it, and look at the log for `Traceback`.

## 6. Windows on ARM

`fetch_tools.py` has no download for it (the Gyan build is x64). Windows on ARM can run the x64 build under emulation ⚠️ untested.

## 7. Troubleshooting

| Symptom | Cause and fix |
|---|---|
| `build.py` refuses with a name like `tools.py` in `build/` | A helper in `build/` must never be named like a repo module or package: Nuitka puts `build/` first on its search path and the helper would hide the repo's `tools/` package inside the exe. The preflight refuses such names. |
| The preflight asks for `backports.zstd` | Python below 3.14. Use standard Python 3.14 (it has `compression.zstd` built in). |
| The preflight says the Python is free-threaded | Use the standard (GIL) 3.14, not the `3.14t` build. |
| Paths like `C:\PROGRA~1` or `KYLE~1` confuse a check | Windows 8.3 short names: compare folders with `os.path.samefile`, never as text. |
| After renaming or deleting a file in `build/` the build behaves oddly | Run `build.py --clean` once (it keeps the C cache). |
| The console output is too long | It is filtered; the whole Nuitka output is in `build/out/nuitka.log`. |
| `--zip` refuses: "contains runtime state" | The exe was run inside `build/out/entry.dist`. Rebuild with `--clean`, and never run it there. |

## 8. Licences

ffmpeg is GPL (Gyan's "essentials" build). Nuitka output, Python, and the packages in `requirements.txt` have their own licences. If you publish the zip, include the notices and the ffmpeg source link.
