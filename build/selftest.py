"""
Self-test for the compiled CloudinatorFTP build (build-only; lives in build/, not in the repo).

Run it as:  cloudinator --cloudinator-role selftest [--skip-external] [-v]
(or `python build/entry.py --cloudinator-role selftest ...` from source; same checks)

Each check exercises the REAL code path a feature needs (builds a pptx, answers a WebDAV
PROPFIND, writes a PPMd 7z, encodes a WebP, ...) instead of just importing the package. Nuitka
drops what it cannot see (dynamic imports, package data, native libraries), and an import alone
would not notice. Exit code 0 means every check passed.

"external" checks need something that is not Python (ffmpeg, an unrar tool, libvips). They are
failures too, unless --skip-external is given.

build.py also reads covered() to make sure every third-party package the shipped code imports
has a check here, so a new dependency cannot slip into the build untested.
"""

import faulthandler
import io
import os
import sys
import tempfile
import time
import traceback

COMPILED = "__compiled__" in globals()
HERE = os.path.dirname(os.path.abspath(__file__))
# The dist folder once compiled; the repo root when run from source (same rule as entry.py).
APP_DIR = HERE if COMPILED else os.path.dirname(HERE)

_CHECKS = []


def _expect(condition, message="check failed"):
    """assert that survives `python -O` and Nuitka's no_asserts (a stripped assert passes silently)."""
    if not condition:
        raise AssertionError(message)


def check(name, covers=(), external=False):
    def deco(fn):
        _CHECKS.append((name, tuple(covers), external, fn))
        return fn

    return deco


def covered():
    """Top-level third-party module names that at least one check exercises."""
    return {m for _, covers, _, _ in _CHECKS for m in covers}


# --------------------------------------------------------------------------- core runtime


@check("python runtime + sqlite FTS5 trigram search")
def _sqlite():
    import sqlite3

    con = sqlite3.connect(":memory:")
    con.execute("CREATE VIRTUAL TABLE t USING fts5(name, tokenize='trigram')")
    con.execute("INSERT INTO t VALUES ('holiday photo.jpg')")
    hits = con.execute("SELECT count(*) FROM t WHERE t MATCH 'liday'").fetchone()[0]
    _expect(hits == 1, "FTS5 trigram MATCH returned no hit")
    return f"sqlite {sqlite3.sqlite_version}"


@check("templates + static data files present and parseable", covers=("jinja2",))
def _data_files():
    from jinja2 import Environment, FileSystemLoader

    tdir = os.path.join(APP_DIR, "templates")
    env = Environment(loader=FileSystemLoader(tdir), autoescape=True)
    for name in ("404.html", "index.html", "login.html", "shared.html"):
        env.get_template(name)
    sdir = os.path.join(APP_DIR, "static")
    count = sum(len(files) for _, _, files in os.walk(sdir))
    _expect(count >= 400, f"static/ has only {count} files")
    for rel in (
        "js/pdf.mjs",
        "js/viewer.mjs",
        "css/login.css",
        ".well-known/security.txt",
    ):
        _expect(
            os.path.isfile(os.path.join(sdir, *rel.split("/"))), f"missing static/{rel}"
        )
    return f"4 templates, {count} static files"


@check("quart + werkzeug (in-process request)", covers=("quart", "werkzeug"))
def _quart():
    import asyncio

    from quart import Quart

    app = Quart("selftest")

    @app.route("/")
    async def index():
        return "ok"

    async def go():
        resp = await app.test_client().get("/")
        return resp.status_code, await resp.get_data()

    code, body = asyncio.run(go())
    _expect((code, body) == (200, b"ok"), (code, body))
    return "GET / -> 200"


@check("hypercorn + HTTP/3 (aioquic) stack", covers=("hypercorn",))
def _h3():
    import aioquic
    import pylsqpack  # noqa: F401
    from aioquic.quic.configuration import QuicConfiguration
    from hypercorn.asyncio import serve  # noqa: F401
    from hypercorn.config import Config

    QuicConfiguration(is_client=False)
    Config()
    return f"aioquic {aioquic.__version__}"


@check("asgiref WSGI->ASGI bridge", covers=("asgiref",))
def _asgiref():
    import asyncio

    from asgiref.wsgi import WsgiToAsgi

    def wsgi(environ, start_response):
        start_response("200 OK", [("Content-Type", "text/plain")])
        return [b"bridged"]

    async def go():
        sent = []

        async def receive():
            return {"type": "http.request", "body": b"", "more_body": False}

        async def send(msg):
            sent.append(msg)

        scope = {
            "type": "http",
            "http_version": "1.1",
            "method": "GET",
            "path": "/",
            "raw_path": b"/",
            "query_string": b"",
            "headers": [],
            "server": ("localhost", 80),
            "client": ("127.0.0.1", 1234),
            "scheme": "http",
            "root_path": "",
        }
        await WsgiToAsgi(wsgi)(scope, receive, send)
        return sent

    sent = asyncio.run(go())
    _expect(sent[0]["status"] == 200 and sent[1]["body"] == b"bridged", sent)
    return "200 bridged"


@check("itsdangerous signed tokens", covers=("itsdangerous",))
def _itsdangerous():
    from itsdangerous import URLSafeTimedSerializer

    s = URLSafeTimedSerializer("selftest-secret")
    _expect(s.loads(s.dumps({"a": 1}), max_age=60) == {"a": 1})
    return "round trip"


# --------------------------------------------------------------------------- crypto / auth


@check("cryptography (RSA, X.509, Fernet)", covers=("cryptography",))
def _cryptography():
    import datetime

    from cryptography import x509
    from cryptography.fernet import Fernet
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import rsa
    from cryptography.x509.oid import NameOID

    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "selftest")])
    now = datetime.datetime.now(datetime.timezone.utc)
    cert = (
        x509.CertificateBuilder()
        .subject_name(name)
        .issuer_name(name)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now)
        .not_valid_after(now + datetime.timedelta(days=1))
        .sign(key, hashes.SHA256())
    )
    _expect(
        cert.public_bytes(serialization.Encoding.PEM).startswith(
            b"-----BEGIN CERTIFICATE"
        )
    )
    f = Fernet(Fernet.generate_key())
    _expect(f.decrypt(f.encrypt(b"x")) == b"x")
    return "cert + Fernet"


@check("pyOpenSSL context", covers=("OpenSSL",))
def _openssl():
    from OpenSSL import SSL

    SSL.Context(SSL.TLS_METHOD)
    return "TLS context"


@check("bcrypt password hashing", covers=("bcrypt",))
def _bcrypt():
    import bcrypt

    h = bcrypt.hashpw(b"pw", bcrypt.gensalt(rounds=4))
    _expect(bcrypt.checkpw(b"pw", h) and not bcrypt.checkpw(b"nope", h))
    return "hash + verify"


# --------------------------------------------------------------------------- protocols


@check(
    "wsgidav WebDAV (dynamic middleware, PROPFIND, dir browser)", covers=("wsgidav",)
)
def _wsgidav():
    from wsgiref.util import setup_testing_defaults

    from wsgidav.fs_dav_provider import FilesystemProvider
    from wsgidav.wsgidav_app import WsgiDAVApp

    with tempfile.TemporaryDirectory() as root:
        with open(os.path.join(root, "hello.txt"), "w", encoding="utf-8") as f:
            f.write("hi")
        app = WsgiDAVApp(
            {
                "provider_mapping": {"/": FilesystemProvider(root)},
                "simple_dc": {"user_mapping": {"*": True}},
                "http_authenticator": {"domain_controller": None},
                "verbose": 0,
                "logging": {"enable": False},
            }
        )

        def call(method, headers=None):
            env = {}
            setup_testing_defaults(env)
            env.update(
                REQUEST_METHOD=method,
                PATH_INFO="/",
                SCRIPT_NAME="",
                CONTENT_LENGTH="0",
                **{"wsgi.input": io.BytesIO(b"")},
            )
            env.update(headers or {})
            status = []
            body = b"".join(app(env, lambda s, h, exc=None: status.append(s)))
            return status[0], body

        status, body = call("PROPFIND", {"HTTP_DEPTH": "0"})
        _expect(status.startswith("207"), status)
        status, body = call("GET", {"HTTP_ACCEPT": "text/html"})
        _expect(status.startswith("200") and b"hello.txt" in body, status)
        return "PROPFIND 207, directory browser 200"


@check("paramiko SFTP", covers=("paramiko",))
def _paramiko():
    import paramiko

    key = paramiko.RSAKey.generate(2048)
    _expect(key.get_bits() == 2048)
    _expect(paramiko.SFTPServerInterface and paramiko.Transport)
    return "RSA host key + SFTP classes"


def _write_self_signed(folder):
    """Write a throwaway cert + key (PEM) into folder; return (certfile, keyfile)."""
    import datetime

    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import rsa
    from cryptography.x509.oid import NameOID

    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "selftest")])
    now = datetime.datetime.now(datetime.timezone.utc)
    cert = (
        x509.CertificateBuilder()
        .subject_name(name)
        .issuer_name(name)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now)
        .not_valid_after(now + datetime.timedelta(days=1))
        .sign(key, hashes.SHA256())
    )
    certfile, keyfile = os.path.join(folder, "t.crt"), os.path.join(folder, "t.key")
    with open(certfile, "wb") as f:
        f.write(cert.public_bytes(serialization.Encoding.PEM))
    with open(keyfile, "wb") as f:
        f.write(
            key.private_bytes(
                serialization.Encoding.PEM,
                serialization.PrivateFormat.TraditionalOpenSSL,
                serialization.NoEncryption(),
            )
        )
    return certfile, keyfile


@check("pyftpdlib FTPS server (TLS handler binds with a cert)", covers=("pyftpdlib",))
def _pyftpdlib():
    from pyftpdlib.authorizers import DummyAuthorizer
    from pyftpdlib.handlers import TLS_FTPHandler
    from pyftpdlib.servers import ThreadedFTPServer

    with tempfile.TemporaryDirectory() as d:

        class Handler(TLS_FTPHandler):
            pass

        Handler.certfile, Handler.keyfile = _write_self_signed(d)
        Handler.authorizer = DummyAuthorizer()
        server = ThreadedFTPServer(("127.0.0.1", 0), Handler)
        port = server.address[1]
        server.close_all()
    return f"bound and closed 127.0.0.1:{port}"


@check("impacket SMB server + NTLM hash", covers=("impacket",))
def _impacket():
    # The NT hash needs MD4, which OpenSSL 3 dropped; impacket falls back to pycryptodomex.
    from Cryptodome.Hash import MD4  # noqa: F401
    from impacket import ntlm, smbserver

    _expect(hasattr(smbserver, "SimpleSMBServer"))
    nt = ntlm.NTOWFv1("pw")
    _expect(len(nt) == 16)
    server = smbserver.SimpleSMBServer(listenAddress="127.0.0.1", listenPort=0)
    server.setSMB2Support(True)
    return "SimpleSMBServer created, NTOWFv1 ok"


# --------------------------------------------------------------------------- previews / archives


@check("python-pptx (bundled templates, save + reopen)", covers=("pptx",))
def _pptx():
    from pptx import Presentation
    from pptx.enum.shapes import MSO_SHAPE_TYPE  # noqa: F401

    prs = Presentation()
    slide = prs.slides.add_slide(prs.slide_layouts[5])
    slide.shapes.title.text = "selftest"
    buf = io.BytesIO()
    prs.save(buf)
    buf.seek(0)
    _expect(len(Presentation(buf).slides) == 1)
    return "1 slide round trip"


@check("openpyxl (write + read-only reopen)", covers=("openpyxl",))
def _openpyxl():
    import openpyxl

    wb = openpyxl.Workbook()
    wb.active["A1"] = 42
    buf = io.BytesIO()
    wb.save(buf)
    buf.seek(0)
    ws = openpyxl.load_workbook(buf, read_only=True, data_only=True).active
    _expect(next(ws.iter_rows(values_only=True))[0] == 42)
    return "A1 == 42"


@check("mammoth (docx -> html)", covers=("mammoth",))
def _mammoth():
    import zipfile

    import mammoth

    ct = (
        '<?xml version="1.0"?><Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
        '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
        '<Default Extension="xml" ContentType="application/xml"/>'
        '<Override PartName="/word/document.xml" ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.document.main+xml"/>'
        "</Types>"
    )
    rels = (
        '<?xml version="1.0"?><Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
        '<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" Target="word/document.xml"/>'
        "</Relationships>"
    )
    doc = (
        '<?xml version="1.0"?><w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">'
        "<w:body><w:p><w:r><w:t>Hello selftest</w:t></w:r></w:p></w:body></w:document>"
    )
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        z.writestr("[Content_Types].xml", ct)
        z.writestr("_rels/.rels", rels)
        z.writestr("word/document.xml", doc)
    buf.seek(0)
    html = mammoth.convert_to_html(buf).value
    _expect("Hello selftest" in html, html)
    return "html produced"


@check("py7zr (PPMd + AES-encrypted 7z)", covers=("py7zr",))
def _py7zr():
    import py7zr
    import pyppmd  # noqa: F401

    archive_key = "pw"

    with tempfile.TemporaryDirectory() as d:
        plain = os.path.join(d, "ppmd.7z")
        filters = [{"id": py7zr.FILTER_PPMD, "order": 6, "mem": 24}]
        with py7zr.SevenZipFile(plain, "w", filters=filters) as z:
            z.writestr(b"hello" * 100, "a.txt")
        with py7zr.SevenZipFile(plain) as z:
            _expect(z.getnames() == ["a.txt"])
        enc = os.path.join(d, "aes.7z")
        with py7zr.SevenZipFile(enc, "w", password=archive_key) as z:
            z.writestr(b"secret", "b.txt")
        with py7zr.SevenZipFile(enc, password=archive_key) as z:
            _expect(z.getnames() == ["b.txt"])
    return "PPMd + AES round trip"


@check("pyzipper (AES zip)", covers=("pyzipper",))
def _pyzipper():
    import pyzipper

    buf = io.BytesIO()
    with pyzipper.AESZipFile(
        buf, "w", compression=pyzipper.ZIP_DEFLATED, encryption=pyzipper.WZ_AES
    ) as z:
        z.setpassword(b"pw")
        z.writestr("a.txt", b"secret")
    buf.seek(0)
    with pyzipper.AESZipFile(buf) as z:
        z.setpassword(b"pw")
        _expect(z.read("a.txt") == b"secret")
    return "AES-256 round trip"


@check("zipstream streaming zip (bulk download)", covers=("zipstream",))
def _zipstream():
    import zipfile

    import zipstream

    zf = zipstream.ZipFile(
        mode="w", compression=zipstream.ZIP_DEFLATED, allowZip64=True
    )
    zf.writestr("a.txt", b"hello")
    data = b"".join(zf)
    _expect(zipfile.ZipFile(io.BytesIO(data)).read("a.txt") == b"hello")
    return "streamed archive valid"


@check("watchdog file events", covers=("watchdog",))
def _watchdog():
    from watchdog.events import FileSystemEventHandler
    from watchdog.observers import Observer

    seen = []

    class H(FileSystemEventHandler):
        def on_created(self, event):
            seen.append(event.src_path)

    with tempfile.TemporaryDirectory() as d:
        obs = Observer()
        obs.schedule(H(), d, recursive=True)
        obs.start()
        try:
            time.sleep(0.3)
            with open(os.path.join(d, "x.txt"), "w", encoding="utf-8") as f:
                f.write("x")
            deadline = time.time() + 5
            while not seen and time.time() < deadline:
                time.sleep(0.1)
        finally:
            obs.stop()
            obs.join(5)
    _expect(seen, "no create event within 5s")
    return "create event received"


# --------------------------------------------------------------------------- external tools


@check("libvips via pyvips (WebP encode)", covers=("pyvips",), external=True)
def _pyvips():
    import pyvips

    img = pyvips.Image.new_from_array([[0, 255], [255, 0]])
    out = img.write_to_buffer(".webp")
    _expect(out[:4] == b"RIFF", "not a WebP")
    return f"libvips {pyvips.version(0)}.{pyvips.version(1)}"


def _run_tool(args, **kw):
    import subprocess

    flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    return subprocess.run(  # noqa: S603 - our own exe / ffmpeg with fixed arguments
        args, capture_output=True, timeout=60, creationflags=flags, **kw
    )


@check("ffmpeg + ffprobe (libx264 -> HLS)", external=True)
def _ffmpeg():
    import shutil

    ffmpeg, ffprobe = shutil.which("ffmpeg"), shutil.which("ffprobe")
    _expect(ffmpeg, "ffmpeg not found on PATH (expected in <app>/bin)")
    _expect(ffprobe, "ffprobe not found on PATH (expected next to ffmpeg)")
    _expect(
        os.path.dirname(ffmpeg) == os.path.dirname(ffprobe),
        "ffprobe is not next to ffmpeg",
    )
    with tempfile.TemporaryDirectory() as d:
        playlist = os.path.join(d, "out.m3u8")
        r = _run_tool(
            [
                ffmpeg,
                "-v",
                "error",
                "-f",
                "lavfi",
                "-i",
                "testsrc=duration=1:size=64x64:rate=10",
                "-c:v",
                "libx264",
                "-pix_fmt",
                "yuv420p",
                "-f",
                "hls",
                "-hls_time",
                "1",
                "-hls_list_size",
                "0",
                playlist,
            ]
        )
        _expect(r.returncode == 0, r.stderr.decode("utf-8", "replace")[:300])
        segs = [n for n in os.listdir(d) if n.endswith(".ts")]
        _expect(os.path.exists(playlist) and segs, "no playlist/segments produced")
        p = _run_tool(
            [
                ffprobe,
                "-v",
                "error",
                "-show_entries",
                "stream=codec_name",
                "-of",
                "csv=p=0",
                os.path.join(d, segs[0]),
            ]
        )
        _expect(
            p.returncode == 0 and b"h264" in p.stdout,
            p.stderr.decode("utf-8", "replace")[:300],
        )
    return f"HLS transcode ok ({os.path.dirname(ffmpeg)})"


@check("rarfile + unrar tool", covers=("rarfile",), external=True)
def _rarfile():
    import rarfile

    rarfile.tool_setup(
        force=True
    )  # raises RarCannotExec when no unrar/unar/bsdtar/7z is found
    with tempfile.TemporaryDirectory() as d:
        bad = os.path.join(d, "not.rar")
        with open(bad, "wb") as f:
            f.write(b"definitely not a rar")
        try:
            rarfile.RarFile(bad)
        except rarfile.NotRarFile:
            pass
        else:
            raise AssertionError("expected NotRarFile")
    return "tool found, NotRarFile raised as the app expects"


# --------------------------------------------------------------------------- UTF-8 + project modules


@check("child process UTF-8 over a pipe")
def _utf8_pipe():
    cmd = _STATE.get("self_cmd")
    _expect(cmd, "self_cmd not provided")
    r = _run_tool(cmd("echo-utf8"))
    out = r.stdout.decode("utf-8")
    _expect(
        r.returncode == 0 and "\u2705" in out and "\U0001f680" in out,
        (
            r.returncode,
            r.stderr[:200],
        ),
    )
    return "emoji survived the pipe"


@check("dynamically loaded project modules (sftp/ftp/smb/webdav servers)")
def _project_modules():
    import importlib

    root = tempfile.mkdtemp(prefix="cloudinator-selftest-")
    os.environ.setdefault("CLOUDINATOR_FTP_ROOT", root)
    for name in (
        "sftp_server",
        "ftp_server",
        "smb_server",
        "webdav_server",
        "version_engine",
    ):
        importlib.import_module(name)
    return "5 modules imported by name, as protocol_manager does"


# --------------------------------------------------------------------------- the exe as an interpreter


def _entry_module():
    """entry.py: the running program itself when compiled / run as a script, else imported."""
    import importlib

    main = sys.modules.get("__main__")
    return main if hasattr(main, "CONTRACT") else importlib.import_module("entry")


@check(
    "psutil (process tree + command line, used by the manage commands)",
    covers=("psutil",),
)
def _psutil():
    import psutil

    me = psutil.Process()
    _expect(me.pid == os.getpid() and psutil.pid_exists(me.pid))
    _expect(me.cmdline(), "psutil returned an empty command line")
    # On Linux and macOS the first multiprocessing semaphore (some earlier check uses one) starts
    # Python's resource tracker, a helper process that lives as long as this one. It is expected;
    # any other child is not. (Windows has no such helper, which is why only Linux failed here.)
    helpers = ("multiprocessing.resource_tracker", "multiprocessing.forkserver")
    strays = []
    for child in me.children(recursive=True):
        try:
            line = " ".join(child.cmdline())
        except psutil.Error:
            continue  # it ended while we looked: not a stray
        if not any(h in line for h in helpers):
            strays.append((child.pid, line[:120]))
    _expect(not strays, f"unexpected child process: {strays}")
    return f"{len(psutil.pids())} processes visible"


@check("repo spawn contract: [sys.executable, script.py] reaches the right role")
def _spawn_contract():
    import json

    cmd = _STATE.get("self_cmd")
    _expect(cmd, "self_cmd not provided")
    base = cmd()[:-1]  # drop --cloudinator-role: what is left starts this program
    if COMPILED:
        _expect(
            os.path.isfile(sys.executable)
            and os.path.samefile(sys.executable, base[0]),
            f"sys.executable={sys.executable!r} is not the exe {base[0]!r}; the repo's own "
            "[sys.executable, script] spawns would fail",
        )
    # exactly what protocol_manager, version_engine, smb_setup (UAC relaunch) and manage.sh do
    cases = (
        ("webdav_server.py", [], "webdav", []),
        ("version_engine.py", ["--worker"], "version-worker", ["--worker"]),
        ("prod_server.py", [], "server", []),
        ("config.py", [], "config", []),
        ("tools/smb_setup.py", ["--resume", "x"], "tool:smb_setup", ["--resume", "x"]),
        ("tools/manage_users.py", [], "tool:manage_users", []),
    )
    env = dict(os.environ, CLOUDINATOR_DRY_RUN="1")
    for rel, extra, role, args in cases:
        r = _run_tool([*base, os.path.join(APP_DIR, rel), *extra], env=env)
        line = next(
            (
                x
                for x in r.stdout.decode("utf-8", "replace").splitlines()
                if x.startswith("ENTRY ")
            ),
            "",
        )
        _expect(line, f"{rel}: no ENTRY line (rc={r.returncode}) {r.stderr[:200]!r}")
        got = json.loads(line[6:])
        _expect(
            got["role"] == role
            and got["args"] == args
            and got["script"] == os.path.basename(rel),
            f"{rel} -> {got}",
        )
    return f"{len(cases)} spawn forms dispatched without starting anything"


@check("every manage command and tool resolves to a role that exists")
def _command_table():
    import importlib

    entry = _entry_module()
    import manage

    for word, (role, _help) in manage.UTILITIES.items():
        _expect(entry.parse([word])[0] == role, f"{word} -> {entry.parse([word])}")
        if role.startswith("tool:"):
            _expect(role[5:] in entry.TOOLS, f"{word}: {role} not in entry.TOOLS")
    for word in manage.COMMANDS:
        _expect(word in manage.HANDLERS, f"manage command {word!r} has no handler")
    for tool in entry.TOOLS:
        mod = importlib.import_module(f"tools.{tool}")
        _expect(callable(getattr(mod, "main", None)), f"tools/{tool}.py has no main()")
    return f"{len(manage.UTILITIES)} utilities, {len(manage.COMMANDS)} commands, {len(entry.TOOLS)} tools"


@check("manage.py and the repo agree on pid / stop / log file locations")
def _manage_paths():
    import logging_setup
    import manage
    import protocol_manager
    import version_engine

    def same(a, b):
        return os.path.normcase(os.path.abspath(a)) == os.path.normcase(
            os.path.abspath(b)
        )

    _expect(
        same(manage.PID_DIR, protocol_manager._PID_DIR),
        "PID_DIR differs from protocol_manager",
    )
    _expect(
        same(manage.PID_DIR, version_engine._PID_DIR),
        "PID_DIR differs from version_engine",
    )
    _expect(
        same(manage.PID_WEBDAV, protocol_manager._WEBDAV_PID_FILE), "webdav.pid differs"
    )
    _expect(
        same(manage.PID_VE, version_engine._VE_PID_FILE), "version_engine.pid differs"
    )
    _expect(
        same(manage.LOG_DIR, logging_setup._LOG_DIR), "logs/ differs from logging_setup"
    )
    _expect(
        same(manage.PID_DIR, os.path.join(APP_DIR, ".manage_pids")),
        "not next to the app",
    )
    return ".manage_pids/ and logs/ are where manage.py looks"


@check("config.py: loaded from the app folder, save/load round trip")
def _config_module():
    import contextlib
    import json

    import config

    here = os.path.dirname(os.path.abspath(config.__file__))
    _expect(
        os.path.samefile(here, APP_DIR),  # 8.3 short and long spellings are one folder
        f"config.py imported from {here}, not from {APP_DIR}",
    )
    for fn in (
        "load_server_config",
        "save_server_config",
        "main_configuration_menu",
        "view_current_settings",
    ):
        _expect(callable(getattr(config, fn, None)), f"config.{fn} missing")
    plain = not hasattr(config, "__compiled__")  # Nuitka marks compiled modules
    shipped = os.path.join(APP_DIR, "config.py")
    if COMPILED and os.path.isfile(shipped):
        _expect(
            plain, "config.py is shipped next to the exe but a compiled copy is used"
        )
    real = config._SERVER_CONFIG_FILE
    path = os.path.join(
        tempfile.mkdtemp(prefix="cloudinator-selftest-"), "server_config.json"
    )
    try:
        config._SERVER_CONFIG_FILE = path
        with contextlib.redirect_stdout(io.StringIO()):
            config.save_server_config()
            config.load_server_config()
        with open(path, encoding="utf-8") as f:
            _expect("PORT" in json.load(f), "PORT missing from the saved config")
    finally:
        config._SERVER_CONFIG_FILE = real
    return "plain source (editable)" if plain else "compiled into the exe"


_STATE = {}


def run(self_cmd=None, argv=()):
    """Run every check, print a report, return the process exit code."""
    # A check that crashes the interpreter (a native library, exit code 139) would otherwise
    # leave no trace of which one it was: this prints the Python stack at the moment of the crash.
    faulthandler.enable()
    skip_external = "--skip-external" in argv
    verbose = "-v" in argv
    _STATE["self_cmd"] = self_cmd
    compiled = "__compiled__" in globals()
    print(
        f"CloudinatorFTP self-test | Python {sys.version.split()[0]} | compiled={compiled} | {APP_DIR}"
    )
    passed = failed = skipped = 0
    width = max(len(n) for n, *_ in _CHECKS)
    for name, _covers, external, fn in _CHECKS:
        if external and skip_external:
            skipped += 1
            print(f"  SKIP  {name.ljust(width)}  (--skip-external)")
            continue
        t0 = time.time()
        try:
            detail = fn() or ""
            passed += 1
            print(f"  PASS  {name.ljust(width)}  {detail}  [{time.time() - t0:.1f}s]")
        # a check may fail in any way, including by calling sys.exit(): report it and go on.
        # Ctrl+C (KeyboardInterrupt) still stops the whole run.
        except (Exception, SystemExit) as e:
            failed += 1
            msg = f"{type(e).__name__}: {e}".splitlines()[0][:200]
            print(f"  FAIL  {name.ljust(width)}  {msg}")
            if verbose:
                traceback.print_exc()
    print(f"\n{passed} passed, {failed} failed, {skipped} skipped")
    return 1 if failed else 0
