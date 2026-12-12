"""Offline checks for public Git snapshots and local development builds."""

import argparse

import hashlib
import json
from pathlib import Path, PurePosixPath
import re
import subprocess
from xml.etree.ElementTree import ParseError

from safe_xml import parse_public_xml

from app_updates import LOCAL_HISTORY, VERSION, version_key


ROOT = Path(__file__).resolve().parent
PRIVATE_PARTS = {
    "data", "references", ".learnings", ".impeccable", ".claude", ".codex",
    ".venv", ".runtime", "venv", "env", "node_modules", "__pycache__", "build", "dist",
}
PRIVATE_NAMES = {
    "project_work_log.md", "highlight_selection_and_copy_review.md",
    "config.json", "appearance.json", "当前会话工作报告.md", "高光选题与文案复核.md",
}
PRIVATE_SUFFIXES = {
    ".exe", ".dll", ".db", ".sqlite", ".sqlite3", ".log", ".pem", ".key",
    ".mp4", ".mkv", ".flv", ".ts", ".mp3", ".wav", ".srt", ".ass", ".zip",
}
RETIRED_ART = {
    "character.png", "character-sticker.png", "character-provenance.json",
    "wallpaper-studio.png", "wallpaper-sky.png", "wallpaper-orbits.png",
    "wallpaper-ice-studio.png", "wallpaper-ice-sky.png", "wallpaper-ice-header.png",
}
PATTERNS = {
    "private-key": re.compile(rb"-----BEGIN (?:RSA |EC |OPENSSH |DSA )?PRIVATE KEY-----"),
    "service-token": re.compile(
        rb"\b(?:sk-[A-Za-z0-9_-]{20,}|gh[pousr]_[A-Za-z0-9]{25,}"
        rb"|github_pat_[A-Za-z0-9_]{30,}|AKIA[A-Z0-9]{16})\b"
    ),
    "personal-home-path": re.compile(rb"""(?i)[A-Z]:[\\/]+Users[\\/]+[^\s\\/"'<>|\x00]+"""),
    "developer-cache-path": re.compile(rb"(?i)[A-Z]:[\\/]+CodexBuildCache(?:[\\/]|$)"),
    "personal-email": re.compile(rb"\b[0-9]{5,}@qq\.com\b"),
}


def qt_translation(path: PurePosixPath, content: bytes) -> bool:
    if path.parent != PurePosixPath("translations") or path.suffix != ".ts":
        return False
    # Qt Linguist emits a bare TS doctype. Internal and external DTDs remain rejected.
    try:
        root = parse_public_xml(content.replace(b"<!DOCTYPE TS>", b"", 1))
    except (ParseError, ValueError, LookupError):
        return False
    return root.tag == "TS"


def problems(name: str, content: bytes) -> list[str]:
    path = PurePosixPath(name.lower())
    result = []
    if (
        any(part in PRIVATE_PARTS for part in path.parts)
        or any(part.startswith(".venv.before-") for part in path.parts)
        or path.name in PRIVATE_NAMES
        or (path.suffix in PRIVATE_SUFFIXES and not qt_translation(path, content))
        or (path.name.startswith(".env") and path.name != ".env.example")
        or re.search(r"\.(?:db|sqlite3?)-(?:wal|shm|journal)$", path.name)
        or ("cookie" in path.name and path.suffix == ".txt")
    ):
        result.append("private-or-generated-file")
    if len(content) >= 50 * 1024 * 1024:
        result.append("large-git-blob")
    if path.parent == PurePosixPath("assets/ui") and path.name in RETIRED_ART:
        result.append("retired-artwork")
    # Ban dormant references in shipped UI/code as well as the asset files.
    if path.suffix == ".qml" or name in {"app.py", "legacy/character_theme.py", "quick_theme.py", "tools/build_ui_art.py"} or (path.parts[0] == "streamclip" and path.suffix == ".py"):
        blocked = ("character.png", "character-sticker.png", "wallpaper-studio.png", "wallpaper-sky.png",
                   "wallpaper-orbits.png", "wallpaper-ice-", "羽啾的切片工作台", "羽啾 · 薄荷", "冰蓝 · 蝶影")
        if any(term.encode() in content for term in blocked):
            result.append("retired-ui-reference")
    # Inspect binary payloads too; remove NUL interleaving to catch UTF-16
    # strings without treating a binary header as permission to skip scanning.
    views = (content, content.replace(b"\0", b""))
    result.extend(label for label, pattern in PATTERNS.items() if any(pattern.search(view) for view in views))
    return result


def check_rules() -> None:
    for name in (
        "data/config.json", "backup/app.db-wal", ".env", ".env.local",
        ".learnings/ERRORS.md", "tools/ffmpeg.exe", "session-cookies.txt",
        "当前会话工作报告.md",
        "Project_Work_Log.md", "Highlight_Selection_and_Copy_Review.md",
        ".runtime/python-install.log", ".venv.before-old/pyvenv.cfg",
    ):
        assert problems(name, b"") == ["private-or-generated-file"], name
    for name in ("app.py", ".env.example", "assets/ui/art-provenance.json", "LICENSE"):
        assert not problems(name, b"")
    for name in RETIRED_ART:
        assert problems("assets/ui/" + name, b"") == ["retired-artwork"], name
    assert problems("app.py", ("ghp_" + "a" * 30).encode()) == ["service-token"]
    assert problems("notes.md", ("E:" + "/Users/private/file").encode()) == ["personal-home-path"]
    assert problems("notes.md", ("D:" + "/Users/测试用户/file").encode()) == ["personal-home-path"]
    assert problems("notes.md", ("E:" + "/CodexBuildCache/build").encode()) == ["developer-cache-path"]
    assert problems("notes.md", ("123456789" + "@qq.com").encode()) == ["personal-email"]
    assert problems("key.txt", ("-----BEGIN " + "PRIVATE KEY-----").encode()) == ["private-key"]
    translation = b'<?xml version="1.0"?><!DOCTYPE TS><TS version="2.1"/>'
    assert not problems("translations/ui.ts", translation)
    assert problems("recording.ts", translation) == ["private-or-generated-file"]
    for bad_source in (b"media packet", b"<OTHER/>", b"<TS>", b"<!DOCTYPE TS [ ]><TS/>"):
        assert problems("translations/ui.ts", bad_source) == ["private-or-generated-file"]
    assert problems("translations/ui.ts", b"<TS>" + ("ghp_" + "a" * 30).encode() + b"</TS>") == ["service-token"]
    assert not problems("test.py", b"api_key='offline-test-key'")
    token = "ghp_" + "a" * 30
    for data in (b"\0" + token.encode(), b"\0" * 9000 + token.encode(),
                 token.encode("utf-16-le"), token.encode("utf-16-be")):
        assert problems("asset.bin", data) == ["service-token"]
    assert not problems("asset.bin", b"\0" * 9000 + b"ordinary binary asset")


def local_build_inputs() -> list[str]:
    """Scan local source and the data declarations used by the Windows builder."""
    names = {"build.ps1", "CHANGELOG.md", "start.ps1", "StartStreamClip.cmd", "README.md", "requirements.txt",
             "tools/prepare_song_models.py", "tools/moss-runtime/build.py", "tools/moss-runtime/low-memory.patch"}
    for pattern in ("*.py", "*.qml", "streamclip/**/*.py"):
        names.update(path.relative_to(ROOT).as_posix() for path in ROOT.glob(pattern))
    for raw_line in (ROOT / "build.ps1").read_text(encoding="utf-8").splitlines():
        line = raw_line.strip().removesuffix(chr(96)).rstrip()
        if not line.startswith(("--add-data", "--add-binary")):
            continue
        if line == "--add-data ($localHistory + ';.')":
            continue  # Generated from the changelog included above.
        match = re.fullmatch(r"--add-(data|binary) \(\(Join-Path \$appRoot '([^']+)'\) \+ ';([^']+)'\)", line)
        if not match:
            raise ValueError(f"Unrecognized build input: {line}")
        kind, source, _ = match.groups()
        name = source.replace(chr(92), "/")
        path = ROOT / name
        if not path.resolve().is_relative_to(ROOT) or path.is_symlink():
            raise ValueError(f"Build input outside project: {name}")
        if kind == "binary":
            if name == "tools/moss-runtime/transcribe.dll":
                from streamclip.asr.moss_models import _runtime_ok
                if path.exists() and not _runtime_ok(True):
                    raise ValueError("Invalid MOSS runtime")
            elif name != "tools/ncmrecognize.exe":
                raise ValueError(f"Unexpected local binary: {name}")
            continue  # The builder checks the pinned executable hash before packaging.
        if path.is_dir():
            names.update(p.relative_to(ROOT).as_posix() for p in path.rglob("*") if not p.is_dir() or p.is_symlink())
        else:
            names.add(name)
    return sorted(names)


def check_release(*, local_build: bool = False) -> None:
    check_rules()
    if local_build:
        names = local_build_inputs()
    else:
        assert subprocess.run(["git", "diff", "--quiet", "--"], cwd=ROOT).returncode == 0, (
            "Tracked working files differ from the index; stage the reviewed version before publishing."
        )
        names = subprocess.check_output(
            ["git", "ls-files", "-z", "--cached", "--others", "--exclude-standard"],
            cwd=ROOT,
        ).decode("utf-8").split("\0")
        names = sorted(set(filter(None, names)))
    assert names, "No release files"
    failures = []
    for name in names:
        path = ROOT / name
        if path.is_symlink() or not path.is_file():
            failures.append(f"{name}: not a regular file")
            continue
        failures.extend(f"{name}: {label}" for label in problems(name, path.read_bytes()))
    assert not failures, "\n".join(failures)

    readme = (ROOT / "README.md").read_text(encoding="utf-8")
    if local_build:
        assert all(name in names for name in ("SongCutsPage.qml", "song_audio.py", "song_netease.py", "song_workflow.py",
            "licenses/ncmrecognize-LICENSES.txt", "licenses/song-audio-models.md", "licenses/moss-runtime.txt",
            "THIRD_PARTY_NOTICES.md"))
        assert "## 自动歌切" in readme and "(THIRD_PARTY_NOTICES.md)" in readme
    else:
        assert (ROOT / "LICENSE").read_bytes() == (ROOT / "licenses/hikami-go-LICENSE").read_bytes()
        rights = (ROOT / "assets/ui/ASSET_RIGHTS.md").read_text(encoding="utf-8")
        assert "旧版第三方角色素材已移除" in rights and "不代表第三方权利保证" in rights
        assert "assets/ui/ASSET_RIGHTS.md" in readme and "GPL" in readme
        assert all(section in readme for section in ("## 功能", "## 下载", "## 运行要求", "## 源码启动"))
    assert "## 版本与更新" in readme and "(CHANGELOG.md)" in readme
    assert f"## v{VERSION}" in (ROOT / "CHANGELOG.md").read_text(encoding="utf-8")
    from streamclip.history import release_history as parse_changelog
    assert parse_changelog(ROOT / "CHANGELOG.md") == LOCAL_HISTORY
    assert version_key(LOCAL_HISTORY[0]["version"]) == version_key(VERSION)
    assert {"VersionPage.qml", "app_updates.py", "install-update.ps1", "update_test.py",
            "assets/ui/icons/download.svg"} <= set(names), "Update resources missing from the public snapshot."
    assert not any(term in readme for term in (
        "皮肤", "主题", "极昼", "黑夜", "太阳娘", "月亮娘",
        "旧版第三方角色", "生成记录不代表",
    )), "README should focus on application workflows, not appearance changes."
    generation = json.loads((ROOT / "assets/ui/generation-provenance.json").read_text(encoding="utf-8"))
    manifest = json.loads((ROOT / "assets/ui/art-provenance.json").read_text(encoding="utf-8"))
    sources = {"app-icon-source.png", "wallpaper-day.png", "wallpaper-night.png",
               "wallpaper-sun.png", "wallpaper-moon.png"}
    assets = sources | {"wallpaper-day-header.png", "wallpaper-night-header.png",
                        "app-icon.png", "app-icon.ico"}
    assert len(generation["sources"]) == len(sources)
    assert {entry["file"] for entry in generation["sources"]} == sources
    assert all(entry["references"] == [] for entry in generation["sources"])
    assert len(manifest["assets"]) == len(assets)
    assert {entry["file"] for entry in manifest["assets"]} == assets
    assert {name for name in names if name.startswith("assets/ui/")
            and PurePosixPath(name).suffix in {".png", ".ico"}} == {
                "assets/ui/" + name for name in assets}
    for entry in generation["sources"] + manifest["assets"]:
        file = ROOT / "assets/ui" / entry["file"]
        assert hashlib.sha256(file.read_bytes()).hexdigest() == entry["sha256"], file.name
    scope = "local build inputs" if local_build else "public snapshot files"
    print(f"Verified {len(names)} {scope}, documentation and artwork hashes.")
    print("Five reference-free originals verified; retired character assets are absent from this snapshot.")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--local-build", action="store_true", help="Check local build inputs in a private development tree")
    check_release(local_build=parser.parse_args().local_build)
