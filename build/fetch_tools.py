#!/usr/bin/env python
"""
The programs the compiled build ships in <dist>/bin, found or fetched WITHOUT putting them in git.

    python build/fetch_tools.py             # find what is missing, download it into build/bin, report
    python build/fetch_tools.py --offline   # no network: use what is in build/bin or already downloaded
    python build/fetch_tools.py --verify-sources   # check every pinned download, on every platform
    ./manage.sh build --fetch-tools   # the same, through manage.sh

Why they are not in the repository: ffmpeg is about 110 MB per program on Windows and about 180 MB
on Linux (ffmpeg + ffprobe = 220 / 360 MB), over GitHub's 100 MB file limit. build/bin (apart from
its ReadMe.txt) and build/cache/downloads are ignored by git (.gitignore); only this script and its
pinned URLs are versioned, so a fresh clone can rebuild everything.

What the app needs, and where it calls it:
  ffmpeg + ffprobe   routes/hls.py (HLS transcoding). ffprobe is looked up NEXT TO ffmpeg.
  a RAR tool         routes/previews.py through rarfile: UnRAR.exe / unrar, unar, bsdtar, 7z or 7zz.
  never needed       ffplay (a media player; nothing in the repo calls it, 112 MB on Windows).

Where each one comes from, first hit wins:
  1. --tools-dir (default build/bin)   what you put there yourself; never overwritten.
  2. the usual install folders and PATH   only when it is portable: on Windows a copy of it must
     still run from another folder (a Chocolatey / Scoop shim does not); on Linux it may link
     nothing but glibc (a distro's ffmpeg needs its own libav*.so and would not run elsewhere).
     A non-portable hit is used only if nothing portable can be had (offline), with a warning.
  3. a download into build/bin, SHA-256 checked (the archive stays in build/cache/downloads).

Downloads (GitHub release assets only, so one allowed host is enough behind a firewall):
  windows-x64  ffmpeg + ffprobe   Gyan.dev "essentials" build 9.1 (GPL), pinned by SHA-256.
  linux-x64/arm64  ffmpeg + ffprobe   BtbN "latest" GPL build (rolling; verified against the
               checksums.sha256 published in the same release); needs glibc, not musl/Alpine.
  linux-x64/arm64  7zz   official 7-Zip 26.06 (static 7zzs saved as 7zz), pinned by SHA-256.
  windows-x64  7z.exe + 7z.dll   official 7-Zip 26.06 MSI, pinned by SHA-256, unpacked with
               `msiexec /a` (an administrative image: NOTHING is installed, no registry, no admin
               rights). An installed 7-Zip or WinRAR is used first: `winget install --id 7zip.7zip -e`
               (C:\\Program Files\\7-Zip) or `winget install --id RARLab.WinRAR -e` (UnRAR.exe in
               C:\\Program Files\\WinRAR). 7-Zip's small "extra" package (7za.exe) is NOT used: it cannot
               read RAR.

Licences: the ffmpeg builds are GPL. A zip you PUBLISH that contains them has to come with the
source or a link to it (the download pages above carry both). 7-Zip is LGPL with the unRAR licence
restriction on its RAR code. UnRAR.exe from a WinRAR install is freeware under RARLab's unrar
licence; WinRAR itself is shareware, so bundle only UnRAR.exe, never the rest of WinRAR.

Nothing here runs a package manager; the missing-tool message prints the command to run instead.
"""

import argparse
import glob
import hashlib
import os
import platform
import re
import shutil
import stat
import subprocess
import sys
import tarfile
import tempfile
import time
import urllib.request
import zipfile
from dataclasses import dataclass, field

BUILD = os.path.dirname(os.path.abspath(__file__))
TOOLS_DIR = os.path.join(BUILD, "bin")
DOWNLOADS = os.path.join(BUILD, "cache", "downloads")

IS_WINDOWS = os.name == "nt"
EXE = ".exe" if IS_WINDOWS else ""

# What rarfile can drive (its own list of tool names), best first.
RAR_TOOLS = ("unrar", "unar", "bsdtar", "7z", "7zz")

FFMPEG, FFPROBE, RAR = "ffmpeg", "ffprobe", "rar tool"

# How to tell a real program from a shim or an unrelated file of the same name: run it with these
# arguments and look for this text in what it prints (case-insensitive).
_PROBES = {
    "ffmpeg": (["-version"], "ffmpeg version"),
    "ffprobe": (["-version"], "ffprobe version"),
    "unrar": ([], "unrar"),
    "unar": (["-v"], ""),
    "bsdtar": (["--version"], "bsdtar"),
    "7z": (["i"], "7-zip"),
    "7zz": (["i"], "7-zip"),
}

# Shared libraries a "portable" Linux binary may depend on (the glibc / gcc runtime).
_CORE_LIBS = (
    "linux-vdso",
    "ld-linux",
    "libc.",
    "libm.",
    "libmvec",
    "libdl",
    "librt",
    "libpthread",
    "libgcc_s",
    "libstdc++",
    "libutil",
    "libresolv",
)

_HINTS = {
    "windows": (
        "winget install --id Gyan.FFmpeg -e   (ffmpeg + ffprobe)",
        "winget install --id 7zip.7zip -e     (the RAR tool: 7z.exe + 7z.dll)",
        "winget install --id RARLab.WinRAR -e (the RAR tool: UnRAR.exe)",
        "or copy ffmpeg.exe, ffprobe.exe and UnRAR.exe (or 7z.exe + 7z.dll) into build/bin",
    ),
    "linux": (
        "sudo apt install ffmpeg p7zip-full   (or: 7zip, unar)",
        "a distro ffmpeg is not portable: for a build you ship, let this script download one",
    ),
}


class ToolError(Exception):
    """Something the operator has to act on; the message says what."""


@dataclass(frozen=True)
class Source:
    url: str
    members: dict  # {file name to save as: member path inside the archive (tail match)}
    sha256: str = ""  # pinned; empty = read it from `checksums_url` at download time
    checksums_url: str = ""
    note: str = ""
    kind: str = (
        ""  # "" = zip / tar archive, "msi" = a Windows Installer package (msiexec /a)
    )


@dataclass
class Found:
    label: str
    path: str
    how: str  # "tools dir", "installed", "PATH", "downloaded"
    portable: bool = True
    warnings: list = field(default_factory=list)


def platform_key():
    """'windows-x64', 'linux-arm64', ... (what SOURCES is keyed by)."""
    arch = {"amd64": "x64", "x86_64": "x64", "arm64": "arm64", "aarch64": "arm64"}
    machine = platform.machine().lower()
    return f"{platform.system().lower()}-{arch.get(machine, machine)}"


_BTBN = "https://github.com/BtbN/FFmpeg-Builds/releases/download/latest/"
_SEVENZIP = "https://github.com/ip7z/7zip/releases/download/26.06/"

SOURCES = {
    (FFMPEG, "windows-x64"): Source(
        url="https://github.com/GyanD/codexffmpeg/releases/download/9.1/ffmpeg-9.1-essentials_build.zip",
        sha256="b9bbbb3acece000cbeec994f856649354e52c773807841e78908374b24d658fd",
        members={"ffmpeg.exe": "bin/ffmpeg.exe", "ffprobe.exe": "bin/ffprobe.exe"},
        note="ffmpeg 9.1 essentials (GPL, includes libx264) from gyan.dev",
    ),
    (FFMPEG, "linux-x64"): Source(
        url=_BTBN + "ffmpeg-master-latest-linux64-gpl.tar.xz",
        checksums_url=_BTBN + "checksums.sha256",
        members={"ffmpeg": "bin/ffmpeg", "ffprobe": "bin/ffprobe"},
        note="BtbN static GPL build (needs glibc)",
    ),
    (FFMPEG, "linux-arm64"): Source(
        url=_BTBN + "ffmpeg-master-latest-linuxarm64-gpl.tar.xz",
        checksums_url=_BTBN + "checksums.sha256",
        members={"ffmpeg": "bin/ffmpeg", "ffprobe": "bin/ffprobe"},
        note="BtbN static GPL build (needs glibc)",
    ),
    (RAR, "windows-x64"): Source(
        url=_SEVENZIP + "7z2606-x64.msi",
        sha256="6dc822569e777d9a3ecd5ffcbc22b55600af87e6c5d9810a64e8566cf5a4af9f",
        members={"7z.exe": "7z.exe", "7z.dll": "7z.dll"},
        kind="msi",
        note="official 7-Zip 26.06 (7z.exe + 7z.dll unpacked from the MSI: nothing is installed)",
    ),
    (RAR, "linux-x64"): Source(
        url=_SEVENZIP + "7z2606-linux-x64.tar.xz",
        sha256="2b539cf067b2ad48e1baa5093dbaa8818b73542d1222a0ffde9dc5f2922ea62e",
        members={"7zz": "7zzs"},
        note="official 7-Zip 26.06 (static 7zzs saved as 7zz, which rarfile knows)",
    ),
    (RAR, "linux-arm64"): Source(
        url=_SEVENZIP + "7z2606-linux-arm64.tar.xz",
        sha256="edcc408aacce77da5223728f2eceb5e9f6dc713b8a9df934ad21e2a7f7560627",
        members={"7zz": "7zzs"},
        note="official 7-Zip 26.06 (static 7zzs saved as 7zz, which rarfile knows)",
    ),
}


# --------------------------------------------------------------------------- recognising a program


def _stem(path):
    return os.path.splitext(os.path.basename(path))[0].lower()


def _companions(path):
    """Files that must sit next to the program: 7z.exe is useless without 7z.dll."""
    if IS_WINDOWS and _stem(path) == "7z":
        dll = os.path.join(os.path.dirname(path), "7z.dll")
        return [dll] if os.path.isfile(dll) else []
    return []


def works(path, from_elsewhere=False):
    """True when `path` runs and says what it should. With from_elsewhere the program (and its
    companion files) is copied to a scratch folder first: a Chocolatey / Scoop shim is a tiny exe
    that only works where the package manager put it, and bundling one would ship a dud.
    """
    probe = _PROBES.get(_stem(path))
    if probe is None or not os.path.isfile(path):
        return False
    args, expect = probe
    with tempfile.TemporaryDirectory(prefix="cloudinator-tool-") as scratch:
        exe = path
        if from_elsewhere:
            exe = os.path.join(scratch, os.path.basename(path))
            for src in [path, *_companions(path)]:
                shutil.copy2(src, scratch)
        try:
            done = subprocess.run(  # noqa: S603 - runs the program being checked
                [exe, *args],
                capture_output=True,
                text=True,
                errors="replace",
                timeout=30,
                check=False,
                stdin=subprocess.DEVNULL,
            )
        except (OSError, subprocess.SubprocessError):
            return False
    return expect.lower() in (done.stdout + done.stderr).lower()


def _glibc_only(path):
    """Linux: does the binary depend on nothing but glibc / the gcc runtime? Best effort: no
    ldd means 'not known to be portable'."""
    ldd = shutil.which("ldd")
    if not ldd:
        return False
    try:
        out = subprocess.run(  # noqa: S603 - ldd on the program being checked
            [ldd, path], capture_output=True, text=True, timeout=30, check=False
        )
    except (OSError, subprocess.SubprocessError):
        return False
    text = (out.stdout + out.stderr).lower()
    if "not a dynamic executable" in text or "statically linked" in text:
        return True
    for line in out.stdout.splitlines():
        name = os.path.basename(line.strip().split(" ")[0].split("=>")[0])
        if name and not name.startswith(_CORE_LIBS):
            return False
    return True


def _portable(path, how):
    if how == "tools dir":
        return True
    if IS_WINDOWS:
        return works(path, from_elsewhere=True)
    return _glibc_only(path)


# --------------------------------------------------------------------------- where to look


def _install_dirs():
    """Folders a package manager or an installer leaves programs in (Windows only; Linux keeps
    everything on PATH)."""
    if not IS_WINDOWS:
        return []
    env = os.environ.get
    dirs = []
    for var in ("ProgramFiles", "ProgramFiles(x86)"):
        base = env(var)
        if base:
            dirs += [os.path.join(base, "7-Zip"), os.path.join(base, "WinRAR")]
    local = env("LOCALAPPDATA")
    if local:
        winget = os.path.join(local, "Microsoft", "WinGet")
        dirs.append(os.path.join(winget, "Links"))
        dirs += sorted(
            glob.glob(os.path.join(winget, "Packages", "Gyan.FFmpeg*", "*", "bin"))
        )
    return dirs


def _candidate_dirs(tools_dir):
    """[(folder, how)] in priority order, without repeats."""
    seen, out = set(), []
    path_dirs = [p for p in os.environ.get("PATH", "").split(os.pathsep) if p]
    for folder, how in (
        [(tools_dir, "tools dir")]
        + [(d, "installed") for d in _install_dirs()]
        + [(d, "PATH") for d in path_dirs]
    ):
        key = os.path.normcase(os.path.abspath(folder))
        if key not in seen and os.path.isdir(folder):
            seen.add(key)
            out.append((folder, how))
    return out


def _in_dir(folder, name):
    for candidate in (name + EXE, name):
        path = os.path.join(folder, candidate)
        if os.path.isfile(path):
            return path
    return None


def _locate(tools_dir, names, together=False):
    """[(Found-without-label, ...)] for every folder that has what is asked: one of `names`
    (together=False), or ALL of `names` side by side (together=True: ffmpeg + ffprobe).
    """
    hits = []
    for folder, how in _candidate_dirs(tools_dir):
        paths = [_in_dir(folder, n) for n in names]
        if together:
            chosen = paths if all(paths) else None
        else:
            chosen = next(([p] for p in paths if p), None)
        if not chosen or not all(works(p) for p in chosen):
            continue
        hits.append((chosen, how, all(_portable(p, how) for p in chosen)))
    return hits


# --------------------------------------------------------------------------- downloading


def _https_get(url, timeout=60):
    if not url.startswith("https://"):
        raise ToolError(f"refusing a non-HTTPS download: {url}")
    req = urllib.request.Request(  # noqa: S310 - https only, checked above
        url, headers={"User-Agent": "cloudinator-build"}
    )
    return urllib.request.urlopen(req, timeout=timeout)  # noqa: S310 - same


def _sha256_of(path):
    digest = hashlib.sha256()
    with open(path, "rb") as f:
        for block in iter(lambda: f.read(1 << 20), b""):
            digest.update(block)
    return digest.hexdigest()


def _expected_sha256(source, name):
    if source.sha256:
        return source.sha256
    with _https_get(source.checksums_url) as resp:
        text = resp.read().decode("utf-8", "replace")
    for line in text.splitlines():
        m = re.match(r"^([0-9a-fA-F]{64})\s+\*?(\S+)$", line.strip())
        if m and m.group(2) == name:
            return m.group(1).lower()
    raise ToolError(f"{source.checksums_url} has no checksum for {name}")


def fetch(source, log=print, offline=False):
    """The archive of `source` in build/cache/downloads, downloaded and verified if needed.
    With offline=True only an archive that was verified on an earlier run is accepted.
    """
    name = source.url.rsplit("/", 1)[1]
    dest = os.path.join(DOWNLOADS, name)
    if offline:
        want = _verified_hash(dest)
        if want and os.path.isfile(dest) and _sha256_of(dest) == want:
            log(f"  {name}: offline, using the archive verified earlier")
            return dest
        raise ToolError(f"{name} has not been downloaded yet and this run is offline")
    os.makedirs(DOWNLOADS, exist_ok=True)
    try:
        want = _expected_sha256(source, name)
    except OSError as e:
        # No network: an archive that was verified once is still good.
        want = _verified_hash(dest)
        if not (want and os.path.isfile(dest) and _sha256_of(dest) == want):
            raise ToolError(f"cannot reach {source.checksums_url}: {e}") from e
        log(f"  {name}: offline, using the archive verified earlier")
        return dest
    if os.path.isfile(dest) and _sha256_of(dest) == want:
        log(f"  {name}: already downloaded, SHA-256 matches")
        _remember_hash(dest, want)
        return dest
    part = dest + ".part"
    last_error = None
    for attempt in range(1, 4):
        try:
            digest = hashlib.sha256()
            with _https_get(source.url) as resp, open(part, "wb") as out:
                total = int(resp.headers.get("Content-Length") or 0)
                log(
                    f"  downloading {name}"
                    + (f" ({total / 1e6:.0f} MB)" if total else "")
                )
                done, mark = 0, 0
                while block := resp.read(1 << 20):
                    out.write(block)
                    digest.update(block)
                    done += len(block)
                    if total and done * 10 // total > mark:
                        mark = done * 10 // total
                        log(f"    {mark * 10}%")
            if digest.hexdigest() != want:
                raise ToolError(
                    f"{name}: SHA-256 {digest.hexdigest()} is not the expected {want}; "
                    "the file was corrupted or replaced, nothing was installed"
                )
            os.replace(part, dest)
            _remember_hash(dest, want)
            return dest
        except ToolError:
            _remove(part)
            raise
        except (OSError, ValueError) as e:  # urllib.error.URLError is an OSError
            last_error = e
            log(f"  attempt {attempt}/3 failed: {e}")
            time.sleep(2 * attempt)
    _remove(part)
    raise ToolError(f"could not download {source.url}: {last_error}")


def _verified_hash(archive):
    try:
        with open(archive + ".sha256", encoding="ascii") as f:
            return f.read().strip().lower()
    except OSError:
        return ""


def _remember_hash(archive, digest):
    try:
        with open(archive + ".sha256", "w", encoding="ascii", newline="\n") as f:
            f.write(digest + "\n")
    except OSError:
        pass  # only an optimisation for offline reruns


def _remove(path):
    try:
        os.remove(path)
    except OSError:
        pass  # already gone, or not removable: a leftover .part file is harmless


def _pick(names, tail):
    hits = [n for n in names if n == tail or n.endswith("/" + tail)]
    if len(hits) != 1:
        raise ToolError(
            f"expected exactly one '{tail}' in the archive, found {len(hits)}"
        )
    return hits[0]


def _extract_msi(archive, members, dest_dir):
    """Windows: `msiexec /a` unpacks an installer into a folder WITHOUT installing it (no registry
    entries, no Start-menu items, no admin rights); the wanted files are then picked out by name,
    wherever the package put them."""
    if not IS_WINDOWS:
        raise ToolError("an MSI package can only be unpacked on Windows (msiexec)")
    msiexec = os.path.join(
        os.environ.get("SYSTEMROOT", r"C:\Windows"), "System32", "msiexec.exe"
    )
    os.makedirs(dest_dir, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="cloudinator-msi-") as scratch:
        done = subprocess.run(  # noqa: S603 - the system's msiexec on a SHA-256 checked file
            [msiexec, "/a", archive, "/qn", f"TARGETDIR={scratch}"],
            capture_output=True,
            text=True,
            errors="replace",
            timeout=300,
            check=False,
            stdin=subprocess.DEVNULL,
        )
        if done.returncode not in (0, 3010):  # 3010 = done, a restart is pending
            raise ToolError(f"msiexec /a failed with code {done.returncode}")
        by_name = {}
        for folder, _dirs, files in os.walk(scratch):
            for name in files:
                by_name.setdefault(name.lower(), []).append(os.path.join(folder, name))
        written = []
        for save_as, tail in members.items():
            hits = by_name.get(os.path.basename(tail).lower(), [])
            if len(hits) != 1:
                raise ToolError(
                    f"expected exactly one '{tail}' in the MSI, found {len(hits)}"
                )
            with open(hits[0], "rb") as found:
                written.append(_write(found, os.path.join(dest_dir, save_as)))
    return written


def extract(archive, members, dest_dir, kind=""):
    """Write only the wanted members, under names WE choose (never the archive's own paths)."""
    if kind == "msi":
        return _extract_msi(archive, members, dest_dir)
    os.makedirs(dest_dir, exist_ok=True)
    written = []
    if archive.endswith(".zip"):
        with zipfile.ZipFile(archive) as z:
            for save_as, tail in members.items():
                member = _pick(z.namelist(), tail)
                written.append(_write(z.open(member), os.path.join(dest_dir, save_as)))
    else:
        with tarfile.open(archive) as t:
            for save_as, tail in members.items():
                member = _pick(t.getnames(), tail)
                src = t.extractfile(member)
                if src is None:
                    raise ToolError(f"'{member}' in the archive is not a regular file")
                written.append(_write(src, os.path.join(dest_dir, save_as)))
    return written


def _write(src, dest):
    part = dest + ".part"
    with src, open(part, "wb") as out:
        shutil.copyfileobj(src, out, 1 << 20)
    # the owner's execute bit only: group and others keep what the umask gave them
    os.chmod(part, os.stat(part).st_mode | stat.S_IXUSR)
    os.replace(part, dest)
    return dest


def download(label, tools_dir, log=print, offline=False):
    """Put `label`'s program(s) into tools_dir. -> [paths]; ToolError if there is no source."""
    key = platform_key()
    source = SOURCES.get((label, key))
    if source is None:
        raise ToolError(f"no download is defined for {label} on {key}")
    log(f"{label}: {source.note}")
    try:
        paths = extract(
            fetch(source, log, offline), source.members, tools_dir, source.kind
        )
    except (OSError, zipfile.BadZipFile, tarfile.TarError) as e:
        raise ToolError(f"{type(e).__name__}: {e}") from e
    # a .dll next to 7z.exe is a companion, not a program: only the programs are run
    bad = [p for p in paths if not p.lower().endswith(".dll") and not works(p)]
    if bad:
        for p in paths:
            _remove(p)
        raise ToolError(f"downloaded but does not run here: {', '.join(bad)}")
    return paths


def _head_size(url, timeout=60):
    """Content-Length of `url` from a HEAD request (GitHub's redirects are followed); 0 = unknown."""
    if not url.startswith("https://"):
        raise ToolError(f"refusing a non-HTTPS request: {url}")
    req = urllib.request.Request(  # noqa: S310 - https only, checked above
        url, method="HEAD", headers={"User-Agent": "cloudinator-build"}
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:  # noqa: S310 - same
        return int(resp.headers.get("Content-Length") or 0)


def _archive_names(archive):
    if archive.endswith(".zip"):
        with zipfile.ZipFile(archive) as z:
            return z.namelist()
    with tarfile.open(archive) as t:
        return t.getnames()


def verify_sources(log=print):
    """Reach every download this script knows, for EVERY platform, and check it. -> [problems].

    A pinned archive is downloaded (or taken from build/cache/downloads), its SHA-256 is compared
    with the pin and the files it must contain are looked up. A rolling one (BtbN's "latest") must be
    listed in the checksums file published next to it and be reachable. Nothing is written to
    build/bin; run it after changing a URL or a pin, or when a download starts failing.
    """
    problems = []
    for (label, key), source in sorted(
        SOURCES.items(), key=lambda item: (item[0][1], item[0][0])
    ):
        name = source.url.rsplit("/", 1)[1]
        head = f"  {key.ljust(12)} {label.ljust(9)} {name}"
        try:
            if source.sha256:
                archive = fetch(source, lambda *_: None)
                detail = "SHA-256 matches the pin"
                if source.kind:
                    detail += "; MSI, unpacked on Windows only"
                else:
                    names = _archive_names(archive)
                    for tail in source.members.values():
                        _pick(names, tail)
                    detail += "; wanted files present"
            else:
                _expected_sha256(source, name)
                size = _head_size(source.url)
                if not size:
                    raise ToolError("reachable, but the server gives no size")
                detail = (
                    f"listed in the published checksums; {size / 1e6:.0f} MB, reachable"
                )
            log(f"{head}  OK      {detail}")
        except (ToolError, OSError, zipfile.BadZipFile, tarfile.TarError) as e:
            problems.append(f"{key} {label}: {e}")
            log(f"{head}  FAILED  {e}")
    return problems


# --------------------------------------------------------------------------- the public entry


def resolve(tools_dir=TOOLS_DIR, offline=False, log=print):
    """Find (and unless `offline` fetch) everything the build bundles.

    -> ({label: Found}, [problems]). A problem is text for the operator: what is missing and the
    command that fixes it. Nothing outside tools_dir / build/cache is written. `offline` still
    unpacks an archive downloaded (and verified) on an earlier run."""
    found, problems = {}, []
    wanted = (
        (FFMPEG, (FFMPEG, FFPROBE), True),
        (RAR, RAR_TOOLS, False),
    )
    for label, names, together in wanted:
        hits = _locate(tools_dir, names, together)
        choice = next((h for h in hits if h[2]), None)
        if choice is None:
            try:
                download(label, tools_dir, log, offline)
                hits = _locate(tools_dir, names, together)
                choice = next((h for h in hits if h[2]), None)
            except ToolError as e:
                log(f"{label}: {e}")
        if choice is None and hits:  # only a non-portable hit exists
            choice = hits[0]
        if choice is None:
            problems.append(f"{label} not found ({_why_missing(label, offline)})")
            continue
        paths, how, portable = choice
        shown = (FFMPEG, FFPROBE) if together else (RAR,)
        for lbl, path in zip(shown, paths, strict=True):
            item = Found(lbl, path, how, portable)
            if not portable:
                item.warnings.append(
                    "not portable (it needs this machine's own libraries): fine for a build "
                    "you run here, not for one you ship"
                )
            found[lbl] = item
    return found, problems


def _why_missing(label, offline):
    key = platform_key()
    lines = _HINTS.get(key.split("-")[0], ())
    base = f"no download is defined for {key}"
    if (label, key) in SOURCES:
        base = (
            "offline, nothing downloaded yet"
            if offline
            else "download failed, see above"
        )
    return base + ("; " + " | ".join(lines) if lines else "")


def bundle(found, dest):
    """Copy exactly the chosen programs (and 7z.dll beside 7z.exe) into dest. Nothing else from
    the tools folder is copied, so a stray ffplay.exe never reaches the zip."""
    os.makedirs(dest, exist_ok=True)
    copied = []
    for item in found.values():
        for src in [item.path, *_companions(item.path)]:
            target = os.path.join(dest, os.path.basename(src))
            if not os.path.exists(target):
                shutil.copy2(src, target)
                copied.append(os.path.basename(src))
    return copied


def report(found, problems, log=print):
    width = max([len(lbl) for lbl in found] + [8])
    for lbl, item in found.items():
        log(f"  {lbl.ljust(width)}  {item.how.ljust(10)}  {item.path}")
        for w in item.warnings:
            log(f"  {' ' * width}  WARNING: {w}")
    for p in problems:
        log(f"  MISSING: {p}")


def main(argv=None):
    ap = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawTextHelpFormatter
    )
    ap.add_argument(
        "--tools-dir",
        default=TOOLS_DIR,
        help="where your own copies live / go (build/bin)",
    )
    ap.add_argument(
        "--offline",
        dest="offline",
        action="store_true",
        help="no network: use build/bin, installed tools and archives already downloaded",
    )
    ap.add_argument(
        "--verify-sources",
        dest="verify_sources",
        action="store_true",
        help="check every pinned download for every platform (SHA-256, contents, reachability)",
    )
    args = ap.parse_args(argv)
    if args.verify_sources:
        print("Checking every download this script knows (all platforms):")
        bad = verify_sources()
        print(f"{len(bad)} problem(s)" if bad else "all downloads verified")
        return 1 if bad else 0
    print(f"Platform: {platform_key()}   tools folder: {args.tools_dir}")
    found, problems = resolve(args.tools_dir, args.offline)
    report(found, problems)
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main())
