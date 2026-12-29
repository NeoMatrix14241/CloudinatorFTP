"""
manage.sh for the compiled build (build-only; lives in build/, not part of the repo).

Same commands, same names, same files as manage.sh, so the existing docs and habits apply:

  start [server]   stop   restart   restart-webdav   status   logs [-f] [-n N]   clean-logs [-y]
  security-txt [show | --contact .. --expires .. --expires-in-days N --preferred-lang .. --canonical ..]
  config [show|get|set|list|path|init]     (no argument: the interactive config.py menu)
  menu   dashboard   help   run            (run = production server in the foreground)

and the tools/ scripts under their manage.sh names (UTILITIES below): manage-users, kick-sessions,
revoke-shares, reset-db, setup-storage, setup-smb, version-manage.

Not shipped (they work on the source tree): dev_server, update-modules, termux-setup,
validate-sri, qa, smoke, dir-tree.

The files are the ones the repo itself uses, so nothing here has to be told where things are:
  <app>/.manage_pids/prod.pid, prod.stop, webdav.pid, version_engine.pid   (prod_server.py,
  protocol_manager.py, version_engine.py), <app>/logs/prod_server_YYYY-MM-DD.log (logging_setup.py).
The server is started the way manage.sh starts it: detached, CLOUDINATOR_BG=1, PYTHONUTF8=1. Stop
is the same two stages: a stop file the server polls (graceful: it stops WebDAV, SFTP/FTP/SMB and
the Version Engine itself), then a kill of the whole process tree after STOP_GRACE_SECS (45),
then a sweep for a leftover WebDAV process or Version Engine worker.

Process handling uses psutil (a requirement of the app) instead of tasklist/ps/pgrep.
"""

import contextlib
import io
import json
import os
import re
import subprocess
import sys
import tempfile
import time
from datetime import datetime, timedelta, timezone

import psutil

COMPILED = "__compiled__" in globals()
HERE = os.path.dirname(os.path.abspath(__file__))
APP_DIR = HERE if COMPILED else os.path.dirname(HERE)
PID_DIR = os.path.join(APP_DIR, ".manage_pids")
LOG_DIR = os.path.join(APP_DIR, "logs")
SERVER_SCRIPT = os.path.join(APP_DIR, "prod_server.py")
SERVER_CONFIG = os.path.join(APP_DIR, "server_config.json")
STORAGE_CONFIG = os.path.join(APP_DIR, "storage_config.json")
SECURITY_TXT = os.path.join(APP_DIR, "static", ".well-known", "security.txt")
PID_PROD = os.path.join(PID_DIR, "prod.pid")
STOP_PROD = os.path.join(PID_DIR, "prod.stop")
PID_WEBDAV = os.path.join(PID_DIR, "webdav.pid")
PID_VE = os.path.join(PID_DIR, "version_engine.pid")


def _stop_grace():
    try:
        return max(1, int(os.environ.get("STOP_GRACE_SECS", "45")))
    except ValueError:
        return 45


# word -> (role, one-line help). entry.py turns these into the tool / config roles.
UTILITIES = {
    "config": (
        "config",
        "config.py: edit configuration (menu) or get / set / list values",
    ),
    "version-manage": (
        "tool:version_manage",
        "Version Engine: list / restore / delete versions",
    ),
    "purge-versions": (
        "tool:purge_missing_versions",
        "Version Engine: free the storage of versions whose file no longer exists",
    ),
    "manage-users": ("tool:manage_users", "Manage user credentials"),
    "kick-sessions": ("tool:kick_sessions", "Force logout of all active sessions"),
    "reset-db": ("tool:reset_db", "Reset the database"),
    "setup-storage": ("tool:setup_storage", "Configure where files, db and cache live"),
    "setup-smb": ("tool:smb_setup", "Configure SMB storage"),
    "revoke-shares": ("tool:revoke_sharing", "Share link management"),
}
COMMANDS = (
    "start",
    "stop",
    "restart",
    "restart-webdav",
    "status",
    "logs",
    "clean-logs",
    "security-txt",
    "menu",
    "dashboard",
    "help",
    "--help",
    "-h",
    "run",
    "serve",
)

# --------------------------------------------------------------------------- output


def _ansi_ok():
    if not sys.stdout.isatty() or os.environ.get("NO_COLOR"):
        return False
    if os.name == "nt":  # cmd / PowerShell need virtual-terminal processing switched on
        try:
            import ctypes

            kernel = ctypes.windll.kernel32
            handle = kernel.GetStdHandle(-11)
            mode = ctypes.c_uint32()
            if not kernel.GetConsoleMode(handle, ctypes.byref(mode)):
                return False
            return bool(kernel.SetConsoleMode(handle, mode.value | 0x0004))
        except (AttributeError, OSError):
            return False
    return True


_C = _ansi_ok()
RED, GREEN, YELLOW, BLUE, CYAN, BOLD, DIM, NC = (
    (
        "\033[0;31m",
        "\033[0;32m",
        "\033[1;33m",
        "\033[0;34m",
        "\033[0;36m",
        "\033[1m",
        "\033[2m",
        "\033[0m",
    )
    if _C
    else ("",) * 8
)


def info(msg):
    print(f"{BLUE}  ➜ {NC}{msg}")


def success(msg):
    print(f"{GREEN}  ✔ {NC}{msg}")


def warn(msg):
    print(f"{YELLOW}  ⚠ {NC}{msg}")


def error(msg):
    print(f"{RED}  ✖ {NC}{msg}", file=sys.stderr)


def header(msg):
    print(f"\n{BOLD}{CYAN}{msg}{NC}")


def divider():
    print(f"{DIM}{'─' * 50}{NC}")


def _ask(prompt, default=""):
    try:
        return input(prompt).strip() or default
    except EOFError:
        return default


def _confirm(prompt, assume_yes=False):
    if assume_yes:
        return True
    return _ask(f"  {prompt} [y/N]: ").lower().startswith("y")


# --------------------------------------------------------------------------- processes


def _cmdline(proc):
    try:
        return " ".join(proc.cmdline())
    except (psutil.Error, OSError):
        return ""


def _alive(proc):
    try:
        return proc.is_running() and proc.status() != psutil.STATUS_ZOMBIE
    except psutil.Error:
        return False


def read_pid(path):
    try:
        with open(path, encoding="utf-8") as f:
            digits = re.sub(r"\D", "", f.read())
        return int(digits) if digits else None
    except OSError:
        return None


def _runs_script(proc, script, *extra):
    """True when proc is an interpreter / the exe RUNNING `script`: the script is one of the
    first three arguments (`exe script`, `python entry.py script`) and every `extra` argument is
    present. A substring test on the whole command line would also hit `tail -f x.log`, an editor
    or a shell whose command text merely mentions the script."""
    try:
        cmd = proc.cmdline()
    except (psutil.Error, OSError):
        return False
    return any(os.path.basename(a) == script for a in cmd[:3]) and all(
        e in cmd for e in extra
    )


def _process_for(pid, script, *extra):
    """The live process `pid` when it runs `script`, else None. Keeps a stale PID file (the
    number was reused by something else) from ever being killed."""
    if not pid:
        return None
    try:
        proc = psutil.Process(pid)
    except psutil.Error:
        return None
    return proc if _alive(proc) and _runs_script(proc, script, *extra) else None


def server_process():
    return _process_for(read_pid(PID_PROD), "prod_server.py")


def _scan(script, *extra):
    """Live processes (not this one) that run `script`."""
    me = os.getpid()
    return [
        p
        for p in psutil.process_iter()
        if p.pid != me and _alive(p) and _runs_script(p, script, *extra)
    ]


def kill_tree(proc, grace=0.0):
    """Kill proc and everything it started (taskkill //F //T / kill -9 on the group)."""
    try:
        victims = [*proc.children(recursive=True), proc]
    except psutil.Error:
        victims = [proc]
    if grace:
        for p in victims:
            with contextlib.suppress(psutil.Error):
                p.terminate()
        psutil.wait_procs(victims, timeout=grace)
    for p in victims:
        with contextlib.suppress(psutil.Error):
            p.kill()
    psutil.wait_procs(victims, timeout=5)


def _remove(path):
    with contextlib.suppress(OSError):
        os.remove(path)


def kill_webdav_child():
    """pid file first, then whatever listens on the WebDAV ports (the pid file can be stale)."""
    pid = read_pid(PID_WEBDAV)
    proc = _process_for(pid, "webdav_server.py")
    if proc:
        kill_tree(proc)
    _remove(PID_WEBDAV)
    ports = {_cfg_int("WEBDAV_PORT", 8080), _cfg_int("WEBDAV_HTTPS_PORT", 8443)}
    try:
        conns = psutil.net_connections(kind="inet")
    except (psutil.Error, OSError):
        conns = []
    for c in conns:
        if (
            c.status == psutil.CONN_LISTEN
            and c.laddr
            and c.laddr.port in ports
            and c.pid
        ):
            owner = _process_for(c.pid, "webdav_server.py")
            if owner:
                kill_tree(owner)
    for proc in _scan("webdav_server.py"):
        kill_tree(proc)


def kill_version_engine_child():
    proc = _process_for(read_pid(PID_VE), "version_engine.py")
    if proc:
        kill_tree(proc)
    _remove(PID_VE)
    for proc in _scan("version_engine.py", "--worker"):
        kill_tree(proc)


def _cfg_int(key, default):
    try:
        with open(SERVER_CONFIG, encoding="utf-8") as f:
            return int(json.load(f).get(key, default))
    except (OSError, ValueError, TypeError):
        return default


def _uptime(proc):
    secs = int(time.time() - proc.create_time())
    d, rem = divmod(secs, 86400)
    h, rem = divmod(rem, 3600)
    m, s = divmod(rem, 60)
    return (f"{d}d " if d else "") + f"{h:02d}:{m:02d}:{s:02d}"


def current_log():
    return os.path.join(LOG_DIR, f"prod_server_{datetime.now():%Y-%m-%d}.log")


# --------------------------------------------------------------------------- start / stop


def _detached_server():
    """Start prod_server.py the way manage.sh's launcher does and return the Popen."""
    env = dict(os.environ, PYTHONUTF8="1", CLOUDINATOR_BG="1")
    kw = {"stdin": subprocess.DEVNULL, "stdout": subprocess.DEVNULL}
    if os.name == "nt":
        kw["creationflags"] = (
            subprocess.CREATE_NEW_PROCESS_GROUP | subprocess.DETACHED_PROCESS
        )
    else:
        kw["start_new_session"] = True
    return subprocess.Popen(  # noqa: S603 - our own interpreter/exe and a fixed script
        [sys.executable, SERVER_SCRIPT],
        stderr=subprocess.DEVNULL,
        env=env,
        cwd=APP_DIR,
        close_fds=True,
        **kw,
    )


def _server_arg(args, command):
    """manage.sh's normalize_type: server | prod (| dev_server, which is not shipped).
    Returns an error code, or None when the argument names the production server."""
    which = args[0] if args else "server"
    if which in ("dev", "dev_server"):
        error(
            "dev_server is not part of the compiled build (run it from the source tree)."
        )
        return 1
    if which not in ("server", "prod", "prod_server"):
        error(f"Unknown server: {which!r}. Use 'server'.")
        return 1
    return None


def cmd_start(args):
    bad = _server_arg(args, "start")
    if bad:
        return bad
    running = server_process()
    if running:
        header("Already Running")
        divider()
        print(f"  {GREEN}● RUNNING{NC}  {BOLD}prod_server.py{NC}")
        print(f"             {DIM}PID    :{NC} {running.pid}")
        print(f"             {DIM}Uptime :{NC} {_uptime(running)}")
        print(f"             {DIM}Log    :{NC} {os.path.basename(current_log())}")
        divider()
        info("Follow logs:  logs -f      Stop: stop      Restart: restart")
        return 0
    os.makedirs(PID_DIR, exist_ok=True)
    os.makedirs(LOG_DIR, exist_ok=True)
    # A WebDAV or Version Engine orphan from a crash would block this start (port in use, two
    # engines on one database); stale stop files would shut the new server down at once.
    kill_webdav_child()
    kill_version_engine_child()
    _remove(STOP_PROD)

    info(f"Starting {BOLD}prod_server.py{NC} in the background…")
    info(f"Program → {sys.executable}")
    info(f"Log     → {current_log()}")
    proc = _detached_server()
    with open(PID_PROD, "w", encoding="utf-8") as f:
        f.write(f"{proc.pid}\n")
    deadline = (
        time.time() + 2.0
    )  # catch an immediate crash (import error, port in use...)
    while time.time() < deadline and proc.poll() is None:
        time.sleep(0.1)
    if proc.poll() is None and server_process():
        success(f"prod_server.py started  (PID {BOLD}{proc.pid}{NC})")
        info("Utilities:   config | version-manage | manage-users | reset-db | ...")
        info("Follow logs: logs -f      Stop server: stop")
        return 0
    _remove(PID_PROD)
    error(f"prod_server.py crashed immediately (exit code {proc.poll()}).")
    error(
        f"Check the log: {current_log()}"
        if os.path.exists(current_log())
        else "No log was written (died before logging started)."
    )
    info("See the real error by running it in the foreground:  run")
    return 1


def cmd_stop(_args=()):
    proc = server_process()
    if proc is None:
        stray = _scan("version_engine.py", "--worker")
        if stray or os.path.exists(PID_VE) or os.path.exists(PID_WEBDAV):
            warn(
                "No server is running, but leftover helper processes or PID files were found."
            )
            info("Cleaning up WebDAV / Version Engine leftovers…")
            kill_webdav_child()
            kill_version_engine_child()
            success("Leftovers cleaned up.")
        else:
            warn("No server is currently running.")
        _remove(PID_PROD)
        return 0
    grace = _stop_grace()
    info(f"Stopping {BOLD}prod_server.py{NC} (PID {proc.pid})…")
    os.makedirs(PID_DIR, exist_ok=True)
    open(STOP_PROD, "w").close()  # noqa: SIM115 - an empty marker file
    info(
        f"Waiting up to {grace}s for a graceful shutdown (WebDAV, SFTP/FTP/SMB, Version Engine)…"
    )
    started = time.time()
    while _alive(proc) and time.time() - started < grace:
        time.sleep(0.5)
        # A current server deletes the stop file within ~0.5 s; still there after 6 s means the
        # running server predates the feature, so stop waiting.
        if os.path.exists(STOP_PROD) and time.time() - started >= 6:
            warn("Server ignored the stop request (started before this version?).")
            break
    if _alive(proc):
        warn("Server did not exit gracefully — forcing the whole process tree down…")
        kill_tree(proc)
    else:
        success("Server shut down gracefully.")
    _remove(STOP_PROD)
    _remove(PID_PROD)
    kill_webdav_child()
    kill_version_engine_child()
    success("prod_server.py stopped.")
    return 0


def cmd_restart(_args=()):
    if server_process() is None:
        warn("No server is running. Use:  start")
        return 1
    info(f"Restarting {BOLD}prod_server.py{NC}…")
    cmd_stop()
    time.sleep(0.5)
    return cmd_start([])


def cmd_restart_webdav(_args=()):
    if server_process() is None:
        error("No server is running — WebDAV only runs alongside a started server.")
        return 1
    old = read_pid(PID_WEBDAV)
    if not old:
        warn("No WebDAV PID file found — it may not have started (WEBDAV_ENABLED /")
        warn("WEBDAV_HTTPS_ENABLED in the configuration, or see the server log).")
        return 1
    info(f"Restarting WebDAV (PID {old})… the main server keeps running.")
    proc = _process_for(old, "webdav_server.py")
    if proc:
        # Hard kill on every platform (manage.sh does this on Windows): the watchdog respawns
        # only after a NON-zero exit; a graceful SIGTERM exits 0 and it reads that as 'stopped'.
        kill_tree(proc)
    info("Waiting for the server's watchdog to respawn WebDAV…")
    for _ in range(20):
        time.sleep(0.5)
        new = read_pid(PID_WEBDAV)
        if new and new != old and _process_for(new, "webdav_server.py"):
            success(f"WebDAV restarted (new PID {new}).")
            return 0
    error("WebDAV did not come back within 10s — check the server log (logs).")
    return 1


# --------------------------------------------------------------------------- status / logs


def _status_lines():
    proc = server_process()
    if proc:
        print(
            f"  {GREEN}● RUNNING{NC}  {BOLD}prod_server.py{NC}  {DIM}(PID {proc.pid}  uptime {_uptime(proc)}){NC}"
        )
        print(f"             {DIM}Log: {os.path.basename(current_log())}{NC}")
    else:
        print(f"  {DIM}○ stopped{NC}  {BOLD}prod_server.py{NC}")
    return proc


def cmd_status(_args=()):
    header("Server Status")
    divider()
    proc = _status_lines()
    divider()
    log = current_log()
    if proc and os.path.exists(log):
        print()
        info(f"Last 5 lines of {os.path.basename(log)}:")
        print()
        for line in _tail(log, 5):
            print("    " + line.rstrip("\n"))
        print()
    return 0


def cmd_dashboard(_args=()):
    header("Cloudinator — Server Manager")
    divider()
    proc = _status_lines()
    divider()
    print()
    print(f"  {BOLD}Quick commands:{NC}")
    if proc:
        print("   logs -f        # follow live logs")
        print("   stop           # stop server")
        print("   restart        # restart server")
        print("   status         # full status + log tail")
    else:
        print("   start          # start the server in the background")
        print("   run            # run it in the foreground (Ctrl+C stops it)")
    print("   help | menu    # all commands | interactive menu")
    print()
    return 0


def _tail(path, count):
    try:
        with open(path, encoding="utf-8", errors="replace") as f:
            from collections import deque

            return list(deque(f, maxlen=count))
    except OSError:
        return []


_DATED_LOG = re.compile(r"^(?P<prefix>.+)_(?P<day>\d{4}-\d{2}-\d{2})\.log$")


def _newest_log():
    """Just after midnight today's file does not exist yet: use the newest one (as manage.sh
    does); the follower moves to today's file by itself when it appears."""
    try:
        names = [
            n for n in os.listdir(LOG_DIR) if re.search(r"^prod_server_.*\.log$", n)
        ]
    except OSError:
        return None
    paths = [os.path.join(LOG_DIR, n) for n in names]
    return max(paths, key=os.path.getmtime) if paths else None


def _follow(path):
    """tail -f that also moves to the next day's file (the server starts a new one after
    midnight): whatever the old file still received is shown first, then the switch."""
    match = _DATED_LOG.match(os.path.basename(path))
    current = path
    f = open(
        current, encoding="utf-8", errors="replace"
    )  # noqa: SIM115 - swapped at midnight
    try:
        for line in _tail(current, 20):
            print(line, end="", flush=True)
        f.seek(0, os.SEEK_END)
        last_check = time.monotonic()
        while True:
            line = f.readline()
            if line:
                print(line, end="", flush=True)
                continue
            if match and time.monotonic() - last_check >= 1.0:
                last_check = time.monotonic()
                nxt = os.path.join(
                    LOG_DIR, f"{match.group('prefix')}_{datetime.now():%Y-%m-%d}.log"
                )
                if nxt != current and os.path.exists(nxt):
                    for rest in f:
                        print(rest, end="", flush=True)
                    f.close()
                    print(
                        f"\n---- new day: continuing in {os.path.basename(nxt)} ----",
                        flush=True,
                    )
                    current = nxt
                    f = open(
                        current, encoding="utf-8", errors="replace"
                    )  # noqa: SIM115
                    continue
            time.sleep(0.1)
    finally:
        f.close()


def cmd_logs(args):
    follow = "-f" in args
    count = 50
    if "-n" in args:
        try:
            count = int(args[args.index("-n") + 1])
        except (IndexError, ValueError):
            error("-n needs a number")
            return 1
    positional = [a for a in args if not a.startswith("-") and not a.isdigit()]
    bad = _server_arg(positional[:1], "logs")
    if bad:
        return bad
    log = current_log()
    if not os.path.isfile(log):
        log = _newest_log() or log
    if not os.path.isfile(log):
        warn("No log file found for server.")
        return 0
    if not follow:
        info(f"Last {count} lines of {os.path.basename(log)}:")
        print()
        for line in _tail(log, count):
            print(line, end="")
        return 0
    info(
        f"Following {os.path.basename(log)} — {BOLD}Ctrl-C{NC} to detach (server keeps running)"
    )
    divider()
    try:
        _follow(log)
    except KeyboardInterrupt:
        pass  # Ctrl+C is how following the log ends; the server keeps running
    divider()
    if server_process():
        success("Detached. Server still running.")
    else:
        warn("Server is no longer running.")
    return 0


def cmd_clean_logs(args):
    header("Clean Logs")
    divider()
    try:
        names = [n for n in os.listdir(LOG_DIR) if re.search(r"_server_.*\.log$", n)]
    except OSError:
        names = []
    files = sorted(
        (os.path.join(LOG_DIR, n) for n in names), key=os.path.getmtime, reverse=True
    )
    if not files:
        info(f"No log files found in {LOG_DIR}")
        return 0
    print("  Log files (newest first):\n")
    for f in files:
        print(f"    {os.path.getsize(f) / 1024:>8.1f} KB  {os.path.basename(f)}")
    print()
    keep = current_log() if server_process() else None
    if keep:
        warn(
            f"Server is running. Its current log will be kept: {os.path.basename(keep)}\n"
        )
    divider()
    if not _confirm("Delete all old log files?", assume_yes="-y" in args):
        info("Cancelled — no files deleted.")
        return 0
    deleted = 0
    for f in files:
        if keep and os.path.abspath(f) == os.path.abspath(keep):
            info(f"Keeping active log: {os.path.basename(f)}")
            continue
        try:
            os.remove(f)
            deleted += 1
        except OSError as e:
            warn(f"Could not delete {os.path.basename(f)}: {e}")
    success(f"Deleted {deleted} log file(s).")
    return 0


# --------------------------------------------------------------------------- security.txt


def _read_security_txt():
    fields = {}
    try:
        with open(SECURITY_TXT, encoding="utf-8") as f:
            for line in f:
                line = line.rstrip("\n")
                if line.strip() and not line.strip().startswith("#") and ":" in line:
                    k, _, v = line.partition(":")
                    fields[k.strip()] = v.strip()
    except OSError:
        pass  # no file or unreadable: the caller treats that as "no fields"
    return fields


def _fmt_expires(raw, days):
    if days:
        try:
            n = int(days)
        except ValueError:
            raise ValueError(
                f"--expires-in-days must be an integer, got {days!r}"
            ) from None
        dt = datetime.now(timezone.utc) + timedelta(days=n)
        return dt.strftime("%Y-%m-%dT%H:%M:%S.") + f"{dt.microsecond // 1000:03d}Z"
    if not raw:
        return None
    raw = raw.strip()
    if re.match(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}\.\d{3}Z$", raw):
        return raw
    m = re.match(r"^(\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2})(?:\.\d+)?Z?$", raw)
    if m:
        return m.group(1) + ".000Z"
    if re.match(r"^\d{4}-\d{2}-\d{2}$", raw):
        return raw + "T23:00:00.000Z"
    raise ValueError(
        f"Could not parse --expires value: {raw!r} (use YYYY-MM-DD, YYYY-MM-DDTHH:MM:SS or the full YYYY-MM-DDTHH:MM:SS.sssZ)"
    )


def security_txt_apply(contact="", expires="", expires_days="", plang="", canonical=""):
    order = ["Contact", "Expires", "Preferred-Languages", "Canonical"]
    fields = _read_security_txt()
    if contact:
        c = contact.strip()
        fields["Contact"] = (
            c if re.match(r"^(mailto|https?|tel):", c, re.I) else f"mailto:{c}"
        )
    new_expires = _fmt_expires(expires, expires_days)
    if new_expires:
        fields["Expires"] = new_expires
    if plang:
        fields["Preferred-Languages"] = ", ".join(
            p.strip() for p in plang.split(",") if p.strip()
        )
    if canonical:
        fields["Canonical"] = canonical.strip()
    missing = [k for k in order if k not in fields]
    if missing:
        raise ValueError(f"Missing required field(s): {', '.join(missing)}")
    lines = [f"{k}: {fields[k]}" for k in order]
    lines += [f"{k}: {v}" for k, v in fields.items() if k not in order]
    os.makedirs(os.path.dirname(SECURITY_TXT), exist_ok=True)
    with open(SECURITY_TXT, "w", encoding="utf-8", newline="\n") as f:
        f.write("\n".join(lines) + "\n")
    print(f"✅ Wrote {SECURITY_TXT}")
    for line in lines:
        print(f"   {line}")


def cmd_security_txt(args):
    if args and args[0] == "show":
        if os.path.exists(SECURITY_TXT):
            header("Current security.txt")
            divider()
            with open(SECURITY_TXT, encoding="utf-8") as f:
                print(f.read(), end="")
            divider()
        else:
            warn(f"No security.txt yet at {SECURITY_TXT}")
        return 0
    flags = {
        "--contact": "contact",
        "--expires": "expires",
        "--expires-in-days": "expires_days",
        "--preferred-lang": "plang",
        "--preferred-languages": "plang",
        "--canonical": "canonical",
    }
    values = {}
    if args:
        i = 0
        while i < len(args):
            if args[i] not in flags:
                error(f"Unknown option: {args[i]}")
                return 1
            if i + 1 >= len(args):
                error(f"Option {args[i]} needs a value.")
                return 1
            values[flags[args[i]]] = args[i + 1]
            i += 2
    else:
        cur = _read_security_txt()
        header("security.txt — Interactive Update")
        divider()
        info("Leave a field blank to keep its current value (shown in [brackets]).\n")
        values = {
            "contact": _ask(
                f"  Contact (email or mailto:/https: URL) [{cur.get('Contact', 'none')}]: "
            ),
            "expires": _ask(
                f"  Expires (YYYY-MM-DD or full ISO datetime) [{cur.get('Expires', 'none')}]: "
            ),
            "plang": _ask(
                f"  Preferred languages, comma separated [{cur.get('Preferred-Languages', 'none')}]: "
            ),
            "canonical": _ask(f"  Canonical URL [{cur.get('Canonical', 'none')}]: "),
        }
    if not any(values.values()):
        info("Nothing to change.")
        return 0
    try:
        security_txt_apply(**values)
    except ValueError as e:
        error(str(e))
        return 1
    return 0


# --------------------------------------------------------------------------- config access


def _load_config_module():
    """Import config quietly (its import prints a 'loaded from' line) and return it."""
    with contextlib.redirect_stdout(io.StringIO()):
        import config
    return config


def _persisted(config):
    """{key: value} that config.py itself writes to server_config.json. Asked of
    save_server_config() (pointed at a temp file for the moment) so this list can never drift
    from the code that really saves and loads."""
    real = config._SERVER_CONFIG_FILE
    fd, tmp = tempfile.mkstemp(suffix=".json")
    os.close(fd)
    try:
        config._SERVER_CONFIG_FILE = tmp
        with contextlib.redirect_stdout(io.StringIO()):
            config.save_server_config()
        with open(tmp, encoding="utf-8") as f:
            data = json.load(f)
    finally:
        config._SERVER_CONFIG_FILE = real
        _remove(tmp)
    data.pop("configured_at", None)
    return data


def _is_setting(name):
    return name.isupper() and not name.startswith("_")


def _jsonable(value):
    return sorted(value) if isinstance(value, (set, frozenset)) else value


def _coerce(raw, current):
    """Turn the text after KEY= into the type config.py uses for that setting."""
    if isinstance(current, bool):
        low = raw.strip().lower()
        if low in ("1", "true", "yes", "on"):
            return True
        if low in ("0", "false", "no", "off"):
            return False
        raise ValueError("expected true or false")
    if isinstance(current, int):
        return int(raw, 0)
    if isinstance(current, float):
        return float(raw)
    if isinstance(current, (list, set, tuple)):
        text = raw.strip()
        if text.startswith("["):
            items = json.loads(text)
        else:
            items = [p.strip() for p in text.split(",") if p.strip()]
        return set(items) if isinstance(current, set) else list(items)
    return raw


def _config_where(config):
    plain = not hasattr(config, "__compiled__")
    return {
        "server_config.json": SERVER_CONFIG,
        "storage_config.json": STORAGE_CONFIG,
        "config.py": f"{config.__file__}  ({'plain source: edit it, restart the server' if plain else 'COMPILED: not editable, use set / the menu'})",
    }


CONFIG_HELP = """\
config                      interactive menu (same as python config.py)
config show                 the settings the server will use (config.py's own view)
config list [--all]         saved settings and values (--all: also constants only config.py has)
config get KEY              one value (JSON)
config set KEY=VALUE ...    change and save settings (booleans true/false, lists as a,b,c or JSON)
config init [--force]       write server_config.json with every setting so it can be hand-edited
config path                 where each file lives
Settings that config.py does not store in server_config.json (for example ALLOWED_EXTENSIONS)
are constants in config.py: edit <app>/config.py (shipped as plain source) and restart.
A running server needs a restart for any change."""


def config_command(args):
    sub, rest = args[0], list(args[1:])
    if sub in ("help", "--help", "-h"):
        print(CONFIG_HELP)
        return 0
    try:
        config = _load_config_module()
    except (
        Exception
    ) as e:  # noqa: BLE001 - report any import failure of config.py itself
        error(f"config.py could not be imported: {type(e).__name__}: {e}")
        return 1
    persisted = _persisted(config)

    if sub == "show":
        config.view_current_settings()
        return 0
    if sub == "path":
        for name, where in _config_where(config).items():
            print(f"{name:20} {where}")
        return 0
    if sub == "list":
        for key, value in persisted.items():
            print(f"{key} = {json.dumps(_jsonable(getattr(config, key, value)))}")
        if "--all" in rest:
            print("\n# constants in config.py that server_config.json does not store:")
            for key in sorted(
                k for k in dir(config) if k.isupper() and k not in persisted
            ):
                value = getattr(config, key)
                if isinstance(
                    value, (bool, int, float, str, list, tuple, set, dict, type(None))
                ):
                    print(f"{key} = {json.dumps(_jsonable(value), default=str)}")
        return 0
    if sub == "get":
        if len(rest) != 1:
            error("usage: config get KEY")
            return 1
        key = rest[0]
        if not hasattr(config, key) or not _is_setting(key):
            error(f"No such setting: {key}  (config list --all shows every constant)")
            return 1
        print(json.dumps(_jsonable(getattr(config, key)), default=str))
        return 0
    if sub == "init":
        if os.path.exists(SERVER_CONFIG) and "--force" not in rest:
            warn(
                f"{SERVER_CONFIG} already exists (use --force to rewrite it with the current values)."
            )
            return 0
        config.save_server_config()
        return 0
    if sub == "set":
        return _config_set(config, persisted, rest)
    error(f"Unknown config command: {sub}")
    print(CONFIG_HELP)
    return 1


def _config_set(config, persisted, pairs):
    if not pairs or any("=" not in p for p in pairs):
        error("usage: config set KEY=VALUE [KEY=VALUE ...]")
        return 1
    wanted = {}
    for pair in pairs:
        key, _, raw = pair.partition("=")
        key = key.strip()
        if key not in persisted:
            if hasattr(config, key) and _is_setting(key):
                error(
                    f"{key} is a constant in config.py and is not stored in server_config.json."
                )
                error(
                    f"Edit {config.__file__} and restart (the build ships it as plain source)."
                )
            else:
                error(f"No such setting: {key}  (config list shows the saved ones)")
            return 1
        try:
            wanted[key] = _coerce(raw, getattr(config, key))
        except (ValueError, TypeError) as e:
            error(f"{key}: cannot use {raw!r}: {e}")
            return 1
    backup = None
    if os.path.exists(SERVER_CONFIG):
        with open(SERVER_CONFIG, "rb") as f:
            backup = f.read()
    previous = {key: getattr(config, key) for key in wanted}
    for key, value in wanted.items():
        setattr(config, key, value)
    with contextlib.redirect_stdout(io.StringIO()):
        config.save_server_config()
        # Load what was just saved with the OLD values back in place: config.py's validators fall
        # back to the current value, so a rejected setting then shows up as unchanged.
        for key, value in previous.items():
            setattr(config, key, value)
        config.load_server_config()
    rejected = {k: v for k, v in wanted.items() if getattr(config, k) != v}
    if rejected:
        if backup is None:
            _remove(SERVER_CONFIG)
        else:
            with open(SERVER_CONFIG, "wb") as f:
                f.write(backup)
        for key in rejected:
            error(
                f"{key}: {wanted[key]!r} was rejected by config.py's own validation; nothing was changed."
            )
        return 1
    for key, value in wanted.items():
        success(f"{key} = {json.dumps(_jsonable(value))}")
    info(f"Saved to {SERVER_CONFIG}. Restart the server for it to take effect.")
    return 0


# --------------------------------------------------------------------------- menu / help


def cmd_run(_args=()):
    """Foreground server, exactly `python prod_server.py` (Ctrl+C stops it)."""
    proc = subprocess.Popen([sys.executable, SERVER_SCRIPT], cwd=APP_DIR)  # noqa: S603
    while True:
        try:
            return proc.wait()
        except KeyboardInterrupt:
            continue  # the child got the Ctrl+C too and is shutting down; wait for it


def _run_utility(word):
    role = UTILITIES[word][0]
    script = (
        os.path.join(APP_DIR, "tools", role[5:] + ".py")
        if role.startswith("tool:")
        else os.path.join(APP_DIR, "config.py")
    )
    header(f"Running {os.path.basename(script)}")
    divider()
    try:
        code = subprocess.call([sys.executable, script])  # noqa: S603
    except KeyboardInterrupt:
        code = 130
    divider()
    if code == 0:
        success(f"{word} finished.")
    elif code == 130:
        warn(f"{word} interrupted (Ctrl-C).")
    else:
        error(f"{word} exited with code {code}.")


# The menu groups these two under "Version Engine", like the source manage.sh (its entries 9 and 10).
VERSION_TOOLS = ("version-manage", "purge-versions")
MENU = [
    ("Servers", None),
    ("Start server (hypercorn, background)", lambda: cmd_start([])),
    ("Run server in the foreground", cmd_run),
    ("Stop server", cmd_stop),
    ("Restart server", cmd_restart),
    ("Server status", cmd_status),
    ("Follow logs (Ctrl-C to return)", lambda: cmd_logs(["-f"])),
    ("Clean log files", lambda: cmd_clean_logs([])),
    ("Restart WebDAV only", cmd_restart_webdav),
    ("Version Engine", None),
    *[
        (f"{w:15} {UTILITIES[w][1]}", (lambda w=w: _run_utility(w)))
        for w in VERSION_TOOLS
    ],
    ("Utilities", None),
    *[
        (f"{w:15} {h}", (lambda w=w: _run_utility(w)))
        for w, (_r, h) in UTILITIES.items()
        if w not in VERSION_TOOLS
    ],
    (
        "security.txt — update static/.well-known/security.txt",
        lambda: cmd_security_txt([]),
    ),
]


NOT_IN_BUILD = (
    "dev server, update-modules, termux-setup, validate-sri, qa, smoke, dir-tree, build"
)


def cmd_menu(_args=()):
    entries = [e for e in MENU if e[1] is not None]
    while True:
        header("Manage — Interactive Menu")
        divider()
        proc = server_process()
        print(
            f"  {GREEN}● Server running{NC}  {DIM}(PID {proc.pid}){NC}"
            if proc
            else f"  {DIM}○ No server running{NC}"
        )
        n = 0
        print()
        for label, action in MENU:
            if action is None:
                print(f"  {BOLD}{label}{NC}")
            else:
                n += 1
                print(f"  {n:>2}) {label}")
        print(
            f"\n  {DIM}Not in this build (they work on a source tree): {NOT_IN_BUILD}.{NC}"
        )
        print("\n   q) Quit\n")
        divider()
        try:
            choice = input("  Choose an option: ").strip().lower()
        except (EOFError, KeyboardInterrupt):
            print()
            return 0
        if choice in ("q", "quit", "exit"):
            return 0
        if not choice.isdigit() or not 1 <= int(choice) <= len(entries):
            warn(f"Invalid option: {choice}")
            continue
        try:
            entries[int(choice) - 1][1]()
        except KeyboardInterrupt:
            print()
            warn("Cancelled (Ctrl-C) — back to the menu.")
        _ask("\n  Press Enter to return to the menu…")


def cmd_help(_args=()):
    print(f"""
{BOLD}cloudinator{NC} — server manager for the compiled build (manage.sh, built in)

{BOLD}SERVER{NC}
  (no command) | run    production server in the foreground (Ctrl+C stops it)
  start [server]        start it in the background
  stop                  graceful stop (STOP_GRACE_SECS, default 45), then a forced one
  restart               stop + start
  restart-webdav        recover a wedged WebDAV listener without restarting the server
  status | dashboard    what is running
  logs [-f] [-n N]      today's server log (-f follows, Ctrl+C detaches)
  clean-logs [-y]       delete old log files

{BOLD}CONFIGURATION{NC}
  config                interactive menu (config.py)
  config show|list|get|set|init|path     non-interactive; `config help` for details
  security-txt [show|--contact ..]       static/.well-known/security.txt (RFC 9116)

{BOLD}UTILITIES{NC}""")
    for word, (_role, text) in UTILITIES.items():
        if word != "config":
            print(f"  {word:15} {text}")
    print("""
  selftest              --cloudinator-role selftest [--skip-external] [-v]

  menu                  everything above as an interactive menu

Not in the compiled build: dev_server, update-modules, termux-setup, validate-sri, qa, smoke, dir-tree, build.
Files: .manage_pids/ (pid + stop files) and logs/ sit next to the program; the settings are
server_config.json, storage_config.json and config.py in the same folder.
""")
    return 0


# manage.sh commands that work on the source tree and have nothing to do in a compiled build
NOT_SHIPPED = {
    "build": "the Nuitka build script lives in the source tree (build/); it makes this program",
    "update-modules": "installs Python packages into a source tree's venv; rebuild the exe instead",
    "setup-modules": "installs Python packages into a source tree's venv; rebuild the exe instead",
    "termux-setup": "sets up a Termux (Android) source install",
    "validate-sri": "checks the source tree's templates against static/ (a dev tool)",
    "qa": "runs the source tree's test suite",
    "dir-tree": "regenerates docs/DIRECTORY_TREE.md in the source tree",
    "smoke": "runs the source tree's route smoke test (the build's own smoke test is build/smoke.py)",
}

HANDLERS = {
    "start": cmd_start,
    "stop": cmd_stop,
    "restart": cmd_restart,
    "restart-webdav": cmd_restart_webdav,
    "status": cmd_status,
    "logs": cmd_logs,
    "clean-logs": cmd_clean_logs,
    "security-txt": cmd_security_txt,
    "menu": cmd_menu,
    "dashboard": cmd_dashboard,
    "help": cmd_help,
    "--help": cmd_help,
    "-h": cmd_help,
    "run": cmd_run,
    "serve": cmd_run,
}


def main(argv):
    if not argv:
        return cmd_dashboard()
    cmd, rest = argv[0], list(argv[1:])
    handler = HANDLERS.get(cmd)
    if handler is None and cmd in NOT_SHIPPED:
        error(f"{cmd}: {NOT_SHIPPED[cmd]}")
        return 1
    if handler is None:
        error(f"Unknown command: {cmd}")
        cmd_help()
        return 1
    try:
        return handler(rest) or 0
    except KeyboardInterrupt:
        print()
        warn("Interrupted.")
        return 130
