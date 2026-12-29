"""
Nuitka entry point for CloudinatorFTP (build-only; lives in build/, not part of the repo).

The exe behaves like a Python interpreter that happens to contain the whole project, so the repo
runs unmodified and nothing is monkeypatched:

  * The repo starts its helpers as `[sys.executable, <script>.py, ...]` (protocol_manager ->
    webdav_server.py, version_engine -> version_engine.py --worker, smb_setup -> itself for UAC)
    and manage.sh runs `$PYTHON tools/x.py`. Inside the exe `sys.executable` IS the exe (set
    below; Nuitka leaves it pointing at a file that does not exist), and the exe understands
    `<exe> <anything>/<script>.py [args]` by script name, exactly like `python <script>.py`.
  * Before a role runs, the process is made to look like `python <script> <args>`: sys.argv,
    sys.executable and __main__.__file__ (logging_setup derives its log prefix from it, core.py
    checks argv[0]). That is all; no stdlib or repo function is replaced.
  * Compiled modules cannot be started with runpy, so each script's `if __name__ == "__main__":`
    block is replayed by calling what it calls. build.py reads those blocks with `ast` and fails
    the build if one of them no longer matches CONTRACT below, so this cannot drift silently.

Ways to start it (all equivalent where they overlap):

  cloudinator                              on an interactive console (double-click, or typed in a terminal): the
                                           manage menu, which stays open; with stdin or stdout redirected (a
                                           service, a scheduler, a pipe, the smoke test): the production server
                                           in the foreground, like `python prod_server.py`
  cloudinator run                          the production server in the foreground, always (Ctrl+C stops it)
  cloudinator start | stop | restart | status | logs | ...     manage.sh commands (see `help`)
  cloudinator config [show|get|set|list|path|init]             config.py menu / non-interactive access
  cloudinator manage-users | kick-sessions | ...               the tools/ scripts
  cloudinator <anything>/webdav_server.py                      what the repo's spawn calls use
  cloudinator --cloudinator-role selftest [--skip-external]    check every dependency works

CLOUDINATOR_DRY_RUN=1 prints what would run (one `ENTRY {json}` line) and exits; the self-test
uses it to check the spawn contract through the real exe without starting servers.
CLOUDINATOR_SELF_EXE=<path> overrides the exe path (used to test the whole chain uncompiled).

Running `python build/entry.py ...` uncompiled behaves the same, with the repo root as the app dir.
"""

import json
import multiprocessing
import os
import sys

FLAG = "--cloudinator-role"
COMPILED = "__compiled__" in globals()  # Nuitka defines this in every compiled module
HERE = os.path.dirname(os.path.abspath(__file__))
# The dist folder once compiled; the repo root when run from source (templates/, static/,
# server_config.json and every module live there).
APP_DIR = HERE if COMPILED else os.path.dirname(HERE)
EXE_NAME = "cloudinator.exe" if os.name == "nt" else "cloudinator"

# sri_validator is a repo-side dev tool and is deliberately not shipped.
TOOLS = (
    "kick_sessions",
    "manage_users",
    "purge_missing_versions",
    "reset_db",
    "revoke_sharing",
    "setup_storage",
    "smb_setup",
    "version_manage",
)
# role -> script the process pretends to be running
SCRIPTS = {
    "server": "prod_server.py",
    "webdav": "webdav_server.py",
    "version-worker": "version_engine.py",
    "config": "config.py",
    "selftest": "selftest.py",
    "echo-utf8": "selftest.py",
    "manage": "manage.py",
}
# script stem seen on a command line -> role (what `python <stem>.py` would have run)
STEM_ROLES = {
    "prod_server": "server",
    "webdav_server": "webdav",
    "version_engine": "version-worker",
    "config": "config",
    "selftest": "selftest",
    "manage": "manage",
    **{t: "tool:" + t for t in TOOLS},
}
NOT_SHIPPED = {
    "dev_server": "the Quart development server (reloader, debug) is not part of the compiled build"
}

# What each script's `if __name__ == "__main__":` block calls (builtins, sys.exit and
# traceback.print_exc left out). build.py compares this with the current sources.
CONTRACT = {
    "prod_server.py": {"asyncio.run", "_run", "_exit_if_threads_linger"},
    "webdav_server.py": {"_run_standalone"},
    "version_engine.py": {"main"},
    "config.py": {"main_configuration_menu"},
    **{f"tools/{t}.py": {"main"} for t in TOOLS},
}
MAIN_BLOCK_IGNORED = {
    "print",
    "input",
    "exit",
    "sys.exit",
    "traceback.print_exc",
    "__import__",
}


def _find_self_exe():
    """Path of this program. Nuitka's sys.executable is not reliable (see module docstring)."""
    forced = os.environ.get("CLOUDINATOR_SELF_EXE")
    if forced:
        return os.path.abspath(forced)
    if not COMPILED:
        return sys.executable
    names = [
        os.path.basename(sys.argv[0]) if sys.argv and sys.argv[0] else "",
        EXE_NAME,
    ]
    candidates = [os.path.join(APP_DIR, n) for n in names if n]
    candidates.append(sys.executable)
    for c in candidates:
        if c and os.path.isfile(c):
            return os.path.abspath(c)
    return os.path.join(APP_DIR, EXE_NAME)  # not there: the self-test reports it


def _interactive():
    """True when a person is at this console: both stdin and stdout are a terminal. A double-click
    on the exe gives exactly that; a service, a scheduled task, `> file` or a pipe does not.
    """
    try:
        return bool(
            sys.stdin and sys.stdout and sys.stdin.isatty() and sys.stdout.isatty()
        )
    except (AttributeError, ValueError, OSError):
        return False


def parse(argv):
    """argv[1:] -> (role, args). Raises SystemExit with a message for something unknown."""
    a = list(argv)
    if not a:
        return ("manage", ["menu"]) if _interactive() else ("server", [])
    if a[0] == FLAG:  # kept for the older harness and scripts
        if len(a) < 2:
            sys.exit(f"[entry] {FLAG} needs a role")
        role, rest = a[1], a[2:]
        if role == "tool":
            if not rest:
                sys.exit(f"[entry] 'tool' needs a name; available: {', '.join(TOOLS)}")
            return "tool:" + rest[0], rest[1:]
        return role, rest
    if a[0].lower().endswith(".py"):  # `python <path>/<script>.py args`
        stem = os.path.splitext(os.path.basename(a[0]))[0]
        if stem in STEM_ROLES:
            return STEM_ROLES[stem], a[1:]
        why = NOT_SHIPPED.get(stem, "it is not a script of this build")
        sys.exit(f"[entry] cannot run {os.path.basename(a[0])!r}: {why}")
    if a[0] in ("run", "serve"):  # foreground server, in this process
        return "server", a[1:]
    import manage  # noqa: PLC0415 - only needed to read its command tables

    if a[0] in manage.UTILITIES:
        return manage.UTILITIES[a[0]][0], a[1:]
    if a[0] in manage.COMMANDS or a[0] in manage.NOT_SHIPPED:
        return "manage", a
    sys.exit(f"[entry] unknown command {a[0]!r}; try `help`")


def _script_for(role):
    if role.startswith("tool:"):
        return os.path.join(APP_DIR, "tools", role[5:] + ".py")
    return os.path.join(APP_DIR, SCRIPTS[role])


def _become(role, args, script, self_exe):
    """Make this process look like `python <script> <args>` (see the module docstring)."""
    sys.modules["__main__"].__file__ = script
    sys.argv = [script, *args]
    if COMPILED or os.environ.get("CLOUDINATOR_SELF_EXE"):
        sys.executable = self_exe
    if APP_DIR not in sys.path:
        sys.path.insert(0, APP_DIR)
    # Plain-source modules (config.py) are parsed on every start; do not litter the app folder.
    sys.dont_write_bytecode = True
    # ffmpeg/ffprobe/unrar shipped in <app>/bin: routes/hls.py finds ffmpeg with shutil.which and
    # derives ffprobe from its folder, rarfile searches PATH. Children inherit the environment.
    bin_dir = os.path.join(APP_DIR, "bin")
    if os.path.isdir(bin_dir):
        os.environ["PATH"] = bin_dir + os.pathsep + os.environ.get("PATH", "")
    if role.startswith("tool:") or role == "config":
        # setup_storage.py looks for ./config.py: "run from the project directory".
        os.chdir(APP_DIR)


def _force_utf8():
    # The repo asks its children for UTF-8 with PYTHONUTF8=1, but the compiled exe does not
    # honor it (first run: both children died with UnicodeEncodeError cp1252 on an emoji the
    # moment their stdout was a pipe). Reconfigure the streams directly instead, before
    # logging_setup wraps them. On a console this is a no-op.
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except (AttributeError, ValueError, OSError):
            pass  # a replaced or closed stream cannot be reconfigured: keep it as it is


# --------------------------------------------------------------------------- roles


def _run_server():
    # prod_server does its real startup at IMPORT time (app, protocol_manager.start_all(),
    # version_engine.start()) and only runs the event loop in its __main__ block, which an
    # import never executes. So: import it, then replay that block (CONTRACT above).
    import asyncio
    import traceback

    import prod_server as mod

    try:
        asyncio.run(mod._run())
        mod._exit_if_threads_linger()
    except KeyboardInterrupt:
        sys.exit(0)
    except Exception as e:
        print(f"💥 Server error: {e}")
        traceback.print_exc()
        sys.exit(1)


def _run_webdav():
    import webdav_server as mod

    mod._run_standalone()


def _run_version_worker():
    import version_engine as mod

    mod.main()  # argparse reads --worker from sys.argv


def _quiet_broken_pipe():
    # `cloudinator config list | head`: the reader left; exit quietly instead of a traceback.
    try:
        devnull = os.open(os.devnull, os.O_WRONLY)
        os.dup2(devnull, sys.stdout.fileno())
        os.close(devnull)  # stdout keeps its own copy
    except (OSError, ValueError):
        pass  # no usable stdout left to redirect: exiting is all that remains
    sys.exit(0)


def _run_config(args):
    if args:  # non-interactive access: config get / set / list / ...
        import manage

        try:
            code = manage.config_command(args)
            sys.stdout.flush()
        except BrokenPipeError:
            _quiet_broken_pipe()
        sys.exit(code)
    import config as mod

    try:
        mod.main_configuration_menu()
    except KeyboardInterrupt:
        print("\nCancelled.")


def _run_manage(args):
    import manage

    try:
        code = manage.main(args)
        sys.stdout.flush()
    except BrokenPipeError:
        _quiet_broken_pipe()
    sys.exit(code)


def _run_selftest(args, self_cmd):
    import selftest

    sys.exit(selftest.run(self_cmd=self_cmd, argv=args))


def _run_echo_utf8():
    print(
        "\u2705 \u274c \U0001f680 \u00e9"
    )  # what config.py and friends print at startup
    sys.exit(0)


def _run_tool(name):
    # Static imports so Nuitka compiles every tool. tools/ has no __init__.py (namespace package).
    if name == "kick_sessions":
        from tools import kick_sessions as mod
    elif name == "manage_users":
        from tools import manage_users as mod
    elif name == "purge_missing_versions":
        from tools import purge_missing_versions as mod
    elif name == "reset_db":
        from tools import reset_db as mod
    elif name == "revoke_sharing":
        from tools import revoke_sharing as mod
    elif name == "setup_storage":
        from tools import setup_storage as mod
    elif name == "smb_setup":
        from tools import smb_setup as mod
    elif name == "version_manage":
        from tools import version_manage as mod
    else:
        sys.exit(f"[entry] unknown tool {name!r}; available: {', '.join(TOOLS)}")

    try:
        result = mod.main()
    except KeyboardInterrupt:
        print("\nCancelled.", file=sys.stderr)
        sys.exit(130)
    except EOFError:
        print("\nInput closed - cancelled.", file=sys.stderr)
        sys.exit(1)
    finally:
        if (
            name == "smb_setup"
        ):  # its own __main__ block keeps the (elevated) window open
            try:
                input("\nPress Enter to exit...")
            except EOFError:
                pass  # no keyboard attached: there is nobody to wait for
    sys.exit(result if isinstance(result, int) else 0)


def main():
    _force_utf8()
    multiprocessing.freeze_support()
    role, args = parse(sys.argv[1:])
    if role not in SCRIPTS and not role.startswith("tool:"):
        sys.exit(
            f"[entry] unknown role {role!r}; use one of {sorted(SCRIPTS)} or 'tool <n>'"
        )

    self_exe = _find_self_exe()
    script = _script_for(role)
    _become(role, args, script, self_exe)

    if os.environ.get("CLOUDINATOR_DRY_RUN") == "1":
        info = {
            "role": role,
            "script": os.path.basename(script),
            "args": args,
            "executable": sys.executable,
            "compiled": COMPILED,
            "app_dir": APP_DIR,
        }
        print("ENTRY " + json.dumps(info), flush=True)
        sys.exit(0)

    def self_cmd(*role_args):
        # a compiled exe (or a CLOUDINATOR_SELF_EXE wrapper) is the entry itself
        is_entry = COMPILED or bool(os.environ.get("CLOUDINATOR_SELF_EXE"))
        base = [self_exe] if is_entry else [self_exe, os.path.abspath(__file__)]
        return [*base, FLAG, *role_args]

    if role not in ("echo-utf8", "manage") and not (role == "config" and args):
        # stderr: `cloudinator config get PORT` must print the value and nothing else
        print(
            f"[entry] role={role} app_dir={APP_DIR} compiled={COMPILED}",
            file=sys.stderr,
            flush=True,
        )

    if role == "server":
        _run_server()
    elif role == "webdav":
        _run_webdav()
    elif role == "version-worker":
        _run_version_worker()
    elif role == "config":
        _run_config(args)
    elif role == "manage":
        _run_manage(args)
    elif role == "selftest":
        _run_selftest(args, self_cmd)
    elif role == "echo-utf8":
        _run_echo_utf8()
    else:
        _run_tool(role[5:])


if __name__ == "__main__":
    main()
