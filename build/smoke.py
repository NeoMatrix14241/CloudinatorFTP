"""
Live boot test for the compiled CloudinatorFTP build (build-only; lives in build/).

    python build/smoke.py <workdir> <command...>
    python build/smoke.py build/run build/run/cloudinator.exe

It runs the app in <workdir> (a STAGED COPY of the dist, never the dist itself) with a throwaway
config: free localhost ports, storage in <workdir>/storage, SMB off (it needs port 445 and admin
rights; the self-test covers impacket). Three phases, the way the app is really used:

 1. Foreground, like `python prod_server.py`
    - the server answers over HTTPS and serves a template and static data files
    - login with the seeded admin account works (SQLite, bcrypt, sessions, CSRF); the file list
      API and a download return the right data
    - WebDAV answers over HTTPS; SFTP and FTPS accept a real login, list the storage folder and
      transfer a file
    - the WebDAV process and the Version Engine worker started and did not crash
    - nothing wrote a traceback or CRITICAL line, nothing was respawned
    - after the parent is killed hard, the children exit on their own (orphan guard)
 2. As an operator: the manage commands built into the exe
    - help / status / config get|set|list|path (with config.py's own validation) / tools
    - start (over the stale state phase 1 left behind) -> status -> upload -> restart-webdav
      -> logs -> stop: graceful, no process or pid/stop file left, a second stop is harmless
 3. config.py is editable: when the build ships it as plain source, ALLOWED_EXTENSIONS is
    edited in <workdir>/config.py, and an upload of a forbidden type is refused after a start
 4. Linux only: install.sh (shipped next to the program) installs a copy into a throw-away
    folder, the installed `cloudinator` command runs, an upgrade keeps data and config.py,
    --uninstall removes the program and the command but keeps the data, --purge removes all

Exit code 0 means all checks passed.
"""

import contextlib
import ftplib
import functools
import http.cookiejar
import json
import os
import re
import shutil
import socket
import ssl
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid

try:
    import psutil
except ImportError:  # the process checks are skipped without it
    psutil = None

CONFIG_NAME = "server_config.json"
STATE_NAMES = (
    "__pycache__",
    "db",
    "cache",
    "logs",
    "versions",
    ".manage_pids",
    CONFIG_NAME,
    "storage_config.json",
)
HELLO = b"hello from the smoke test\n"
USER = "admin"
SECRET = "admin123"  # noqa: S105 - the seeded default account of a fresh database
BAD_IN_LOG = (
    "Traceback",
    "CRITICAL",
    "UnicodeEncodeError",
    "ModuleNotFoundError",
)


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


def _free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def _insecure_context():
    # The app generates a self-signed certificate; this only ever talks to 127.0.0.1.
    return ssl._create_unverified_context()  # noqa: S323 - our self-signed certificate


def _opener():
    jar = http.cookiejar.CookieJar()
    return urllib.request.build_opener(
        urllib.request.HTTPCookieProcessor(jar),
        urllib.request.HTTPSHandler(context=_insecure_context()),
        _NoRedirect,
    )


def _fetch(opener, url, data=None, headers=None, timeout=15):
    req = urllib.request.Request(  # noqa: S310 - https://127.0.0.1 only
        url, data=data, headers=headers or {}
    )
    try:
        with opener.open(req, timeout=timeout) as r:
            return r.status, r.read(), r.headers
    except urllib.error.HTTPError as e:
        return e.code, e.read(), e.headers


def _log_text(path):
    try:
        with open(path, "rb") as f:
            return f.read().decode("utf-8", "replace")
    except OSError:
        return ""


def _logs_text(workdir):
    """Everything the server logged under <workdir>/logs/ (managed runs log there)."""
    folder = os.path.join(workdir, "logs")
    try:
        names = sorted(os.listdir(folder))
    except OSError:
        return ""
    return "\n".join(
        _log_text(os.path.join(folder, n)) for n in names if n.endswith(".log")
    )


def _wait_for(predicate, seconds, step=0.5):
    deadline = time.time() + seconds
    while time.time() < deadline:
        with contextlib.suppress(
            Exception
        ):  # not ready yet; try again until the deadline
            if predicate():
                return True
        time.sleep(step)
    return False


def _login(op, base):
    """CSRF token -> POST form -> session cookie. Returns (ok, detail)."""
    code, body, _ = _fetch(op, base + "/csrf-token")
    token = json.loads(body)["csrf_token"] if code == 200 else ""
    form = urllib.parse.urlencode(
        {"username": USER, "password": SECRET, "csrf_token": token}
    ).encode()
    code, _, headers = _fetch(
        op, base + "/login", data=form, headers={"X-CSRFToken": token}
    )
    return code in (301, 302, 303), f"{code} -> {headers.get('Location')}"


def _upload(op, base, filename, content=b"x"):
    """One-chunk upload into the storage root, the way the browser does it (chunk 0 of 1).
    Returns (status, body)."""
    code, body, _ = _fetch(op, base + "/csrf-token")
    token = json.loads(body)["csrf_token"]
    boundary = "----smoke" + uuid.uuid4().hex
    fields = {
        "file_id": "smoke" + uuid.uuid4().hex[:12],
        "chunk_num": "0",
        "total_chunks": "1",
        "filename": filename,
        "dest_path": "",
    }
    parts = [
        f'--{boundary}\r\nContent-Disposition: form-data; name="{k}"\r\n\r\n{v}\r\n'.encode()
        for k, v in fields.items()
    ]
    parts.append(
        f'--{boundary}\r\nContent-Disposition: form-data; name="chunk"; filename="blob"\r\n'
        "Content-Type: application/octet-stream\r\n\r\n".encode() + content + b"\r\n"
    )
    parts.append(f"--{boundary}--\r\n".encode())
    headers = {
        "Content-Type": f"multipart/form-data; boundary={boundary}",
        "X-CSRFToken": token,
    }
    code, body, _ = _fetch(
        op, base + "/upload", data=b"".join(parts), headers=headers, timeout=30
    )
    return code, body.decode("utf-8", "replace")


def _cli(cmd, workdir, env, *args, stdin="", timeout=90):
    """Run `<exe> args` like an operator would. Returns (returncode, stdout, stderr)."""
    r = subprocess.run(  # noqa: S603 - the exe under test with fixed arguments
        [*cmd, *args],
        cwd=workdir,
        env=env,
        input=stdin.encode(),
        capture_output=True,
        timeout=timeout,
        check=False,
    )
    return (
        r.returncode,
        r.stdout.decode("utf-8", "replace"),
        r.stderr.decode("utf-8", "replace"),
    )


class Report:
    def __init__(self):
        self.results = []

    def record(self, name, ok, detail=""):
        self.results.append(bool(ok))
        print(f"  {'PASS' if ok else 'FAIL'}  {name}  {detail}")

    def step(self, name, fn):
        """Run fn() -> (ok, detail); an exception is a FAIL, never a crash of the whole test."""
        try:
            ok, detail = fn()
        except Exception as e:  # noqa: BLE001 - any failure is a FAIL of this step only
            ok, detail = False, f"{type(e).__name__}: {e}"
        self.record(name, ok, detail)

    def skip(self, name, why):
        print(f"  SKIP  {name}  ({why})")


def _kill_all(procs):
    for p in procs:
        with contextlib.suppress(Exception):
            p.kill()


# --------------------------------------------------------------------------- phase 1


def _phase_foreground(cmd, workdir, env, ports, report, timeout):
    """The exe started with no arguments, like `python prod_server.py`. False = give up."""
    log_path = os.path.join(workdir, "smoke.log")
    print(f"Phase 1: foreground server: {' '.join(cmd)}")
    log = open(log_path, "wb")  # noqa: SIM115 - closed in finally
    proc = subprocess.Popen(  # noqa: S603
        cmd, cwd=workdir, env=env, stdout=log, stderr=subprocess.STDOUT
    )
    base = f"https://127.0.0.1:{ports['PORT']}"
    op = _opener()
    try:
        up = _wait_for(
            lambda: proc.poll() is None
            and _fetch(op, base + "/login", timeout=5)[0] == 200,
            timeout,
        )
        if proc.poll() is not None:
            report.record(
                "server process stays up", False, f"exited with code {proc.returncode}"
            )
        elif not up:
            report.record(
                "server answers HTTPS /login", False, f"no 200 within {timeout}s"
            )
        if not up:
            print(
                "\n--- last log lines ---\n"
                + "\n".join(_log_text(log_path).splitlines()[-40:])
            )
            return False

        def login_page():
            code, body, headers = _fetch(op, base + "/login")
            ok = (
                code == 200
                and b"<form" in body.lower()
                and "html" in headers.get("Content-Type", "")
            )
            return ok, f"{code}, {len(body)} bytes"

        report.step("GET /login (template renders)", login_page)

        for rel in ("/static/css/login.css", "/static/js/pdf.mjs"):

            def static_file(rel=rel):
                code, body, _ = _fetch(op, base + rel)
                return code == 200 and len(body) > 100, f"{code}, {len(body)} bytes"

            report.step(f"static file {rel}", static_file)

        report.step(
            "login as seeded admin (SQLite + bcrypt + session)",
            lambda: _login(op, base),
        )

        def file_list():
            listed = _wait_for(
                lambda: b"hello.txt" in _fetch(op, base + "/api/files/")[1], 20
            )
            code, _, _ = _fetch(op, base + "/api/files/")
            return code == 200 and listed, f"{code}, hello.txt listed={listed}"

        report.step("authenticated file list API", file_list)

        def download():
            code, body, _ = _fetch(op, base + "/download/hello.txt")
            return code == 200 and body == HELLO, f"{code}, {len(body)} bytes"

        report.step("file download streams correct bytes", download)

        # protocol servers start asynchronously after the web server, so poll
        def webdav_https():
            url = f"https://127.0.0.1:{ports['WEBDAV_HTTPS_PORT']}/"
            _wait_for(lambda: _fetch(op, url, timeout=5), 30)
            code, _, _ = _fetch(op, url)
            return code == 401, f"{code} (auth required)"

        report.step("WebDAV over HTTPS", webdav_https)

        def sftp():
            import paramiko  # a requirement of the app, so it is in the build venv

            def connect():
                t = paramiko.Transport(("127.0.0.1", ports["SFTP_PORT"]))
                t.connect(username=USER, password=SECRET)
                return t

            box = {}
            _wait_for(lambda: box.setdefault("t", connect()), 30)
            t = box["t"]
            try:
                client = paramiko.SFTPClient.from_transport(t)
                names = client.listdir("/")
                with client.open("/hello.txt") as fh:
                    data = fh.read()
            finally:
                t.close()
            return (
                "hello.txt" in names and data == HELLO,
                f"listed {len(names)} entries, read {len(data)} bytes",
            )

        report.step("SFTP login, listing and file read", sftp)

        def ftps():
            ctx = _insecure_context()

            def connect():
                ftp = ftplib.FTP_TLS(  # noqa: S321 - explicit TLS, our own server
                    context=ctx, timeout=15
                )
                ftp.connect("127.0.0.1", ports["FTP_PORT"])
                return ftp

            box = {}
            _wait_for(lambda: box.setdefault("f", connect()), 30)
            ftp = box["f"]
            try:
                ftp.auth()
                ftp.login(USER, SECRET)
                ftp.prot_p()  # TLS on the data channel too (the app requires it)
                names = ftp.nlst()
                chunks = []
                ftp.retrbinary("RETR hello.txt", chunks.append)
            finally:
                ftp.close()
            data = b"".join(chunks)
            return (
                "hello.txt" in names and data == HELLO,
                f"listed {len(names)} entries, read {len(data)} bytes",
            )

        report.step("FTPS login (explicit TLS), listing and file read", ftps)

        # children: started, and stayed up
        _wait_for(lambda: "Version Engine: started" in _log_text(log_path), 40)
        time.sleep(
            5
        )  # a crashing child dies within a second or two; the watchdog respawn follows
        text = _log_text(log_path)
        report.record(
            "WebDAV process started", "WebDAV    " in text and "started (pid" in text
        )
        report.record(
            "Version Engine worker started", "Version Engine: started" in text
        )
        bad = [m for m in (*BAD_IN_LOG, "exited unexpectedly") if m in text]
        report.record(
            "no tracebacks, CRITICAL lines or respawns in the log",
            not bad,
            f"found {bad}" if bad else "",
        )

        # orphan guard: kill the parent hard, the children must exit by themselves
        if psutil is None:
            report.skip("orphan guard", "psutil not installed in this Python")
        else:
            children = psutil.Process(proc.pid).children(recursive=True)
            report.record(
                "two child processes running",
                len(children) >= 2,
                f"{len(children)} found",
            )
            proc.kill()
            proc.wait(10)
            gone = _wait_for(
                lambda: not any(
                    c.is_running() and c.status() != psutil.STATUS_ZOMBIE
                    for c in children
                ),
                40,
                1,
            )
            report.record(
                "children exit after the parent is killed (orphan guard)", gone
            )
            _kill_all(children)  # never leave strays behind, pass or fail
    finally:
        if proc.poll() is None:
            proc.kill()
        log.close()
    return True


# --------------------------------------------------------------------------- phase 2 / 3


def _managed_up(op, base, cmd, workdir, env):
    """`start`, then wait for HTTPS. Returns (ok, detail)."""
    code, out, err = _cli(cmd, workdir, env, "start")
    if code != 0:
        return False, f"start rc={code}: {(out + err).strip()[-200:]}"
    up = _wait_for(lambda: _fetch(op, base + "/login", timeout=5)[0] == 200, 90)
    return up, "started and answering" if up else "no HTTPS answer within 90s"


def _pid_dir_leftovers(workdir):
    folder = os.path.join(workdir, ".manage_pids")
    try:
        return [n for n in os.listdir(folder) if n.endswith((".pid", ".stop"))]
    except OSError:
        return []


def _read_pid(workdir, name):
    try:
        with open(os.path.join(workdir, ".manage_pids", name), encoding="utf-8") as f:
            return int(f.read().strip())
    except (OSError, ValueError):
        return None


def _phase_operator(cmd, workdir, env, ports, report):
    print("\nPhase 2: the manage commands built into the exe")
    base = f"https://127.0.0.1:{ports['PORT']}"
    cli = functools.partial(_cli, cmd, workdir, env)
    cfg_path = os.path.join(workdir, CONFIG_NAME)

    def help_text():
        code, out, _ = cli("help")
        ok = code == 0 and all(
            w in out for w in ("start", "restart-webdav", "config", "manage-users")
        )
        return ok, f"rc={code}, {len(out)} chars"

    report.step("help lists the manage commands", help_text)

    def unknown():
        code, out, err = cli("no-such-command")
        return code != 0 and "Traceback" not in out + err, f"rc={code}"

    report.step("unknown command fails cleanly", unknown)

    def status_stopped():
        code, out, _ = cli("status")
        return code == 0 and "stopped" in out, f"rc={code}"

    report.step("status with nothing running", status_stopped)

    def config_get():
        code, out, _ = cli("config", "get", "PORT")
        got = json.loads(out.strip().splitlines()[-1]) if out.strip() else None
        return (
            code == 0 and got == ports["PORT"],
            f"PORT={got} (smoke wrote {ports['PORT']})",
        )

    report.step("config get reads server_config.json next to the exe", config_get)

    def config_roundtrip():
        code, out, _ = cli("config", "get", "HLS_FORCE_FORMATS")
        original = json.loads(out.strip().splitlines()[-1])
        code1, _, _ = cli("config", "set", "HLS_FORCE_FORMATS=mkv,avi")
        _, out2, _ = cli("config", "get", "HLS_FORCE_FORMATS")
        new = json.loads(out2.strip().splitlines()[-1])
        code2, _, _ = cli("config", "set", "HLS_FORCE_FORMATS=" + ",".join(original))
        _, out3, _ = cli("config", "get", "HLS_FORCE_FORMATS")
        back = json.loads(out3.strip().splitlines()[-1])
        ok = (
            (code, code1, code2) == (0, 0, 0)
            and new == ["avi", "mkv"]
            and back == sorted(original)
        )
        return ok, f"{original} -> {new} -> {back}"

    report.step(
        "config set saves, config get sees it (list setting, restored after)",
        config_roundtrip,
    )

    def config_rejects():
        with open(cfg_path, "rb") as f:
            before = f.read()
        code, _, err = cli("config", "set", "DOWNLOAD_BUFFER_SIZE=5")
        with open(cfg_path, "rb") as f:
            after = f.read()
        return (
            code != 0 and before == after,
            f"rc={code}, file unchanged={before == after}",
        )

    report.step(
        "config set refuses a value config.py's own validation rejects", config_rejects
    )

    def config_constant():
        code, _, err = cli("config", "set", "ALLOWED_EXTENSIONS=txt")
        return code != 0 and "config.py" in err, f"rc={code}"

    report.step(
        "config set explains settings that live only in config.py", config_constant
    )

    def config_list_all():
        code, out, _ = cli("config", "list", "--all")
        return (
            code == 0 and "ALLOWED_EXTENSIONS" in out and "PORT" in out,
            f"rc={code}, {len(out.splitlines())} lines",
        )

    report.step("config list --all shows every constant", config_list_all)

    def config_path():
        code, out, _ = cli("config", "path")
        return (
            code == 0 and "server_config.json" in out and "config.py" in out,
            out.strip().splitlines()[-1][-80:],
        )

    report.step("config path", config_path)

    def tool_version_manage():
        code, out, err = cli("version-manage", "list")
        return code == 0 and "tracked file" in out, f"rc={code} {err.strip()[-80:]}"

    report.step("tool: version-manage list", tool_version_manage)

    def tool_manage_users():
        code, out, err = cli("manage-users", stdin="1\n7\n")
        return code == 0 and "admin" in out and "Traceback" not in err, f"rc={code}"

    report.step("tool: manage-users lists the seeded users", tool_manage_users)

    def tool_purge_versions():
        code, out, err = cli("purge-versions", "--report")
        ok = code == 0 and "Version Engine database" in out and "Traceback" not in err
        return ok, f"rc={code}, report only (changes nothing) {err.strip()[-60:]}"

    report.step("tool: purge-versions --report", tool_purge_versions)

    def tool_eof():
        code, out, err = cli("revoke-shares", stdin="")
        return "Traceback" not in out + err, f"rc={code} (closed stdin ends it quietly)"

    report.step("tool: revoke-shares handles closed input", tool_eof)

    # --- the lifecycle, over the stale pid files phase 1 left behind
    op = _opener()
    report.step(
        "start (detached) and the server answers",
        lambda: _managed_up(op, base, cmd, workdir, env),
    )
    report.step("authenticated session on the managed server", lambda: _login(op, base))

    def status_running():
        code, out, _ = cli("status")
        return code == 0 and "RUNNING" in out, f"rc={code}"

    report.step("status shows RUNNING", status_running)

    def start_again():
        code, out, _ = cli("start")
        return code == 0 and "Already Running" in out, f"rc={code}"

    report.step("a second start does not start a second server", start_again)

    def upload_default():
        code, body = _upload(op, base, "anything.exe", b"MZ")
        stored = os.path.join(workdir, "storage", "anything.exe")
        arrived = _wait_for(lambda: os.path.isfile(stored), 20)
        return (
            code == 200 and arrived,
            f"{code} {body[:40]!r}, assembled={arrived} (ALLOWED_EXTENSIONS is None)",
        )

    report.step("upload of any type works with the default config", upload_default)

    def webdav_restart():
        _wait_for(lambda: _read_pid(workdir, "webdav.pid"), 30)
        old = _read_pid(workdir, "webdav.pid")
        code, out, _ = cli("restart-webdav", timeout=60)
        new = _read_pid(workdir, "webdav.pid")
        return (
            code == 0 and old and new and new != old,
            f"rc={code}, pid {old} -> {new}",
        )

    report.step("restart-webdav (watchdog respawns it)", webdav_restart)

    def logs_tail():
        code, out, _ = cli("logs", "-n", "5")
        dated = [x for x in out.splitlines() if re.match(r"\d{4}-\d{2}-\d{2} \d", x)]
        return code == 0 and len(dated) == 5, f"rc={code}, {len(dated)} log lines"

    report.step("logs -n 5", logs_tail)

    pids = {}
    if psutil is not None:
        for name in ("prod.pid", "webdav.pid", "version_engine.pid"):
            pids[name] = _read_pid(workdir, name)

    def stop():
        t0 = time.time()
        code, out, _ = cli("stop", timeout=90)
        return code == 0 and "stopped" in out, f"rc={code}, {time.time() - t0:.1f}s"

    report.step("stop (graceful)", stop)

    if psutil is not None:

        def alive_now():
            out = []
            for name, pid in pids.items():
                with contextlib.suppress(psutil.Error):
                    if pid and psutil.Process(pid).status() != psutil.STATUS_ZOMBIE:
                        out.append(name)
            return out

        def gone():
            _wait_for(lambda: not alive_now(), 15)
            left = alive_now()
            return not left, (
                f"still alive: {left}"
                if left
                else "server, WebDAV and Version Engine are gone"
            )

        report.step("no process left after stop", gone)

    report.step(
        "no pid / stop file left after stop",
        lambda: (
            not _pid_dir_leftovers(workdir),
            str(_pid_dir_leftovers(workdir) or "clean"),
        ),
    )

    def stop_again():
        code, out, _ = cli("stop")
        return code == 0 and "No server" in out, f"rc={code}"

    report.step("a second stop is harmless", stop_again)

    text = _logs_text(workdir)
    bad = [m for m in BAD_IN_LOG if m in text]
    report.record(
        "no tracebacks or CRITICAL lines in logs/ after the managed run",
        not bad,
        f"found {bad}" if bad else "",
    )


def _phase_editable_config(cmd, workdir, env, ports, report):
    print("\nPhase 3: config.py stays editable")
    shipped = os.path.join(workdir, "config.py")
    if not os.path.isfile(shipped):
        report.skip(
            "edit config.py",
            "this build compiled config.py (built with --compile-config)",
        )
        return
    base = f"https://127.0.0.1:{ports['PORT']}"
    cli = functools.partial(_cli, cmd, workdir, env)
    marker = "ALLOWED_EXTENSIONS = None"

    def edit():
        with open(shipped, encoding="utf-8", newline="") as f:
            text = f.read()
        if marker not in text:
            return False, f"'{marker}' not found: config.py changed, update this test"
        with open(shipped, "w", encoding="utf-8", newline="") as f:
            f.write(text.replace(marker, 'ALLOWED_EXTENSIONS = {"txt"}', 1))
        code, out, _ = cli("config", "get", "ALLOWED_EXTENSIONS")
        got = json.loads(out.strip().splitlines()[-1]) if out.strip() else None
        return code == 0 and got == ["txt"], f"config get -> {got}"

    report.step("editing <exe dir>/config.py changes what the exe uses", edit)
    op = _opener()
    report.step(
        "start with the edited config.py",
        lambda: _managed_up(op, base, cmd, workdir, env),
    )
    report.step("login", lambda: _login(op, base))

    def forbidden():
        code, body = _upload(op, base, "blocked.exe", b"MZ")
        return code == 400 and "not allowed" in body, f"{code} {body[:70]!r}"

    report.step(
        "upload of a forbidden type is refused (the edit reached the running app)",
        forbidden,
    )

    def allowed():
        code, body = _upload(op, base, "fine.txt", b"ok")
        stored = os.path.join(workdir, "storage", "fine.txt")
        arrived = _wait_for(lambda: os.path.isfile(stored), 20)
        return code == 200 and arrived, f"{code}, assembled={arrived}"

    report.step("upload of an allowed type still works", allowed)

    def stop():
        code, _, _ = cli("stop", timeout=90)
        return code == 0, f"rc={code}"

    report.step("stop", stop)


# --------------------------------------------------------------------------- entry


# --------------------------------------------------------------------------- phase 4


def _text_of(path):
    with open(path, encoding="utf-8") as f:
        return f.read()


def _phase_install(cmd, workdir, env, report):
    """Linux: the shipped install.sh, tried in a throw-away folder (never the real /opt)."""
    installer = os.path.join(workdir, "install.sh")
    if os.name == "nt" or not os.path.isfile(installer):
        report.skip("installer", "Linux builds only (install.sh is not in this build)")
        return
    base = tempfile.mkdtemp(prefix="cloudinator-install-")
    prefix, bindir = os.path.join(base, "app"), os.path.join(base, "bin")
    command = os.path.join(bindir, "cloudinator")
    opts = ["--yes", "--prefix", prefix, "--bin-dir", bindir]

    def run_installer(*extra):
        return _cli([installer], workdir, env, *opts, *extra)

    def install():
        rc, out, err = run_installer()
        have = [
            os.path.isfile(os.path.join(prefix, "cloudinator")),
            os.path.isfile(command),
            # the staged copy was run in: its database and keys must not travel into the install
            not os.path.exists(os.path.join(prefix, "db")),
            not os.path.exists(os.path.join(prefix, CONFIG_NAME)),
        ]
        return rc == 0 and all(have), f"rc={rc} {have} {err.strip()[-200:]}"

    def installed_command_runs():
        rc_help, out, _ = _cli([command], base, env, "help")
        rc_status, _, err = _cli([command], base, env, "status")
        ok = rc_help == 0 and "start" in out and rc_status == 0
        return ok, f"help rc={rc_help}, status rc={rc_status} {err.strip()[-200:]}"

    def upgrade_keeps_data():
        os.makedirs(os.path.join(prefix, "db"), exist_ok=True)
        with open(os.path.join(prefix, "db", "marker"), "w", encoding="utf-8") as f:
            f.write("keep me")
        with open(os.path.join(prefix, "config.py"), "a", encoding="utf-8") as f:
            f.write("\n# edited by the smoke test\n")
        rc, out, err = run_installer()
        with open(os.path.join(prefix, "config.py"), encoding="utf-8") as f:
            edited = "edited by the smoke test" in f.read()
        marker = os.path.join(prefix, "db", "marker")
        kept = os.path.isfile(marker) and _text_of(marker) == "keep me"
        ran = os.path.isfile(os.path.join(prefix, "cloudinator"))
        return (
            rc == 0 and kept and edited and ran,
            f"rc={rc} data={kept} config={edited} program={ran} {err.strip()[-200:]}",
        )

    def uninstall_keeps_data():
        rc, out, err = run_installer("--uninstall")
        gone = not os.path.exists(command) and not os.path.exists(
            os.path.join(prefix, "cloudinator")
        )
        kept = os.path.isfile(os.path.join(prefix, "db", "marker"))
        return (
            rc == 0 and gone and kept,
            f"rc={rc} program+command gone={gone} data kept={kept} {err.strip()[-200:]}",
        )

    def purge_removes_all():
        run_installer()  # install again over the kept data, as an operator would
        rc, out, err = run_installer("--uninstall", "--purge")
        return (
            rc == 0 and not os.path.exists(prefix) and not os.path.exists(command),
            f"rc={rc} {err.strip()[-200:]}",
        )

    try:
        report.step("install.sh installs the program and the command", install)
        report.step("the installed command runs (help, status)", installed_command_runs)
        report.step("an upgrade keeps the data and config.py", upgrade_keeps_data)
        report.step(
            "--uninstall removes program and command, keeps data", uninstall_keeps_data
        )
        report.step("--uninstall --purge removes everything", purge_removes_all)
    finally:
        shutil.rmtree(base, ignore_errors=True)


def run(cmd, workdir, timeout=120, force=False):
    workdir = os.path.abspath(workdir)
    present = [n for n in STATE_NAMES if os.path.exists(os.path.join(workdir, n))]
    if present and not force:
        print(
            f"Refusing to run: {workdir} already has runtime state {present}. Use a fresh staged copy."
        )
        return 1

    ports = {
        k: _free_port()
        for k in ("PORT", "WEBDAV_PORT", "WEBDAV_HTTPS_PORT", "SFTP_PORT", "FTP_PORT")
    }
    storage = os.path.join(workdir, "storage")
    os.makedirs(storage, exist_ok=True)
    with open(os.path.join(storage, "hello.txt"), "wb") as f:
        f.write(HELLO)
    cfg = {
        **ports,
        "HOST": "127.0.0.1",
        "WEBDAV_ENABLED": True,
        "WEBDAV_HTTPS_ENABLED": True,
        "SFTP_ENABLED": True,
        "FTP_ENABLED": True,
        "SMB_ENABLED": False,
        "VERSION_ENGINE_ENABLED": True,
    }
    with open(os.path.join(workdir, CONFIG_NAME), "w", encoding="utf-8") as f:
        json.dump(cfg, f, indent=2)

    env = dict(
        os.environ, CLOUDINATOR_FTP_ROOT=storage, PYTHONUNBUFFERED="1", NO_COLOR="1"
    )
    report = Report()
    print(f"Smoke test: {' '.join(cmd)}\n  workdir {workdir}\n  ports {ports}\n")

    try:
        if _phase_foreground(cmd, workdir, env, ports, report, timeout):
            _phase_operator(cmd, workdir, env, ports, report)
            _phase_editable_config(cmd, workdir, env, ports, report)
            _phase_install(cmd, workdir, env, report)
    finally:
        # never leave a managed server behind, whatever failed above
        with contextlib.suppress(Exception):
            _cli(cmd, workdir, env, "stop", timeout=90)

    failed = report.results.count(False)
    print(f"\n{report.results.count(True)} passed, {failed} failed.  Logs: {workdir}")
    if failed:
        print(
            "\n--- last log lines ---\n"
            + "\n".join(_logs_text(workdir).splitlines()[-40:])
        )
    return 1 if failed else 0


if __name__ == "__main__":
    if len(sys.argv) < 3:
        sys.exit(__doc__)
    sys.exit(run(sys.argv[2:], sys.argv[1]))
