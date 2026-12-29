# 🏗️ Compiled build on other platforms (Linux, arm64, WSL2, CI, Termux)

> **Status in one paragraph (2026-12-23).** The compiled build (a Nuitka *standalone* folder with `cloudinator[.exe]`, no Python needed to run it) was built, self-tested and smoke-tested **on Windows x64 by the owner** and, since 5.50.12, **on Linux x86-64 under WSL2 Ubuntu** (Python 3.14.11, gcc 15): the owner reports that the rebuilt Linux build passes its tests (exact counts not sent; the last runs seen were self-test 29 of 30 before the final fix and smoke 50 of 50 including `install.sh` install, upgrade and uninstall), and an installed copy started all its servers (web, WebDAV, SFTP, FTPS, Version Engine; SMB is off by default). Two Linux-only problems were found and fixed on the way: Nuitka's RPATH patch broke the `pyvips-binary` wheel's libvips (crash at `import pyvips`, `build.py` now restores the original) and the self-test counted Python's multiprocessing resource tracker as a stray child process. **Not reported yet:** the manual checks of the installed copy (browser, Ctrl+C on `cloudinator run`, upgrade, uninstall), a clean machine without Python, `systemctl` with `--service`, arm64. macOS is not supported. Everything marked ⚠️ is an untested recipe: try it, and tell whoever maintains this file what happened.
>
> **Windows x64 has its own page:** [BUILD_WINDOWS.md](./BUILD_WINDOWS.md). **macOS is not supported** (project decision, section 5): there is no tooling, no tool download, no testing and no fix for it.
>
> The build tooling is the folder `build/`, **in the repository since 5.50.15** (see [CLAUDE.md](./CLAUDE.md), section *Compiled build*). Only its bulky parts are not: `build/bin` (the downloaded tools, apart from its `ReadMe.txt`), `build/cache`, `build/out`, `build/run` and `build/build-log.txt`.

---

## 1. Rules for every platform

| Rule | Why |
|---|---|
| **Build on the operating system and CPU you build for.** | Nuitka cannot cross-compile. A Windows exe comes from Windows, a Linux x86-64 program from Linux x86-64, an arm64 one from arm64. |
| **Standard (GIL) Python 3.14, in a venv with the app's requirements.** | The app targets 3.14 (`compression.zstd` is stdlib there). The preflight refuses a free-threaded Python and any missing package, and on Python below 3.14 it asks for `backports.zstd`. |
| **Install the extras:** `pip install -r requirements.txt "pyvips[binary]" nuitka` | `pyvips[binary]` ships libvips; Nuitka does the compiling. |
| **Run the build from the repo root, in the venv:** `python build/build.py 2>&1 \| tee build/build-log.txt` | The console view is filtered; the whole Nuitka output is in `build/out/nuitka.log`. |
| **Never run the program inside `build/out/entry.dist/` for real work.** | It writes its database, keys, certificates and logs next to itself. Tests use a staged copy in `build/run`. Copy the folder (or the zip from `--zip`) somewhere else to use it. |

The pipeline is the same everywhere: **preflight → compile → bundle tools → self-test → smoke test → (optional) zip**. If self-test or smoke fail, nothing is packed.

```bash
python build/build.py --fetch-tools   # only find / download ffmpeg, ffprobe and the RAR tool
python build/build.py                 # the whole pipeline
python build/build.py --zip           # same, then build/cloudinator-<os>-<cpu>.zip (Windows) or .tar.gz (Linux) + .sha256 (only if all tests pass)
python build/build.py --offline       # never download (archives fetched earlier are reused)
python build/build.py --test-only     # re-run self-test + smoke on the existing build
python build/fetch_tools.py --verify-sources   # check every pinned download, all platforms
python build/build.py --clean         # delete build/out and build/run (keeps the C cache)
```

### What ships next to the program (all platforms)

* `bin/` with **ffmpeg, ffprobe and one RAR tool** (never ffplay). They are not in git: `build/fetch_tools.py` finds them or downloads pinned, SHA-256-checked copies from GitHub releases. Order: your own files in `build/bin` → portable installed copies → download.
* `config.py` as plain source (edit it, restart); `templates/` and `static/` inside the build.
* **Linux only:** `install.sh` (the command-line installer, section 2) and `BUILD_INFO` (the OS and CPU the build is for; the installer refuses another CPU).
* `manage.sh` (and `manage.cmd` on Windows): the same commands as the source tree's `manage.sh`, built into the program. **No argument opens the interactive menu.**

### Which tool binaries each platform gets

| Platform | ffmpeg + ffprobe | RAR tool | Checked |
|---|---|---|---|
| Windows x64 | Gyan.dev 9.1 essentials (pinned) | an installed 7-Zip or WinRAR, else the official 7-Zip 26.06 MSI (pinned; `7z.exe` + `7z.dll` unpacked with `msiexec /a`) | ✅ downloads and hashes checked; ⚠️ the `msiexec` step not run on Windows |
| Linux x86-64 | BtbN static GPL build (rolling, verified against the release's `checksums.sha256`) | official 7-Zip 26.06 `7zzs`, saved as `7zz` (pinned) | ✅ downloaded, verified, run; self-test passes with them |
| Linux arm64 | BtbN `linuxarm64` GPL build | official 7-Zip 26.06 arm64 `7zzs` (pinned) | ✅ archives, member names and checksums checked; ⚠️ binaries **not run** (x86 machine) |
| Windows arm64, musl (Alpine) | not downloaded | not downloaded | ⚠️ see sections 6-7 |
| macOS | **not supported** | **not supported** | see section 5 |

---

## 2. Linux x86-64 (Ubuntu / Debian / Fedora ...)

### Prerequisites

```bash
# Debian / Ubuntu
sudo apt install build-essential patchelf ccache git
# Fedora
sudo dnf install gcc make patchelf ccache git
```

* **`gcc` (or clang) and `patchelf` are required** by Nuitka's standalone mode on Linux ⚠️ (Nuitka's documented requirement; not exercised here because no compile was run). `ccache` is optional and makes repeat builds much faster.
* **glibc matters.** The result runs on machines with the **same or a newer glibc** than the one you built on. Build on the *oldest* distribution you want to support (for example Debian 12 or Ubuntu 22.04). Alpine / musl is **not supported** (the downloaded ffmpeg builds and the wheels need glibc).

### Python 3.14

Most distributions do not package 3.14 yet. This route was **verified** on Linux x86-64:

```bash
pip install uv                       # or: curl -LsSf https://astral.sh/uv/install.sh | sh
uv python install 3.14               # downloads python-build-standalone 3.14.x
uv venv --python 3.14 .venv
source .venv/bin/activate
python -V                            # 3.14.x, not free-threaded
```

(`python3.14 -m venv .venv` from a distro or deadsnakes package works the same if you have one. If Nuitka complains about a missing `libpython`, install the distro's `python3.14-dev` package ⚠️.)

### Build

```bash
git clone <your repo> CloudinatorFTP && cd CloudinatorFTP
# put the local build/ folder here (it is not in git)
source .venv/bin/activate
pip install -r requirements.txt "pyvips[binary]" nuitka        # ✅ verified: installs cleanly on 3.14
python build/build.py --fetch-tools                            # ✅ downloads ffmpeg, ffprobe, 7zz into build/bin
python build/build.py 2>&1 | tee build/build-log.txt           # ⚠️ first full compile not yet run on Linux
```

Result: `build/out/entry.dist/cloudinator` and `manage.sh` (plus `bin/`, `config.py`). Copy that folder to where it will live, for example `/opt/cloudinator`, then:

```bash
cd /opt/cloudinator
./cloudinator            # on a terminal: the interactive menu (start / stop / status / logs ...)
./manage.sh start        # start the server in the background
./manage.sh status
./cloudinator run        # the server in the foreground (Ctrl+C stops it)
```

**How long it takes.** The C stage compiles about 770 MB of generated C source (three `impacket` modules alone are 10 to 13 MB of C each). On a 1-CPU sandbox the first 3 % by size took about 4 minutes, which extrapolates to roughly 2.5 hours; that is an estimate, the compile was not finished there. Use a machine with 4 or more cores and keep `ccache` installed: the first build is the slow one, later builds reuse `build/cache` and the ccache.

To hand the result to other machines use `python build/build.py --zip` and the installer (next section) instead of copying the folder by hand.

If a zip lost the executable bits: `chmod +x cloudinator manage.sh bin/*`.

### Package and install (Linux) ✅ installer tested with a stand-in program, ⚠️ not with a compiled build

`python build/build.py --zip` ends with `build/cloudinator-linux-<cpu>.tar.gz` and a `.sha256` (a tar keeps the permission bits and symlinks; the top folder is named like the archive). On the machine that will run it (no Python, no GUI needed):

```bash
tar xzf cloudinator-linux-x86_64.tar.gz && cd cloudinator-linux-x86_64
sudo ./install.sh                  # system-wide: /opt/cloudinator and the command /usr/local/bin/cloudinator
./install.sh                       # one user, no sudo: ~/.local/share/cloudinator and ~/.local/bin/cloudinator
cloudinator                        # on a terminal: the manage menu (start / stop / status / logs ...)
cloudinator start                  # the server in the background;  cloudinator help  lists every command
```

| Option | What it does |
|---|---|
| `--prefix DIR`, `--bin-dir DIR` | where the program and the `cloudinator` command go |
| `--service [--service-user U]` | root only: creates the system user (default `cloudinator`) if missing, makes it own the program folder and writes `/etc/systemd/system/cloudinator.service`. It does **not** enable or start it: `systemctl enable --now cloudinator` |
| `--uninstall` | removes the command, the unit and the program; **keeps** `db`, `cache`, `logs`, `versions`, `server_config.json`, `storage_config.json` and `config.py` |
| `--uninstall --purge` | deletes the whole program folder, data included (asks first unless `--yes`) |
| `-y`, `--yes` | no questions |

* **Upgrade** = unpack the new archive and run its `install.sh` again: the program files are replaced, the data above is carried over, your `config.py` is kept (a changed new one is written as `config.py.new`), a running copy is stopped first. Never run the program inside the unpacked archive folder; `install.sh` does not copy runtime state from it.
* `cloudinator` in the bin folder is a three-line script that runs the installed program (a symlink is avoided on purpose: the program finds its folder from how it was started).
* It refuses: a folder it did not make, a `cloudinator` command that is not its own, a prefix inside the archive folder, a build for another CPU, a missing executable bit, `--service` without root. `./install.sh --help` lists every change it makes; it never starts the server and never opens ports.
* A system-wide install without `--service` is owned by root and the program writes next to itself, so only root can run it; for a normal user use `--prefix ~/...` or the user-mode install.

### As a service (systemd): by hand ⚠️ untested example (`--service` above writes the same thing)

The program writes next to itself, so the service user must own the folder.

```ini
# /etc/systemd/system/cloudinator.service
[Unit]
Description=CloudinatorFTP
After=network-online.target
Wants=network-online.target

[Service]
User=cloudinator
WorkingDirectory=/opt/cloudinator
ExecStart=/opt/cloudinator/cloudinator run
Restart=on-failure
RestartSec=5

[Install]
WantedBy=multi-user.target
```

Ports, firewall, tunnels and the rest of the server setup are unchanged: see [LINUX_DEPLOYMENT.md](./LINUX_DEPLOYMENT.md).

---

## 3. Linux arm64 (Raspberry Pi 4/5 with a 64-bit OS, aarch64 servers)

Same steps as section 2 on the arm64 machine. `build/fetch_tools.py` has sources for it (BtbN `linuxarm64`, 7-Zip arm64): the archives, their member names and the BtbN checksum were checked, the binaries were not run.

* ⚠️ If `pip install "pyvips[binary]"` finds no wheel for your platform, install libvips from the distribution (`sudo apt install libvips42`) and `pip install pyvips`; the preflight tells you whether libvips works.
* ⚠️ A compile is slow and memory-hungry (the build already uses `--low-memory`). A 2 GB Raspberry Pi will be very slow; a GitHub arm64 runner or an arm64 server is a better builder.
* 32-bit ARM (Raspberry Pi OS 32-bit) is not supported.

---

## 4. Linux program from a Windows PC (WSL2) ⚠️

```powershell
wsl --install -d Ubuntu-22.04        # once; 22.04 keeps the glibc requirement low
```

Then follow section 2 **inside Ubuntu**, with the repo in the Linux file system (`~/CloudinatorFTP`), **not** under `/mnt/c` (slow, and permission and line-ending trouble). The `.gitattributes` of the repo keeps every text file LF. The Linux program runs inside WSL; Windows reaches it on `localhost`.

---

## 5. macOS: not supported

**This project does not support macOS** (decision of 2026-12-22). `build/fetch_tools.py` has no macOS download, `build/build.py` and the tests were never run on it, and nothing here will be tested or fixed for it. Nuitka itself runs on macOS, but that is no promise about this project: if you try it anyway you are on your own, and an issue about it will not be worked on. Use the source deployment, or a Linux machine or VM for the compiled build.

## 6. Android / Termux

Do **not** use the compiled build there. Termux uses bionic libc, so the glibc builds that `fetch_tools.py` downloads do not run. Use the source deployment: [ANDROID_DEPLOYMENT.md](./ANDROID_DEPLOYMENT.md) (`pkg install ffmpeg` and the project's `termux-setup`).

## 7. Windows on ARM

`fetch_tools.py` has no download for it (the Gyan build is x64). Windows on ARM can run the x64 build under emulation ⚠️ untested.

---

## 8. Building on GitHub Actions ⚠️ untested template

Each platform builds on its own runner. **`build/` is in the repository since 5.50.15**, so a runner can build it; the template below has still never been run.

```yaml
name: compiled-build
on: workflow_dispatch
jobs:
  build:
    strategy:
      fail-fast: false
      matrix:
        os: [windows-latest, ubuntu-22.04, ubuntu-24.04-arm]
    runs-on: ${{ matrix.os }}
    steps:
      - uses: actions/checkout@v4
      - uses: actions/setup-python@v5
        with:
          python-version: "3.14"
      - if: startsWith(matrix.os, 'ubuntu')
        run: sudo apt-get update && sudo apt-get install -y build-essential patchelf ccache
      - run: python -m pip install -r requirements.txt "pyvips[binary]" nuitka
      - run: python build/build.py --zip
      - uses: actions/upload-artifact@v4
        with:
          name: cloudinator-${{ matrix.os }}
          path: |
            build/cloudinator-*.zip
            build/cloudinator-*.zip.sha256
```

Notes: a Windows runner finds 7-Zip at `C:\Program Files\7-Zip` (runners have it), and without it `fetch_tools.py` downloads the pinned MSI. If the GitHub-hosted Python is a free-threaded build the preflight stops with a message.

---

## 9. Test it on a clean machine (not done yet, on any platform)

Every test so far ran on the PC that built it. The real "just run it" check:

1. Make the archive (a `.zip` on Windows, a `.tar.gz` on Linux): `python build/build.py --zip` (it writes `build/cloudinator-<os>-<cpu>.zip` and a `.sha256`; it refuses to pack a folder the program has been run in, and a normal `--zip` run rebuilds the folder first, so that cannot happen by accident).
2. Copy it to a machine or VM **without Python or the repo**, unpack it somewhere new.
3. Windows: unpack and double-click `cloudinator.exe`. Linux: `tar xzf`, `cd` into the folder, `sudo ./install.sh`, then run `cloudinator` (or run `./cloudinator` in the unpacked folder without installing): the menu opens. Choose *start*, open `https://localhost:5000`, log in, upload a file, play a video (HLS needs the bundled ffmpeg), preview a `.rar`.
4. Run `./manage.sh status` and `./manage.sh stop`.

A missing system library on Linux shows up immediately as the dynamic loader's error naming the file (`ldd ./cloudinator` lists them); please report which one.

---

## 10. Licences

The downloaded **ffmpeg builds are GPL**. A zip you *publish* that contains them has to be accompanied by the corresponding source or a link to it (both download pages provide one). 7-Zip is LGPL with the unRAR licence restriction on its RAR code.

---

## 11. Troubleshooting

| Message | Meaning / fix |
|---|---|
| `Preflight failed: ... build/<name>.py would hide the repo's <name>` | A helper in `build/` has the same name as a repo module or package; Nuitka would let it shadow the real one inside the program. Rename or delete that file. (This is how an early `build/tools.py` broke every manage tool.) |
| `'backports' is imported ... but is not installed` | You run Python below 3.14. The optional `backports.zstd` is only skipped on 3.14+; use 3.14, or `pip install backports.zstd`. |
| `ffmpeg not found (... no download is defined for <platform>)` | Your platform has no download in `fetch_tools.py` (sections 5-7). Put the programs in `build/bin` yourself. |
| `ffmpeg ... not portable` warning | A distro / Homebrew ffmpeg was found: fine for a build you run here, not for one you ship. |
| `SHA-256 ... is not the expected ...` | The download was corrupted or replaced; nothing was installed. Retry; if it repeats, report it. |
| Nuitka: `patchelf` / C compiler not found (Linux) | Install them (section 2). |
| Self-test or smoke fail | Nothing is packed. Read the failing line; `python build/build.py --test-only` re-runs both after a fix. |
| `install.sh`: `... exists and is not a CloudinatorFTP install made by this script` / `... exists and is not ours` | The target folder or the `cloudinator` command was not made by this installer; it was left alone. Choose another `--prefix` / `--bin-dir`. |
| `install.sh`: `this build is for X but this machine is Y` | The archive was built for another CPU; use the one for `uname -m`. |
| `install.sh`: `cannot write next to <prefix>` / `cannot create the folders` | Run with `sudo`, or install into your home with `--prefix ~/cloudinator`. |
| `./cloudinator` is `Permission denied` after unpacking | A tool dropped the executable bits: `chmod +x cloudinator install.sh manage.sh bin/*`. |
| Linux: the self-test or the program ends with `Segmentation fault` / exit code 139 right after the watchdog check | The libvips that Nuitka copied was patched (RPATH) and crashes in its constructor. `build.py` restores the wheel's original since 5.50.10 (`Restored libvips-....so.42` in the log). If it still happens: run `gdb -batch -ex run -ex bt ./cloudinator --cloudinator-role selftest` in a copy of `build/out/entry.dist` and look at which library the crash is in; compare that library with the one in `site-packages/*.libs/` (`cmp`). |
| Console too long | Normal output is filtered; the full log is `build/out/nuitka.log`; `--verbose` shows everything. |
