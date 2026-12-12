"""Owned recording folders and restartable relocation of flat-library media."""

from __future__ import annotations

import json
import logging
import os
import re
import shutil
from pathlib import Path

MARKER = ".streamclip-recording.json"
COLUMNS = ("path", "transcript_path", "danmaku_path", "recap_path", "publish_package_path")
SIDECARS = {
    ".danmaku.jsonl",
    ".danmaku.xml",
    ".info.json",
    ".transcript.json",
    ".transcript.srt",
    ".transcript.corrected.txt",
    ".transcript.correction.json",
    ".suggested_terms.json",
    ".publish.json",
    ".recap.md",
    ".silence_map.json",
    ".analysis-checkpoint.json",
}


def layout(folder: Path) -> dict:
    marker = folder / MARKER
    if not marker.is_file():
        return {}
    if marker.is_symlink() or folder.resolve() != folder.absolute():
        raise ValueError("录播目录或目录标记指向其他位置")
    data = json.loads(marker.read_text(encoding="utf-8"))
    if (
        not isinstance(data, dict)
        or data.get("folder") != folder.name
        or not folder.name.endswith("_" + str(data.get("id")))
    ):
        raise ValueError("录播目录标记不匹配")
    return data


def recording_sidecar(source: Path, suffix: str) -> Path:
    if source.name.startswith("source.") and (source.parent / MARKER).is_file():
        return source.parent / suffix.lstrip(".")
    return source.with_suffix(suffix)


def allocate(root: Path, row: dict, previous: Path | None = None) -> Path:
    root = root.resolve()
    stamp = re.match(r"\d{4}-\d{2}-\d{2}", row["started_at"])
    room = re.sub(r"[^\w-]", "_", row["room_id"])[:40] or "local"
    stem = f"{stamp[0] if stamp else 'undated'}_{room}"
    index = 0
    while True:
        name = f"{stem}{'-' + str(index) if index else ''}_{row['id']}"
        folder = root / name
        info = {
            "folder": name,
            "id": row["id"],
            "live_id": row["live_id"],
            "previous_source": str(previous or ""),
        }
        try:
            folder.mkdir()
        except FileExistsError:
            existing = layout(folder) if previous else {}
            if existing and all(existing.get(k) == v for k, v in info.items()):
                return folder
            index += 1
            continue
        try:
            (folder / MARKER).write_text(json.dumps(info, ensure_ascii=False), encoding="utf-8")
        except BaseException:
            (folder / MARKER).unlink(missing_ok=True)
            folder.rmdir()
            raise
        return folder


def _remap(value, paths):
    if isinstance(value, str):
        return paths.get(value, value)
    if isinstance(value, dict):
        return {key: _remap(item, paths) for key, item in value.items()}
    if isinstance(value, list):
        return [_remap(item, paths) for item in value]
    return value


def protected_sources(conn) -> set[Path]:
    origins: set[Path] = set()
    for row in conn.execute(
        "SELECT payload_json FROM tasks WHERE kind='media_import' AND json_valid(payload_json)"
    ):
        payload = json.loads(row[0])
        if isinstance(payload, dict):
            origins.update(Path(payload[k]).absolute() for k in ("source", "danmaku") if payload.get(k))
    return origins


def _write_json(path, data):
    from app import write_json_atomic

    write_json_atomic(path, data)


def _complete_relocation(db, folder, info):
    entries = info.get("pending") or []
    if not entries:
        return
    with db._connect() as conn:
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute(
            "SELECT path FROM recordings WHERE id=? AND live_id=?", (info["id"], info["live_id"])
        ).fetchone()
        if not row or Path(row[0]).parent != folder:
            return
        # Recheck origins and references after committing the new location. A concurrent
        # import can register an original even while the new folder is being prepared.
        protected = protected_sources(conn)
        others = conn.execute(
            "SELECT path,transcript_path,danmaku_path,recap_path,publish_package_path FROM recordings WHERE id<>? AND deleted=0",
            (info["id"],),
        )
        for other in others:
            base = Path(other[0]).parent
            protected.update(base / value for value in other if value)
        protected.update(
            Path(value[0]).absolute()
            for value in conn.execute(
                "SELECT path FROM clips WHERE path<>'' UNION SELECT thumbnail_path FROM clips WHERE thumbnail_path<>''"
            )
        )
        source = Path(info["previous_source"])
        if source.parent != folder.parent:
            raise ValueError("旧目录路径不匹配")
        pending = []
        old_to_new = {}
        for name, destination, dev, ino, size, mtime in entries:
            if (
                Path(name).name != name
                or Path(destination).name != destination
                or not name.startswith(source.stem + ".")
            ):
                raise ValueError("旧录播文件路径无效")
            old = folder.parent / name
            old_to_new[str(old)] = str(folder / destination)
            if source in protected or old in protected or old.is_symlink():
                continue
            try:
                st = old.stat()
                if (st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns) == (dev, ino, size, mtime):
                    old.unlink()
            except FileNotFoundError:
                pass
            except OSError:
                logging.warning("录播 #%s 已迁移，旧文件被占用：%s", info["id"], old.name)
                pending.append([name, destination, dev, ino, size, mtime])
        for name in ("publish.json", "analysis-checkpoint.json"):
            artifact = folder / name
            if not artifact.is_file():
                continue
            try:
                original = json.loads(artifact.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
            updated = _remap(original, old_to_new)
            if updated != original:
                _write_json(artifact, updated)
        if pending:
            info["pending"] = pending
        else:
            info.pop("pending", None)
        _write_json(folder / MARKER, info)


def migrate(db, root: Path, recording_id: int, scratch: set[str]) -> dict:
    """Relocate only flat files in the configured library, leaving external and shared paths intact."""
    row = db.get_recording(recording_id) or {}
    source = Path(row.get("path", ""))
    if not row or row["deleted"] or row["status"] in {"starting", "recording", "stopping"}:
        return row
    info = layout(source.parent) if source.name.startswith("source.") else {}
    if info:
        if (info["id"], info["live_id"]) != (row["id"], row["live_id"]):
            raise ValueError("录播目录属于其他录播")
        _complete_relocation(db, source.parent, info)
        return row
    if source.parent != root.resolve() or not source.is_file() or source.is_symlink():
        return row
    # An unmerged live session has multiple time origins; keep all its segments in their original layout.
    if re.search(r"\.part\d+$", source.stem) or any(source.parent.glob(source.stem + ".part*.ts")):
        return row
    with db._connect() as conn:
        conn.execute("BEGIN IMMEDIATE")
        current = conn.execute("SELECT * FROM recordings WHERE id=?", (recording_id,)).fetchone()
        if not current or current["path"] != str(source) or current["deleted"]:
            return dict(current) if current else {}
        row = dict(current)
        # A shared stem can own implicit sidecars even when the media extensions differ.
        for entry in conn.execute(
            "SELECT path FROM recordings WHERE id<>? AND deleted=0 UNION ALL SELECT path FROM clips",
            (recording_id,),
        ):
            if entry[0] and Path(entry[0]).with_suffix("") == source.with_suffix(""):
                return row
        folder = allocate(root, row, source)
        mapping = {source: folder / ("source" + source.suffix.lower())}
        for suffix in SIDECARS | scratch:
            if suffix == ".info.json" and row["source_type"] == "replay":
                continue  # yt-dlp metadata is transient and cleaned by the downloader.
            old = source.with_suffix(suffix)
            if old.is_file() and not old.is_symlink():
                mapping[old] = folder / suffix.lstrip(".")
        references = {str(old): str(new) for old, new in mapping.items()}
        # Keep every original until the DB transaction points to a complete new layout.
        for old, new in mapping.items():
            if new.exists():
                if (
                    new.is_symlink()
                    or not new.is_file()
                    or (
                        not old.samefile(new)
                        and (old.stat().st_size, old.stat().st_mtime_ns)
                        != (new.stat().st_size, new.stat().st_mtime_ns)
                    )
                ):
                    raise ValueError(f"目标录播文件已被占用：{new.name}")
                continue
            temporary = new.with_name("." + new.name + ".migrating")
            temporary.unlink(missing_ok=True)
            try:
                try:
                    os.link(old, temporary)
                except OSError:
                    shutil.copy2(old, temporary)
                temporary.replace(new)
            finally:
                temporary.unlink(missing_ok=True)
        changes = {}
        for key in COLUMNS:
            if row[key]:
                original = source.parent / row[key]
                changes[key] = str(mapping.get(original, original))
        changes["metadata_json"] = json.dumps(
            _remap(json.loads(row["metadata_json"] or "{}"), references), ensure_ascii=False
        )
        conn.execute(
            f"UPDATE recordings SET {','.join(key + '=?' for key in changes)} WHERE id=?",
            (*changes.values(), recording_id),
        )
        for task in conn.execute(
            "SELECT id,result_json FROM tasks WHERE json_valid(result_json) AND json_extract(result_json,'$.recording_id')=?",
            (recording_id,),
        ).fetchall():
            conn.execute(
                "UPDATE tasks SET result_json=? WHERE id=?",
                (json.dumps(_remap(json.loads(task[1]), references), ensure_ascii=False), task[0]),
            )
        info = layout(folder)
        old_stats = [(old, new, old.stat()) for old, new in mapping.items()]
        info["pending"] = [
            [old.name, new.name, st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns] for old, new, st in old_stats
        ]
        _write_json(folder / MARKER, info)
    _complete_relocation(db, folder, info)
    return dict(row, **changes)
