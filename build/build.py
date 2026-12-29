#!/usr/bin/env python
"""
Local Nuitka build for CloudinatorFTP. Everything it creates lives under build/.

    .venv/Scripts/python build/build.py              # preflight -> build -> bundle tools -> tests
    .venv/Scripts/python build/build.py --zip        # same, then zip + SHA-256 (only if tests pass)
    .venv/Scripts/python build/build.py --test-only  # re-run the tests on the existing build
    .venv/Scripts/python build/build.py --stage      # fresh copy of the dist in build/run to poke at
    .venv/Scripts/python build/build.py --clean      # delete build/out and build/run (keeps cache)
    .venv/Scripts/python build/build.py --fetch-tools   # only find / download ffmpeg, ffprobe, RAR tool
    .venv/Scripts/python build/build.py --offline    # never download (archives already fetched are reused)
    .venv/Scripts/python build/build.py --editable prod_server   # ship one more module as plain source
    .venv/Scripts/python build/build.py --compile-config         # compile config.py too (not editable)
    .venv/Scripts/python build/build.py --include-package=foo    # unknown flags go to Nuitka

A "complete" build means every feature works, not just that the server starts. So the pipeline:

  1. preflight  Python deps importable, every third-party import in the repo (and in manage.py)
                covered by a self-test check, ffmpeg + ffprobe + an unrar tool + libvips available,
                and every script's `if __name__ == "__main__"` block still what entry.py replays.
                Fails in seconds, before the long compile, with what to fix. The big programs are
                found or downloaded by fetch_tools.py (not in git, see its docstring). (--allow-partial
                downgrades the non-Python items to warnings and builds a reduced edition.)
  2. build      Nuitka standalone build into build/out/entry.dist. The exe acts like `python`
                for the repo's own scripts (see entry.py), so nothing is monkeypatched.
  3. bundle     ffmpeg/ffprobe/a RAR tool go into <dist>/bin (the app puts it on PATH); config.py is
                copied as plain source next to the exe so it stays editable after the build;
                manage.sh / manage.cmd wrap the exe's manage commands. On Linux install.sh (the
                command-line installer) and BUILD_INFO (the CPU it was built for) go in too.
  4. selftest   `cloudinator --cloudinator-role selftest` on a staged copy: every dependency does
                real work (pptx, wsgidav PROPFIND, PPMd 7z, WebP, HLS transcode, impacket, ...),
                and the spawn / config / manage-path contracts hold through the real exe.
  5. smoke      smoke.py boots the real exe on a staged copy and talks to it over HTTPS, SFTP,
                FTPS and WebDAV, logs in, downloads a file, kills the parent to test the orphan
                guard, then drives start / status / restart-webdav / stop / config / tools the
                way an operator would.
  6. zip        Only after 4 and 5 pass. Windows: build/cloudinator-windows-<cpu>.zip. Linux:
                build/cloudinator-linux-<cpu>.tar.gz (keeps permissions), unpacked and installed
                with `sudo ./install.sh` (or `./install.sh` for one user). Both get a .sha256.

Result: build/out/entry.dist/cloudinator[.exe]. Never run the exe inside the dist folder: the app
writes its db, keys, certs and logs next to itself. Tests always use a staged copy in build/run.

Using the result (same names as manage.sh; `cloudinator help` lists them):
    cloudinator                       interactive console: the manage menu (stays open); stdin or
                                      stdout redirected: the server in the foreground
    cloudinator run                   the server in the foreground (Ctrl+C stops it)
    cloudinator start | stop | status | restart | logs -f              cloudinator manage-users
    cloudinator config set PORT=8443  cloudinator version-manage | purge-versions | help
    manage.sh / manage.cmd            the same commands; no argument = the menu
Settings: server_config.json / storage_config.json / config.py next to the exe. config.py is plain
source there (edit constants such as ALLOWED_EXTENSIONS, restart); the rest is compiled.

The programs ffmpeg, ffprobe and a RAR tool come from, in this order: build/bin (put your own
there: ffmpeg(.exe), ffprobe(.exe), UnRAR.exe or 7z.exe + 7z.dll; they always win), the usual
install folders and PATH (only if portable), then a pinned, SHA-256-checked download into build/bin.
`build.py --fetch-tools` does just that step. Details and the exact sources: build/fetch_tools.py.
"""

import argparse
import ast
import filecmp
import hashlib
import importlib.util
import os
import platform
import re
import shutil
import stat
import subprocess
import sys
import tarfile
import tempfile

BUILD = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(
    0, BUILD
)  # `import fetch_tools` / `entry` / `selftest` work from any working folder

import fetch_tools  # noqa: E402 - needs the path line above

ROOT = os.path.dirname(BUILD)
OUT = os.path.join(BUILD, "out")
CACHE = os.path.join(BUILD, "cache")
ENTRY = os.path.join(BUILD, "entry.py")
DIST = os.path.join(OUT, "entry.dist")
RUN = os.path.join(BUILD, "run")
INSTALLER = os.path.join(BUILD, "install.sh")
TOOLS_DIR = fetch_tools.TOOLS_DIR

EXE = "cloudinator.exe" if os.name == "nt" else "cloudinator"

# Imported by name at runtime (importlib.import_module in protocol_manager.py), so Nuitka cannot
# discover them by following imports.
DYNAMIC_MODULES = ("sftp_server", "ftp_server", "smb_server")
# Copied verbatim next to the exe: Quart resolves them relative to core.py's location.
DATA_DIRS = ("templates", "static")
# Packages whose non-Python files Nuitka does not copy on its own: python-pptx's default.pptx and
# theme templates, WsgiDAV's directory-browser html/css/js. The self-test fails without them.
PACKAGE_DATA = ("pptx", "wsgidav")
# Created by the app at runtime next to the exe (db/ holds secret.key, session.secret, the SFTP
# host key and the TLS key). Their presence means the dist was run and must not be shipped.
STATE_NAMES = (
    "__pycache__",
    "db",
    "cache",
    "logs",
    "versions",
    ".manage_pids",
    "server_config.json",
    "storage_config.json",
)
# Shipped as plain .py next to the exe instead of being compiled, so they stay editable "like
# running the source". config.py is the one that matters: ALLOWED_EXTENSIONS and friends are
# constants that server_config.json does not store, and tools/setup_storage.py wants ./config.py.
# More can be added with --editable NAME (top-level modules of the repo only).
EDITABLE_DEFAULT = ("config",)
# build-only modules that get compiled into the exe and may import third-party packages
BUILD_MODULES = ("entry.py", "manage.py")
# Optional backports of standard-library modules: {top-level name: first Python that has the stdlib
# module}. helpers/version_zstd.py tries `compression.zstd` (3.14) and only then `backports.zstd`,
# so on 3.14+ the backport is never imported and must not be demanded (or tested) here.
STDLIB_BACKPORTS = {"backports": (3, 14)}
# What rarfile can drive for RAR previews (its own list of tool names).
RAR_TOOLS = fetch_tools.RAR_TOOLS


# --------------------------------------------------------------------------- preflight


def _local_names():
    names = {f[:-3] for f in os.listdir(ROOT) if f.endswith(".py")}
    return names | {"routes", "helpers", "tools"}


def _imports_of(path):
    """Every absolute import in a source file, nested ones included: (dotted name, ...)."""
    with open(path, encoding="utf-8") as f:
        tree = ast.parse(f.read())
    names = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            names += [a.name for a in node.names]
        elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
            names.append(node.module)
    return names


def shipped_third_party_imports():
    """{top-level module: [files]} for every third-party import in the code that ships."""
    std, local, found = set(sys.stdlib_module_names), _local_names(), {}
    local |= {os.path.splitext(fn)[0] for fn in BUILD_MODULES} | {"selftest", "smoke"}
    sources = [
        (os.path.join(sub, fn), os.path.join(ROOT, sub, fn))
        for sub in ("", "routes", "helpers", "tools")
        for fn in sorted(os.listdir(os.path.join(ROOT, sub)))
        if fn.endswith(".py")
    ]
    sources += [
        (os.path.join("build", fn), os.path.join(BUILD, fn)) for fn in BUILD_MODULES
    ]
    for shown, path in sources:
        for name in _imports_of(path):
            top = name.split(".")[0]
            if top in STDLIB_BACKPORTS and sys.version_info >= STDLIB_BACKPORTS[top]:
                continue
            if top not in std and top not in local:
                found.setdefault(top, []).append(shown)
    return found


def _dotted(node):
    parts = []
    while isinstance(node, ast.Attribute):
        parts.append(node.attr)
        node = node.value
    if isinstance(node, ast.Name):
        parts.append(node.id)
        return ".".join(reversed(parts))
    return None


def _is_main_test(test):
    return (
        isinstance(test, ast.Compare)
        and isinstance(test.left, ast.Name)
        and test.left.id == "__name__"
        and any(
            isinstance(c, ast.Constant) and c.value == "__main__"
            for c in test.comparators
        )
    )


def shadow_problems():
    """Nuitka puts the main script's folder (build/) first on its module search path, so a
    build/<name>.py hides a repo module or package of the same name inside the compiled exe.
    5.50.0 shipped a build/tools.py that hid the repo's tools/ package and every manage tool
    failed with `No module named 'tools.kick_sessions'`: refuse such a name before compiling.
    """
    top = set()
    for name in os.listdir(ROOT):
        path = os.path.join(ROOT, name)
        if name.endswith(".py"):
            top.add(name[:-3])
        elif os.path.isdir(path) and not name.startswith((".", "_")):
            if any(f.endswith(".py") for f in os.listdir(path)):
                top.add(name)
    top.discard("build")  # build.py inside the folder build/ is this script itself
    return [
        f"build/{f} would hide the repo's {f[:-3]} (module or package) in the compiled "
        f"exe: rename build/{f}"
        for f in sorted(os.listdir(BUILD))
        if f.endswith(".py") and f[:-3] in top
    ]


def launcher_problems():
    """entry.py replays each script's `if __name__ == "__main__":` block by calling what it
    calls (compiled modules cannot be run with runpy). If one of those blocks changes, the exe
    would quietly do something different from `python <script>`: fail the build instead.
    """
    import builtins

    sys.path.insert(0, BUILD)
    import entry  # noqa: PLC0415 - no import-time side effects

    problems = []
    for rel, expected in entry.CONTRACT.items():
        path = os.path.join(ROOT, *rel.split("/"))
        if not os.path.isfile(path):
            problems.append(f"{rel}: not found (entry.py replays its __main__ block)")
            continue
        with open(path, encoding="utf-8") as f:
            tree = ast.parse(f.read())
        blocks = [
            n for n in tree.body if isinstance(n, ast.If) and _is_main_test(n.test)
        ]
        if len(blocks) != 1:
            problems.append(
                f'{rel}: expected one `if __name__ == "__main__"` block, found {len(blocks)}'
            )
            continue
        calls = {
            _dotted(n.func) for n in ast.walk(blocks[0]) if isinstance(n, ast.Call)
        }
        calls = {
            c
            for c in calls
            if c and c not in entry.MAIN_BLOCK_IGNORED and c not in dir(builtins)
        }
        if calls != expected:
            problems.append(
                f"{rel}: its __main__ block now calls {sorted(calls)} but entry.py replays "
                f"{sorted(expected)}; update entry.py (and CONTRACT) to match"
            )
    return problems


def editable_imports(modules):
    """Everything the plain-source modules import. Nuitka no longer reads them, so whatever only
    they use has to be requested for the exe explicitly: stdlib (os, json, platform, ...), the
    repo's own modules (paths, version_engine) and importlib.import_module("name") targets.
    """
    local = _local_names()
    wanted = set()
    for m in modules:
        path = os.path.join(ROOT, m + ".py")
        names = list(_imports_of(path))
        with open(path, encoding="utf-8") as f:
            names += re.findall(r"import_module\(\s*[\"']([\w.]+)[\"']", f.read())
        for name in names:
            top = name.split(".")[0]
            if top in local:
                if os.path.exists(
                    os.path.join(ROOT, *top.split(".")) + ".py"
                ) or os.path.isdir(os.path.join(ROOT, top)):
                    wanted.add(name)
            elif importlib.util.find_spec(top):
                wanted.add(name)
    return sorted(wanted - set(modules))


def _nuitka_supports(flag):
    out = subprocess.run(  # noqa: S603
        [sys.executable, "-m", "nuitka", "--help"],
        capture_output=True,
        text=True,
        check=False,
    )
    return flag in out.stdout


def _libvips_problem():
    try:
        import pyvips

        out = pyvips.Image.new_from_array([[0, 255], [255, 0]]).write_to_buffer(".webp")
        return None if out[:4] == b"RIFF" else "libvips loaded but cannot write WebP"
    except Exception as e:  # noqa: BLE001
        return (
            f"{type(e).__name__}: {e}  (pip install 'pyvips[binary]' in the build venv)"
        )


def preflight(tools_dir, allow_partial, editable, offline=False):
    sys.path.insert(0, BUILD)
    import selftest  # noqa: PLC0415 - has no import-time side effects

    fatal, warnings = [], []

    if not getattr(sys, "_is_gil_enabled", lambda: True)():
        fatal.append("this is a free-threaded Python; use the standard build")
    if importlib.util.find_spec("nuitka") is None:
        fatal.append(f"Nuitka is not installed: {sys.executable} -m pip install nuitka")

    fatal += shadow_problems()
    fatal += launcher_problems()
    for m in editable:
        if not os.path.isfile(os.path.join(ROOT, m + ".py")):
            fatal.append(
                f"--editable {m}: {m}.py is not a top-level module of the repo"
            )
    if (
        editable
        and importlib.util.find_spec("nuitka")
        and not _nuitka_supports("--no-deployment-flag")
    ):
        fatal.append(
            "this Nuitka cannot load plain-source modules next to the exe "
            "(no --no-deployment-flag); upgrade Nuitka or use --compile-config"
        )

    used = shipped_third_party_imports()
    for top, files in sorted(used.items()):
        if importlib.util.find_spec(top) is None:
            fatal.append(
                f"'{top}' is imported by {files[0]} but is not installed in this venv"
            )
    for top in sorted(set(used) - selftest.covered()):
        fatal.append(
            f"'{top}' is imported by {used[top][0]} but no selftest.py check covers it; add one so "
            "the build cannot ship it untested"
        )

    external, found = [], {}
    if not fatal:  # no point fetching 200+ MB for a build that cannot start anyway
        print("Looking for ffmpeg, ffprobe and a RAR tool ...")
        found, missing = fetch_tools.resolve(
            tools_dir, offline=offline or allow_partial
        )
        fetch_tools.report(found, [])
        external += missing
    problem = _libvips_problem()
    if problem:
        external.append(f"libvips: {problem}")
    (warnings if allow_partial else fatal).extend(external)

    print(f"Python {platform.python_version()} ({sys.executable})")
    print(f"Third-party packages used by the app: {', '.join(sorted(used))}")
    print(
        f"Modules shipped as editable plain source: {', '.join(editable) or '(none)'}"
    )
    for w in warnings:
        print("WARNING (partial build):", w)
    if fatal:
        print("\nPreflight failed; nothing was compiled:")
        for f in fatal:
            print("  -", f)
        sys.exit(1)
    print("Preflight passed.")
    return found


# --------------------------------------------------------------------------- build


# Nuitka prints thousands of progress lines (a dependency walk per .pyd, a line per encodings.*
# module, a line per data file). They all go to build/out/nuitka.log; the console shows the rest.
_QUIET = (
    "Nuitka-Inclusion:",
    "Nuitka-Progress: Doing module dependency",
    "Nuitka-Progress: Doing module local optimizations",
    "Nuitka-Progress: Finished with the module",
    "Nuitka-Plugins:data-files: Included data file",
    "Detecting used DLLs",
    "Download ",
)


def _show_line(line, state):
    """Should this Nuitka output line reach the console? (Everything is in the log file.)"""
    if not line.strip() or line.startswith(_QUIET):
        return False
    if line.startswith("Nuitka-Options: Included data file '"):
        state["hide_options"] = True  # its wrapped second line follows
        return False
    if line.startswith("Nuitka-Options:") and state.get("hide_options"):
        state["hide_options"] = False
        return False
    state["hide_options"] = False
    if line.startswith("Nuitka-Progress: Optimizing module"):
        state["optimizing"] = state.get("optimizing", 0) + 1
        return state["optimizing"] % 50 == 1  # one line in 50
    return True


def run_nuitka(cmd, env, verbose):
    """Run Nuitka, write its whole output to build/out/nuitka.log, show a filtered view."""
    os.makedirs(OUT, exist_ok=True)
    log_path = os.path.join(OUT, "nuitka.log")
    env = {**env, "PYTHONIOENCODING": "utf-8"}
    state, shown, total = {}, 0, 0
    with (
        open(log_path, "w", encoding="utf-8", newline="\n") as log,
        subprocess.Popen(  # noqa: S603
            cmd,
            cwd=ROOT,
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            encoding="utf-8",
            errors="replace",
            bufsize=1,
        ) as proc,
    ):
        for raw in proc.stdout:
            line = raw.rstrip()
            log.write(line + "\n")
            total += 1
            if verbose or _show_line(line, state):
                shown += 1
                print(line, flush=True)
        code = proc.wait()
    print(f"Nuitka output: {shown} of {total} lines shown; all of it is in {log_path}")
    if code:
        with open(log_path, encoding="utf-8") as f:
            tail = f.read().splitlines()[-40:]
        print("--- last 40 lines of the Nuitka log ---")
        print("\n".join(tail))
        raise subprocess.CalledProcessError(code, cmd)


def build(extra, editable, verbose=False):
    cmd = [
        sys.executable,
        "-m",
        "nuitka",
        "--mode=standalone",
        f"--output-dir={OUT}",
        "--output-filename=cloudinator",
        "--assume-yes-for-downloads",
        "--show-progress",
        "--low-memory",
        f"--report={os.path.join(OUT, 'compilation-report.xml')}",
        "--include-package=wsgidav",
        "--nofollow-import-to=tests",
    ]
    cmd += [f"--include-module={m}" for m in DYNAMIC_MODULES]
    cmd += [f"--include-package-data={p}" for p in PACKAGE_DATA]
    if editable:
        # Left out of the compile and copied next to the exe by bundle_editable(). Without the
        # second flag Nuitka blocks the import at run time even when the .py file is there.
        cmd += [f"--nofollow-import-to={m}" for m in editable]
        cmd.append("--no-deployment-flag=excluded-module-usage")
        cmd += [f"--include-module={m}" for m in editable_imports(editable)]
    if importlib.util.find_spec(
        "_libvips"
    ):  # pyvips[binary] ships libvips as a top-level module
        cmd.append("--include-module=_libvips")
    cmd += [f"--include-data-dir={os.path.join(ROOT, d)}={d}" for d in DATA_DIRS]
    cmd += [*extra, ENTRY]

    shutil.rmtree(
        DIST, ignore_errors=True
    )  # never build over a dist that may have been run
    env = dict(os.environ)
    env["PYTHONPATH"] = ROOT + os.pathsep + env.get("PYTHONPATH", "")
    env["NUITKA_CACHE_DIR"] = CACHE
    print("Running:", " ".join(cmd))
    run_nuitka(cmd, env, verbose)


def bundle_tools(found):
    """Copy ffmpeg/ffprobe/the RAR tool into <dist>/bin (entry.py puts it first on PATH).
    Only those: whatever else sits in build/bin (ffplay.exe, say) is not shipped."""
    bin_dir = os.path.join(DIST, "bin")
    os.makedirs(bin_dir, exist_ok=True)
    fetch_tools.bundle(found, bin_dir)
    print("Bundled into bin/:", ", ".join(sorted(os.listdir(bin_dir))) or "(nothing)")


def bundle_editable(editable):
    """Copy the plain-source modules next to the exe, byte for byte."""
    for m in editable:
        shutil.copy2(os.path.join(ROOT, m + ".py"), os.path.join(DIST, m + ".py"))
    if editable:
        print(
            "Editable plain source next to the exe:",
            ", ".join(m + ".py" for m in editable),
        )


def _make_executable(path):
    """Add the owner's execute bit and nothing else: what group and others may do stays as the
    umask made it (a fixed 0o755 would widen it)."""
    os.chmod(path, os.stat(path).st_mode | stat.S_IXUSR)


def _text_of(path):
    with open(path, encoding="utf-8") as f:
        return f.read()


def bundle_wrappers():
    """manage.sh / manage.cmd: the manage.sh habit (`./manage.sh start`) for the compiled build."""
    sh = os.path.join(DIST, "manage.sh")
    with open(sh, "w", encoding="utf-8", newline="\n") as f:
        f.write(
            "#!/bin/sh\n"
            "# manage.sh for the compiled build: same commands as the source tree's manage.sh,\n"
            "# built into the program itself. `./manage.sh help` lists them.\n"
            "# No argument = the interactive menu, which stays open (`run` starts the server).\n"
            '[ "$#" -eq 0 ] && set -- menu\n'
            f'exec "$(dirname "$0")/{EXE}" "$@"\n'
        )
    _make_executable(sh)
    if os.name == "nt":
        with open(
            os.path.join(DIST, "manage.cmd"), "w", encoding="ascii", newline="\r\n"
        ) as f:
            f.write(
                "@echo off\r\n"
                ":: No argument = the interactive menu, which stays open (`run` starts the server).\r\n"
                ":: A goto, not a ( ) block: an argument with a ) would break one.\r\n"
                'if "%~1"=="" goto menu\r\n'
                f'"%~dp0{EXE}" %*\r\n'
                "exit /b\r\n"
                ":menu\r\n"
                f'"%~dp0{EXE}" menu\r\n'
                "exit /b\r\n"
            )
    print("Wrote manage.sh" + (" and manage.cmd" if os.name == "nt" else ""))


def archive_name():
    """cloudinator-<os>-<cpu>: the archive and (on Linux) its top-level folder."""
    return f"cloudinator-{platform.system().lower()}-{platform.machine().lower()}"


def bundle_installer():
    """Linux: install.sh (the command-line installer) and BUILD_INFO next to the program.

    install.sh refuses to install a build made for another CPU by reading BUILD_INFO. Windows
    has no installer: the folder is simply unpacked.
    """
    if os.name == "nt":
        return
    sh = os.path.join(DIST, "install.sh")
    shutil.copyfile(INSTALLER, sh)
    _make_executable(sh)
    with open(
        os.path.join(DIST, "BUILD_INFO"), "w", encoding="utf-8", newline="\n"
    ) as f:
        f.write(
            f"os={platform.system().lower()}\narch={platform.machine().lower()}\n"
            f"python={platform.python_version()}\n"
        )
    print("Wrote install.sh and BUILD_INFO")


def _count_files(path):
    return sum(len(files) for _, _, files in os.walk(path))


def _vendored_lib_pairs():
    """(untouched copy in the build venv, copy inside the dist) for the libvips of pyvips-binary."""
    spec = importlib.util.find_spec("_libvips")
    if sys.platform != "linux" or not spec or not spec.origin:
        return []
    libdir = os.path.join(os.path.dirname(spec.origin), "pyvips_binary.libs")
    if not os.path.isdir(libdir):
        return []
    pairs = []
    for name in sorted(os.listdir(libdir)):
        for folder, _dirs, files in os.walk(DIST):
            if name in files:
                pairs.append((os.path.join(libdir, name), os.path.join(folder, name)))
    return pairs


def restore_vendored_libs():
    """Linux: put the untouched libvips of the pyvips-binary wheel back into the dist.

    Nuitka rewrites the RPATH of every shared library it copies (patchelf). The libvips that the
    wheel vendors is an auditwheel build that was patched once already, and the second patch
    breaks it: its own constructor crashes while the library is loaded, so `import pyvips`
    ended the whole program with a segmentation fault (the self-test died with exit code 139
    right after the watchdog check). The library needs no RPATH (it only depends on system
    libraries) and `_libvips.so` finds it next to itself, so the original file goes back.
    Reproduced and fixed with a three-line program that only imports pyvips.
    """
    for original, target in _vendored_lib_pairs():
        if not filecmp.cmp(original, target, shallow=False):
            shutil.copyfile(original, target)  # keeps the mode Nuitka gave the file
            print(
                f"Restored {os.path.relpath(target, DIST)} (Nuitka's patched copy crashes)"
            )


def _sh_syntax_error(path):
    """True when `sh -n` rejects the script (the noqa marks sit on the lines Ruff reports)."""
    cmd = ["sh", "-n", path]  # noqa: S607 - sh is looked up on PATH on purpose
    return subprocess.run(cmd, check=False).returncode != 0  # noqa: S603


def verify(allow_partial, editable):
    exe = os.path.join(DIST, EXE)
    problems = []
    if not os.path.isfile(exe):
        problems.append(f"missing executable: {exe}")
    for d in DATA_DIRS:
        src, dst = os.path.join(ROOT, d), os.path.join(DIST, d)
        if not os.path.isdir(dst):
            problems.append(f"{d}/ was not copied into the dist folder")
        elif _count_files(src) != _count_files(dst):
            problems.append(
                f"{d}/: {_count_files(src)} files in repo, {_count_files(dst)} in dist"
            )
    for m in editable:
        src, dst = os.path.join(ROOT, m + ".py"), os.path.join(DIST, m + ".py")
        if not os.path.isfile(dst):
            problems.append(f"{m}.py (editable) is not next to the exe")
        elif not filecmp.cmp(src, dst, shallow=False):
            problems.append(f"{m}.py in the dist differs from the repo's")
    for wrapper in ("manage.sh", "manage.cmd") if os.name == "nt" else ("manage.sh",):
        path = os.path.join(DIST, wrapper)
        if not os.path.isfile(path):
            problems.append(f"{wrapper} wrapper missing from the dist")
        elif "menu" not in _text_of(path):
            problems.append(
                f"{wrapper} would start the server when run with no argument"
            )
    if os.name != "nt":
        inst = os.path.join(DIST, "install.sh")
        info = os.path.join(DIST, "BUILD_INFO")
        if not os.path.isfile(inst) or not os.access(inst, os.X_OK):
            problems.append("install.sh is missing from the dist or not executable")
        elif _sh_syntax_error(inst):
            problems.append("install.sh has a syntax error (sh -n)")
        if not os.path.isfile(info):
            problems.append("BUILD_INFO is missing from the dist")
    for original, target in _vendored_lib_pairs():
        if not filecmp.cmp(original, target, shallow=False):
            problems.append(
                f"{os.path.relpath(target, DIST)} is not the wheel's original (Nuitka's patch breaks it)"
            )
    if not allow_partial:
        have = {
            os.path.splitext(n)[0].lower()
            for n in os.listdir(os.path.join(DIST, "bin"))
        }
        for need in ("ffmpeg", "ffprobe"):
            if need not in have:
                problems.append(f"bin/{need} missing from the dist")
        if not have & set(RAR_TOOLS):
            problems.append("no rar tool in bin/")
    for p in problems:
        print("CHECK FAILED:", p)
    if problems:
        sys.exit(1)
    print(f"Structure checks passed. Built: {exe}")


# --------------------------------------------------------------------------- tests


def _runtime_state(folder):
    return [n for n in STATE_NAMES if os.path.exists(os.path.join(folder, n))]


def stage():
    if not os.path.isdir(DIST):
        sys.exit("Nothing to stage: build first.")
    if _runtime_state(DIST):
        sys.exit(
            f"{DIST} has been run (found {_runtime_state(DIST)}). Rebuild with --clean first."
        )
    shutil.rmtree(RUN, ignore_errors=True)
    shutil.copytree(DIST, RUN)
    return os.path.join(RUN, EXE)


def run_selftest(allow_partial):
    exe = stage()
    cmd = [exe, "--cloudinator-role", "selftest"] + (
        ["--skip-external"] if allow_partial else []
    )
    env = dict(
        os.environ,
        CLOUDINATOR_FTP_ROOT=tempfile.mkdtemp(prefix="cloudinator-selftest-"),
        # Through a pipe (`| tee build-log.txt`) Python buffers its output, and a run that is
        # killed or crashes would lose every line it had printed: show each line at once.
        PYTHONUNBUFFERED="1",
    )
    print("\n=== selftest ===", flush=True)
    code = subprocess.run(cmd, cwd=RUN, env=env).returncode  # noqa: S603
    if code < 0:
        print(
            f"selftest was ended by signal {-code} (9 = killed, often out of memory; "
            "11 = crashed): see the lines above for the last check that ran",
            flush=True,
        )
    elif code:
        print(f"selftest exited with code {code}", flush=True)
    return code == 0


def run_smoke():
    sys.path.insert(0, BUILD)
    import smoke  # noqa: PLC0415

    exe = stage()  # fresh copy: the self-test just wrote logs/ into the previous one
    print("\n=== smoke (live boot) ===")
    return smoke.run([exe], RUN) == 0


def run_tests(allow_partial):
    ok_self = run_selftest(allow_partial)
    ok_smoke = run_smoke()
    print(
        f"\nselftest: {'PASS' if ok_self else 'FAIL'}   smoke: {'PASS' if ok_smoke else 'FAIL'}"
    )
    return ok_self and ok_smoke


# --------------------------------------------------------------------------- packaging


def pack():
    leftover = _runtime_state(DIST)
    if leftover:
        sys.exit(
            f"Refusing to pack: {DIST} contains runtime state {leftover} (keys, db, certs). Rebuild with --clean."
        )
    name = archive_name()
    if os.name == "nt":
        archive = shutil.make_archive(
            os.path.join(BUILD, name), "zip", root_dir=OUT, base_dir="entry.dist"
        )
    else:
        # A tar keeps permissions and symlinks (a zip may lose the executable bits) and the
        # top-level folder is named like the archive, so `tar xzf` then `cd` and `./install.sh`.
        archive = os.path.join(BUILD, name + ".tar.gz")
        with tarfile.open(archive, "w:gz") as tar:
            tar.add(DIST, arcname=name)
    digest = hashlib.sha256()
    with open(archive, "rb") as f:
        for block in iter(lambda: f.read(1 << 20), b""):
            digest.update(block)
    with open(archive + ".sha256", "w", encoding="utf-8") as f:
        f.write(f"{digest.hexdigest()}  {os.path.basename(archive)}\n")
    print(f"Packed {archive}\nSHA-256 {digest.hexdigest()}")


def main():
    sys.stdout.reconfigure(
        line_buffering=True
    )  # keep our lines in order with the child's
    ap = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawTextHelpFormatter
    )
    ap.add_argument(
        "--clean", action="store_true", help="delete build/out and build/run, then exit"
    )
    ap.add_argument(
        "--stage",
        action="store_true",
        help="copy the dist to build/run for manual testing, then exit",
    )
    ap.add_argument(
        "--test-only",
        action="store_true",
        help="re-run selftest + smoke on the existing build",
    )
    ap.add_argument(
        "--no-test", action="store_true", help="skip selftest + smoke (not recommended)"
    )
    ap.add_argument(
        "--zip",
        action="store_true",
        help="zip the result with a SHA-256 file (after the tests pass)",
    )
    ap.add_argument(
        "--allow-partial",
        action="store_true",
        help="build without ffmpeg/rar tool/libvips (reduced edition)",
    )
    ap.add_argument(
        "--editable",
        action="append",
        default=[],
        metavar="MODULE",
        help="also ship this top-level module as plain source next to the exe (repeatable)",
    )
    ap.add_argument(
        "--compile-config",
        action="store_true",
        help="compile config.py into the exe too (it is shipped as editable source by default)",
    )
    ap.add_argument(
        "--tools-dir",
        default=TOOLS_DIR,
        help="folder with ffmpeg, ffprobe, unrar (default build/bin); downloads land here too",
    )
    ap.add_argument(
        "--verbose",
        action="store_true",
        help="show every Nuitka line (default: filtered; the whole output is in build/out/nuitka.log)",
    )
    ap.add_argument(
        "--offline",
        action="store_true",
        help="never download; archives fetched earlier (build/cache/downloads) are still unpacked",
    )
    ap.add_argument(
        "--fetch-tools",
        action="store_true",
        help="only find / download ffmpeg, ffprobe and the RAR tool, then exit",
    )
    args, extra = ap.parse_known_args()
    editable = [] if args.compile_config else list(EDITABLE_DEFAULT)
    editable += [m for m in args.editable if m not in editable]

    if args.clean:
        shutil.rmtree(OUT, ignore_errors=True)
        shutil.rmtree(RUN, ignore_errors=True)
        print(f"Removed {OUT} and {RUN}")
        return
    if args.stage:
        exe = stage()
        print(f"Staged a fresh copy in {RUN}")
        print("Stop any other CloudinatorFTP first, then from Git Bash:")
        print(
            f'  CLOUDINATOR_FTP_ROOT="$(pwd -W)/build/run/storage" "build/run/{os.path.basename(exe)}" start'
        )
        print(f"  build/run/{os.path.basename(exe)} status | logs -f | stop | help")
        return
    if args.fetch_tools:
        found, problems = fetch_tools.resolve(args.tools_dir, offline=args.offline)
        fetch_tools.report(found, problems)
        sys.exit(1 if problems else 0)
    if args.test_only:
        sys.exit(0 if run_tests(args.allow_partial) else 1)

    found = preflight(args.tools_dir, args.allow_partial, editable, args.offline)
    build(extra, editable, args.verbose)
    restore_vendored_libs()
    bundle_tools(found)
    bundle_editable(editable)
    bundle_wrappers()
    bundle_installer()
    verify(args.allow_partial, editable)
    if not args.no_test and not run_tests(args.allow_partial):
        sys.exit(
            "Tests failed: not packing. Fix the failures above (--test-only re-runs them)."
        )
    if args.zip:
        pack()


if __name__ == "__main__":
    main()
