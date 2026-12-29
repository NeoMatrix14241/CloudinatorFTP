"""
build/fetch_tools.py (5.50.15): the pinned downloads of the compiled build's tools. No network.

The real downloads are checked by `python build/fetch_tools.py --verify-sources` (it needs the
network: run it after changing a URL or a pin). These tests keep the logic around them honest:
the table of sources is complete and well formed, the Windows 7-Zip MSI is unpacked by name
wherever `msiexec /a` puts the files (msiexec is faked), a companion .dll is never run as a
program, and verify_sources() reports a broken pin or a missing file instead of passing.
"""

import ast
import importlib.util
import io
import os
import re
import stat
import zipfile
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]


@pytest.fixture
def ft():
    # loaded by path under its own name: build/ must never shadow a repo module
    spec = importlib.util.spec_from_file_location(
        "cloudinator_fetch_tools", ROOT / "build" / "fetch_tools.py"
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_every_platform_has_ffmpeg_and_a_rar_tool(ft):
    for key in ("windows-x64", "linux-x64", "linux-arm64"):
        assert (ft.FFMPEG, key) in ft.SOURCES, key
        assert (ft.RAR, key) in ft.SOURCES, key


def test_every_source_is_https_and_a_pin_is_a_sha256(ft):
    for (label, key), source in ft.SOURCES.items():
        assert source.url.startswith("https://"), (label, key)
        if source.sha256:
            assert re.fullmatch(r"[0-9a-f]{64}", source.sha256), (label, key)
        else:
            assert source.checksums_url.startswith("https://"), (label, key)
        assert source.members, (label, key)


def test_the_windows_rar_tool_is_the_full_7zip_not_the_small_extra_package(ft):
    source = ft.SOURCES[(ft.RAR, "windows-x64")]
    assert source.kind == "msi" and source.url.endswith(".msi")
    assert set(source.members) == {"7z.exe", "7z.dll"}  # 7za.exe cannot read RAR


def test_the_windows_hints_name_both_winget_packages(ft):
    hints = "\n".join(ft._HINTS["windows"])
    assert "7zip.7zip" in hints and "RARLab.WinRAR" in hints


def _fake_msiexec(tmp_path, layout, code=0):
    """A stand-in for subprocess.run(msiexec /a ...): writes `layout` under TARGETDIR."""

    def run(cmd, **kwargs):
        assert cmd[1:3] == ["/a", "ARCHIVE"] or cmd[1] == "/a"
        target = next(c for c in cmd if c.startswith("TARGETDIR=")).split("=", 1)[1]
        for rel in layout:
            path = Path(target, rel)
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(b"MZ" + rel.encode())

        class Done:
            returncode = code
            stdout = stderr = ""

        return Done()

    return run


def test_the_msi_is_unpacked_by_name_wherever_msiexec_puts_the_files(
    ft, monkeypatch, tmp_path
):
    monkeypatch.setattr(ft, "IS_WINDOWS", True)
    layout = [
        "Files/7-Zip/7z.exe",
        "Files/7-Zip/7z.dll",
        "Files/7-Zip/7zG.exe",
        "Files/7-Zip/Lang/en.ttt",
    ]
    monkeypatch.setattr(ft.subprocess, "run", _fake_msiexec(tmp_path, layout))
    dest = tmp_path / "bin"
    written = ft._extract_msi(
        "x.msi", {"7z.exe": "7z.exe", "7z.dll": "7z.dll"}, str(dest)
    )
    assert sorted(Path(p).name for p in written) == ["7z.dll", "7z.exe"]
    assert sorted(p.name for p in dest.iterdir()) == [
        "7z.dll",
        "7z.exe",
    ]  # nothing else is kept


def test_the_msi_unpack_refuses_to_guess(ft, monkeypatch, tmp_path):
    monkeypatch.setattr(ft, "IS_WINDOWS", True)
    members = {"7z.exe": "7z.exe", "7z.dll": "7z.dll"}
    monkeypatch.setattr(ft.subprocess, "run", _fake_msiexec(tmp_path, ["a/7z.exe"]))
    with pytest.raises(ft.ToolError, match="7z.dll"):  # one wanted file is missing
        ft._extract_msi("x.msi", members, str(tmp_path / "b1"))
    monkeypatch.setattr(
        ft.subprocess,
        "run",
        _fake_msiexec(tmp_path, ["a/7z.exe", "b/7z.exe", "a/7z.dll"]),
    )
    with pytest.raises(ft.ToolError, match="exactly one"):  # two candidates
        ft._extract_msi("x.msi", members, str(tmp_path / "b2"))
    monkeypatch.setattr(ft.subprocess, "run", _fake_msiexec(tmp_path, [], code=1603))
    with pytest.raises(ft.ToolError, match="1603"):  # msiexec failed
        ft._extract_msi("x.msi", members, str(tmp_path / "b3"))


def test_an_msi_is_only_unpacked_on_windows(ft, monkeypatch, tmp_path):
    monkeypatch.setattr(ft, "IS_WINDOWS", False)
    with pytest.raises(ft.ToolError, match="Windows"):
        ft._extract_msi("x.msi", {"7z.exe": "7z.exe"}, str(tmp_path))


def test_extract_hands_an_msi_to_msiexec_and_a_zip_to_the_zip_reader(
    ft, monkeypatch, tmp_path
):
    seen = {}
    monkeypatch.setattr(
        ft, "_extract_msi", lambda a, m, d: seen.setdefault("msi", (a, m, d)) and []
    )
    ft.extract("p.msi", {"7z.exe": "7z.exe"}, str(tmp_path), "msi")
    assert seen["msi"][0] == "p.msi"
    archive = tmp_path / "t.zip"
    with zipfile.ZipFile(archive, "w") as z:
        z.writestr("top/bin/tool.exe", b"MZ")
    written = ft.extract(
        str(archive), {"tool.exe": "bin/tool.exe"}, str(tmp_path / "out")
    )
    assert [Path(p).name for p in written] == ["tool.exe"]


def test_download_never_runs_a_dll_as_a_program(ft, monkeypatch, tmp_path):
    monkeypatch.setattr(ft, "platform_key", lambda: "windows-x64")
    exe, dll = tmp_path / "7z.exe", tmp_path / "7z.dll"
    exe.write_bytes(b"x")
    dll.write_bytes(b"x")
    monkeypatch.setattr(ft, "fetch", lambda *a, **k: "archive")
    monkeypatch.setattr(ft, "extract", lambda *a, **k: [str(exe), str(dll)])
    probed = []
    monkeypatch.setattr(
        ft, "works", lambda path, *a, **k: probed.append(Path(path).name) or True
    )
    ft.download(ft.RAR, str(tmp_path), lambda *a: None)
    assert probed == ["7z.exe"]


def _one_source(ft, monkeypatch, tmp_path, member, name="tool.zip"):
    archive = tmp_path / name
    with zipfile.ZipFile(archive, "w") as z:
        z.writestr("top/bin/tool.exe", b"MZ")
    source = ft.Source(
        url="https://example.invalid/" + name,
        sha256="0" * 64,
        members={"tool.exe": member},
    )
    monkeypatch.setattr(ft, "SOURCES", {("demo", "windows-x64"): source})
    monkeypatch.setattr(ft, "fetch", lambda *a, **k: str(archive))


def test_verify_sources_passes_when_the_pin_and_the_members_are_right(
    ft, monkeypatch, tmp_path
):
    _one_source(ft, monkeypatch, tmp_path, "bin/tool.exe")
    lines = []
    assert ft.verify_sources(lines.append) == []
    assert "OK" in lines[0] and "tool.zip" in lines[0]


def test_verify_sources_reports_a_missing_member(ft, monkeypatch, tmp_path):
    _one_source(ft, monkeypatch, tmp_path, "bin/other.exe")
    problems = ft.verify_sources(lambda *_: None)
    assert len(problems) == 1 and "windows-x64" in problems[0]


def test_verify_sources_reports_a_failed_download_or_a_wrong_pin(
    ft, monkeypatch, tmp_path
):
    _one_source(ft, monkeypatch, tmp_path, "bin/tool.exe")

    def broken(*args, **kwargs):
        raise ft.ToolError("SHA-256 does not match the pin")

    monkeypatch.setattr(ft, "fetch", broken)
    problems = ft.verify_sources(lambda *_: None)
    assert problems and "SHA-256" in problems[0]


def test_the_command_line_flag_returns_a_failure_code(ft, monkeypatch, capsys):
    monkeypatch.setattr(ft, "verify_sources", lambda log=print: ["x: broken"])
    assert ft.main(["--verify-sources"]) == 1
    monkeypatch.setattr(ft, "verify_sources", lambda log=print: [])
    assert ft.main(["--verify-sources"]) == 0
    assert "all downloads verified" in capsys.readouterr().out


def test_an_installed_winrar_is_looked_for_next_to_7zip(ft, monkeypatch):
    monkeypatch.setattr(ft, "IS_WINDOWS", True)
    monkeypatch.setenv("ProgramFiles", r"C:\Program Files")
    monkeypatch.setenv("ProgramFiles(x86)", r"C:\Program Files (x86)")
    dirs = [str(d).replace("/", "\\") for d in ft._install_dirs()]
    assert any(d.endswith("WinRAR") for d in dirs) and any(
        d.endswith("7-Zip") for d in dirs
    )


@pytest.mark.skipif(os.name == "nt", reason="POSIX permission bits only")
def test_a_written_program_is_executable_by_its_owner_and_no_wider_than_the_umask(
    ft, tmp_path
):
    old = os.umask(0o077)
    try:
        dest = ft._write(io.BytesIO(b"MZ"), str(tmp_path / "tool"))
    finally:
        os.umask(old)
    assert stat.S_IMODE(os.stat(dest).st_mode) == 0o700


def test_no_build_script_sets_a_fixed_permission_mode():
    """A literal such as 0o755 widens what group and others may do (CodeQL, PR 44)."""
    offenders = []
    for path in sorted((ROOT / "build").glob("*.py")):
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if (
                not isinstance(node, ast.Call)
                or getattr(node.func, "attr", "") != "chmod"
            ):
                continue
            if any(
                isinstance(arg, ast.Constant) and isinstance(arg.value, int)
                for arg in node.args
            ):
                offenders.append(f"{path.name}:{node.lineno}")
    assert not offenders, offenders
