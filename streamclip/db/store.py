"""SQLite persistence and migrations."""
from __future__ import annotations

import json
import re
import sqlite3
import threading
import uuid
import weakref
from contextlib import closing, contextmanager, nullcontext
from hikami_glossary import GlossaryStore
from pathlib import Path
from streamclip import recording_files
from streamclip.llm.prompts import DEFAULT_PUBLISH_TID, EDITORIAL_PROFILES
from streamclip.states import SONG_TASK_KINDS, ClipState, RecordingState, TaskState, UploadState, transition
from typing import Any
from collections.abc import Callable, Iterable
from streamclip.bilibili.client import bilibili_login_uid
from streamclip.common import CLIP_REVIEW_STATES, TaskCancelled, encrypt_cookie, now_text, parse_cookie
from streamclip.llm.editorial import clean_publish_title


class Database:
    def __init__(self, path: Path, *, reuse_connections: bool = False):
        self.path = path
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._threads = weakref.WeakKeyDictionary() if reuse_connections else None
        self._connection_lock = threading.Lock()
        self._local = threading.local()
        try:
            self._init_schema()
            self.glossary = GlossaryStore(self._connect)
            self.glossary.initialize()
            with self._connect() as conn:
                conn.execute("CREATE TABLE IF NOT EXISTS ui_revisions(name TEXT PRIMARY KEY, revision INTEGER NOT NULL)")
                for table in ("rooms", "recordings", "song_candidates", "clips", "uploads", "tasks", "cookie_accounts",
                              "glossary_entries", "glossary_channels", "glossary_candidates", "glossary_meta"):
                    conn.execute("INSERT OR IGNORE INTO ui_revisions VALUES(?,0)", (table,))
                    for operation in ("INSERT", "UPDATE", "DELETE"):
                        conn.execute(f"CREATE TRIGGER IF NOT EXISTS ui_rev_{table}_{operation} AFTER {operation} ON {table} "
                                     f"BEGIN UPDATE ui_revisions SET revision=revision+1 WHERE name='{table}'; END")
        except BaseException:
            self.close()
            raise

    def _open_connection(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.path, timeout=30, check_same_thread=False)
        try:
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA foreign_keys=ON")
            conn.execute("PRAGMA synchronous=NORMAL")
            return conn
        except BaseException:
            conn.close()
            raise

    def ui_revisions(self) -> dict[str, int]:
        with self._connect() as conn:
            return dict(conn.execute("SELECT name,revision FROM ui_revisions"))

    @staticmethod
    def _migrate_editorial_profiles(conn: sqlite3.Connection) -> None:
        if "editorial_profile" not in {row[1] for row in conn.execute("PRAGMA table_info(rooms)")}:
            conn.execute("ALTER TABLE rooms ADD COLUMN editorial_profile TEXT NOT NULL DEFAULT ''")
        # SQLite cannot ALTER a column default. Copy existing rows and recreate
        # custom indexes and triggers in the caller's migration transaction.
        if not any(row["name"] == "tid" and row["dflt_value"] == "17" for row in conn.execute("PRAGMA table_info(uploads)")):
            return
        schema = conn.execute("SELECT sql FROM sqlite_master WHERE type='table' AND name='uploads'").fetchone()[0]
        schema, changed = re.subn(r"(?i)(\btid\s+INTEGER\s+NOT\s+NULL\s+DEFAULT\s+)17\b", rf"\g<1>{DEFAULT_PUBLISH_TID}", schema)
        if not changed:
            raise ValueError("投稿表的旧版分区定义无法识别，已保留原表。")
        objects = [row[0] for row in conn.execute("SELECT sql FROM sqlite_master WHERE tbl_name='uploads' AND type IN ('index','trigger') AND sql IS NOT NULL")]
        sequence = conn.execute("SELECT seq FROM sqlite_sequence WHERE name='uploads'").fetchone()
        conn.execute("CREATE TABLE uploads_new " + schema[schema.index("("):])
        columns = ",".join('"' + row["name"].replace('"', '""') + '"' for row in conn.execute("PRAGMA table_info(uploads)"))
        conn.execute(f"INSERT INTO uploads_new({columns}) SELECT {columns} FROM uploads")
        conn.execute("DROP TABLE uploads")
        conn.execute("ALTER TABLE uploads_new RENAME TO uploads")
        if sequence:
            conn.execute("UPDATE sqlite_sequence SET seq=MAX(seq,?) WHERE name='uploads'", (sequence[0],))
        for ddl in objects:
            conn.execute(ddl)

    @contextmanager
    def _connect(self) -> Iterable[sqlite3.Connection]:
        # Nested scopes retain independent commit/rollback semantics.
        reuse = self._threads is not None and not getattr(self._local, "busy", False)
        if reuse:
            thread = threading.current_thread()
            with self._connection_lock:
                entry = self._threads.get(thread)
                if entry is None:
                    conn = self._open_connection()
                    entry = (conn, weakref.finalize(thread, conn.close))
                    self._threads[thread] = entry
                conn = entry[0]
            self._local.busy = True
        else:
            conn = self._open_connection()
        try:
            with conn:
                yield conn
        finally:
            if reuse:
                self._local.busy = False
            else:
                conn.close()

    def close(self) -> None:
        """Release persistent handles after the caller has stopped its workers."""
        if self._threads is not None:
            with self._connection_lock:
                for _, finish in list(self._threads.values()):
                    finish()
                self._threads.clear()

    def _init_schema(self) -> None:
        # A private connection permits SQLite's transactional table-rebuild procedure
        # without changing foreign-key enforcement on any runtime reader or writer.
        from app import decrypt_cookie
        with closing(self._open_connection()) as conn, conn:
            conn.execute("PRAGMA foreign_keys=OFF")
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("BEGIN IMMEDIATE")
            version = conn.execute("PRAGMA user_version").fetchone()[0]
            migrations = (self._migrate_workflow_schema, self._migrate_library_indexes, self._migrate_account_uid, self._migrate_editorial_profiles, self._migrate_private_reviews, self._migrate_ai_usage, self._migrate_songs, self._migrate_upload_reviews, self._migrate_upload_archive)
            if version > len(migrations):
                raise ValueError("数据库来自更高版本，请使用相应版本的 StreamClip。")
            for index in range(version, len(migrations)):
                migrations[index](conn)
                conn.execute(f"PRAGMA user_version={index + 1}")
            # Upgrade only readable legacy credentials; never overwrite an
            # unreadable account or change its identity/status during migration.
            # Clear replaced cells as DPAPI blobs may move to larger pages.
            conn.execute("PRAGMA secure_delete=ON")
            for row in conn.execute("SELECT id,uid,cookie_ciphertext FROM cookie_accounts WHERE uid='' OR cookie_ciphertext NOT LIKE 'dpapi:%'").fetchall():
                old = str(row["cookie_ciphertext"] or "")
                if old:
                    cookie = decrypt_cookie(old)
                    if cookie:
                        uid = parse_cookie(cookie).get("DedeUserID", "")
                        if uid != row["uid"] or not old.startswith("dpapi:"):
                            conn.execute("UPDATE cookie_accounts SET cookie_ciphertext=?,uid=? WHERE id=?",
                                         (old if old.startswith("dpapi:") else encrypt_cookie(cookie), uid, row["id"]))

    @staticmethod
    def _migrate_account_uid(conn: sqlite3.Connection) -> None:
        if "uid" not in {row[1] for row in conn.execute("PRAGMA table_info(cookie_accounts)")}:
            conn.execute("ALTER TABLE cookie_accounts ADD COLUMN uid TEXT NOT NULL DEFAULT ''")

    @staticmethod
    def _migrate_songs(conn: sqlite3.Connection) -> None:
        # Unversioned development databases may already contain references and candidates.
        columns = {
            "rooms": {
                "song_enabled": "INTEGER NOT NULL DEFAULT 0",
                "song_reference_recording": "INTEGER NOT NULL DEFAULT 0",
                "song_reference_start": "REAL NOT NULL DEFAULT 0",
                "song_reference_end": "REAL NOT NULL DEFAULT 0",
                "song_reference_signature": "TEXT NOT NULL DEFAULT ''",
            },
            "recordings": {"song_breaks": "TEXT NOT NULL DEFAULT '[]'"},
        }
        for table, wanted in columns.items():
            existing = {row[1] for row in conn.execute(f"PRAGMA table_info({table})")}
            for name, definition in wanted.items():
                if name not in existing:
                    conn.execute(f"ALTER TABLE {table} ADD COLUMN {name} {definition}")
        conn.execute("""CREATE TABLE IF NOT EXISTS song_candidates (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            recording_id INTEGER NOT NULL REFERENCES recordings(id) ON DELETE CASCADE,
            room_id TEXT NOT NULL,
            signature TEXT NOT NULL,
            anchor REAL NOT NULL,
            start REAL NOT NULL,
            end REAL NOT NULL,
            title TEXT NOT NULL DEFAULT '',
            reason TEXT NOT NULL DEFAULT '',
            status TEXT NOT NULL DEFAULT 'review',
            clip_id INTEGER DEFAULT NULL REFERENCES clips(id) ON DELETE SET NULL,
            UNIQUE(recording_id,room_id,signature,anchor)
        )""")

    @staticmethod
    def _migrate_ai_usage(conn: sqlite3.Connection) -> None:
        conn.execute("""CREATE TABLE IF NOT EXISTS recording_ai_usage(
            id INTEGER PRIMARY KEY, recording_id INTEGER NOT NULL REFERENCES recordings(id) ON DELETE CASCADE,
            created_at TEXT NOT NULL, provider TEXT NOT NULL, model TEXT NOT NULL,
            input_tokens INTEGER, output_tokens INTEGER, cache_read_tokens INTEGER, cache_write_tokens INTEGER)""")
        conn.execute("CREATE INDEX IF NOT EXISTS ai_usage_recording ON recording_ai_usage(recording_id)")

    def record_ai_usage(self, recording_id: int, provider: str, model: str, usage: dict) -> None:
        with self._connect() as conn:
            conn.execute("""INSERT INTO recording_ai_usage(recording_id,created_at,provider,model,input_tokens,output_tokens,cache_read_tokens,cache_write_tokens)
                VALUES (?,?,?,?,?,?,?,?)""", (recording_id, now_text(), provider, model, usage["input_tokens"], usage["output_tokens"],
                                               usage["cache_read_tokens"], usage["cache_write_tokens"]))

    @staticmethod
    def _migrate_private_reviews(conn: sqlite3.Connection) -> None:
        conn.execute("""CREATE TABLE IF NOT EXISTS private_reviews(
            clip_id INTEGER PRIMARY KEY REFERENCES clips(id), upload_id INTEGER NOT NULL REFERENCES uploads(id),
            decision TEXT NOT NULL CHECK(decision IN ('approved','rejected')), reviewed_at TEXT NOT NULL)""")

    @staticmethod
    def _migrate_upload_reviews(conn: sqlite3.Connection) -> None:
        # One clip can have different private posts on multiple accounts.
        conn.execute("""CREATE TABLE upload_reviews (
            upload_id INTEGER PRIMARY KEY REFERENCES uploads(id),
            decision TEXT NOT NULL CHECK(decision IN ('approved','rejected')), reviewed_at TEXT NOT NULL)""")
        conn.execute("""INSERT INTO upload_reviews(upload_id,decision,reviewed_at)
                        SELECT upload_id,decision,reviewed_at FROM private_reviews""")
        conn.execute("DROP TABLE private_reviews")
        conn.execute("ALTER TABLE upload_reviews RENAME TO private_reviews")

    @staticmethod
    def _migrate_upload_archive(conn: sqlite3.Connection) -> None:
        if "archived" not in {row[1] for row in conn.execute("PRAGMA table_info(uploads)")}:
            conn.execute("ALTER TABLE uploads ADD COLUMN archived INTEGER NOT NULL DEFAULT 0")

    @staticmethod
    def _migrate_library_indexes(conn: sqlite3.Connection) -> None:
        conn.execute("CREATE INDEX IF NOT EXISTS uploads_clip_id ON uploads(clip_id)")
        conn.execute("CREATE INDEX IF NOT EXISTS clips_deleted_id ON clips(deleted,id)")
        conn.execute("CREATE INDEX IF NOT EXISTS recordings_deleted_id ON recordings(deleted,id)")
        conn.execute("CREATE INDEX IF NOT EXISTS tasks_archived_status ON tasks(archived,status)")

    @staticmethod
    def _migrate_workflow_schema(conn: sqlite3.Connection) -> None:
        schema = """
            CREATE TABLE IF NOT EXISTS rooms (
                room_id TEXT PRIMARY KEY,
                name TEXT NOT NULL DEFAULT '',
                uid TEXT NOT NULL DEFAULT '',
                replay_source TEXT NOT NULL DEFAULT '',
                source_mode TEXT NOT NULL DEFAULT 'room',
                enabled INTEGER NOT NULL DEFAULT 1,
                auto_record INTEGER NOT NULL DEFAULT 1,
                auto_asr INTEGER NOT NULL DEFAULT 1,
                auto_slice INTEGER NOT NULL DEFAULT 1,
                auto_submit INTEGER NOT NULL DEFAULT 0,
                account_id INTEGER NOT NULL DEFAULT 0,
                llm_model TEXT NOT NULL DEFAULT '',
                recap_template TEXT NOT NULL DEFAULT '',
                live_status INTEGER NOT NULL DEFAULT 0,
                last_title TEXT NOT NULL DEFAULT '',
                last_checked TEXT NOT NULL DEFAULT '',
                created_at TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS recordings (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                room_id TEXT NOT NULL,
                live_id TEXT NOT NULL UNIQUE,
                title TEXT NOT NULL DEFAULT '',
                path TEXT NOT NULL,
                source_type TEXT NOT NULL DEFAULT 'live',
                source_url TEXT NOT NULL DEFAULT '',
                source_id TEXT NOT NULL DEFAULT '',
                metadata_json TEXT NOT NULL DEFAULT '{}',
                task_id INTEGER NOT NULL DEFAULT 0,
                recap_path TEXT NOT NULL DEFAULT '',
                publish_package_path TEXT NOT NULL DEFAULT '',
                status TEXT NOT NULL DEFAULT 'starting',
                started_at TEXT NOT NULL,
                ended_at TEXT NOT NULL DEFAULT '',
                duration REAL NOT NULL DEFAULT 0,
                transcript_path TEXT NOT NULL DEFAULT '',
                danmaku_path TEXT NOT NULL DEFAULT '',
                summary TEXT NOT NULL DEFAULT '',
                highlights_json TEXT NOT NULL DEFAULT '[]',
                error TEXT NOT NULL DEFAULT ''
            );
            CREATE INDEX IF NOT EXISTS recordings_room_idx ON recordings(room_id, started_at DESC);
            CREATE TABLE IF NOT EXISTS clips (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                recording_id INTEGER NOT NULL,
                title TEXT NOT NULL DEFAULT '',
                start_time REAL NOT NULL,
                end_time REAL NOT NULL,
                path TEXT NOT NULL,
                status TEXT NOT NULL DEFAULT 'pending',
                thumbnail_path TEXT NOT NULL DEFAULT '',
                task_id INTEGER NOT NULL DEFAULT 0,
                metadata_json TEXT NOT NULL DEFAULT '{}',
                review_status TEXT NOT NULL DEFAULT 'candidate',
                review_flags TEXT NOT NULL DEFAULT '[]',
                created_at TEXT NOT NULL,
                error TEXT NOT NULL DEFAULT '',
                FOREIGN KEY(recording_id) REFERENCES recordings(id) ON DELETE CASCADE
            );
            CREATE INDEX IF NOT EXISTS clips_recording_idx ON clips(recording_id, created_at DESC);
            CREATE TABLE IF NOT EXISTS uploads (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                clip_id INTEGER NOT NULL,
                title TEXT NOT NULL DEFAULT '',
                description TEXT NOT NULL DEFAULT '',
                tags TEXT NOT NULL DEFAULT '',
                tid INTEGER NOT NULL DEFAULT 17,
                account_id INTEGER NOT NULL DEFAULT 0,
                task_id INTEGER NOT NULL DEFAULT 0,
                status TEXT NOT NULL DEFAULT 'pending',
                bvid TEXT NOT NULL DEFAULT '',
                attempts INTEGER NOT NULL DEFAULT 0,
                error TEXT NOT NULL DEFAULT '',
                metadata_json TEXT NOT NULL DEFAULT '{}',
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                FOREIGN KEY(clip_id) REFERENCES clips(id) ON DELETE CASCADE
            );
            CREATE INDEX IF NOT EXISTS uploads_status_idx ON uploads(status, updated_at DESC);
            CREATE TABLE IF NOT EXISTS cookie_accounts (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                name TEXT NOT NULL UNIQUE,
                cookie_ciphertext TEXT NOT NULL DEFAULT '',
                enabled INTEGER NOT NULL DEFAULT 1,
                role TEXT NOT NULL DEFAULT 'both',
                expires_at TEXT NOT NULL DEFAULT '',
                last_checked TEXT NOT NULL DEFAULT '',
                last_status TEXT NOT NULL DEFAULT '',
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            );
            CREATE INDEX IF NOT EXISTS cookie_accounts_enabled_idx ON cookie_accounts(enabled, name);
            CREATE TABLE IF NOT EXISTS tasks (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                kind TEXT NOT NULL,
                unique_key TEXT NOT NULL,
                status TEXT NOT NULL DEFAULT 'queued',
                progress REAL NOT NULL DEFAULT 0,
                message TEXT NOT NULL DEFAULT '',
                payload_json TEXT NOT NULL DEFAULT '{}',
                result_json TEXT NOT NULL DEFAULT '{}',
                error TEXT NOT NULL DEFAULT '',
                attempts INTEGER NOT NULL DEFAULT 0,
                cancel_requested INTEGER NOT NULL DEFAULT 0,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                started_at TEXT NOT NULL DEFAULT '',
                finished_at TEXT NOT NULL DEFAULT '',
                UNIQUE(kind, unique_key)
            );
            CREATE INDEX IF NOT EXISTS tasks_status_idx ON tasks(status, updated_at DESC);
            """
        for statement in schema.split(";"):
            if statement.strip():
                conn.execute(statement)
        # Existing installations predate the workflow metadata.  Migrate
        # in place so recordings, clips, uploads, and user settings remain
        # untouched.  SQLite cannot add multiple columns in one ALTER.
        migrations: dict[str, dict[str, str]] = {
            "cookie_accounts": {"avatar_png": "BLOB NOT NULL DEFAULT X''"},
            "rooms": {
                "uid": "TEXT NOT NULL DEFAULT ''",
                "replay_source": "TEXT NOT NULL DEFAULT ''",
                "source_mode": "TEXT NOT NULL DEFAULT 'room'",
                "auto_record": "INTEGER NOT NULL DEFAULT 1",
                "auto_asr": "INTEGER NOT NULL DEFAULT 1",
                "auto_slice": "INTEGER NOT NULL DEFAULT 1",
                "auto_submit": "INTEGER NOT NULL DEFAULT 0",
                "account_id": "INTEGER NOT NULL DEFAULT 0",
                "llm_model": "TEXT NOT NULL DEFAULT ''",
                "recap_template": "TEXT NOT NULL DEFAULT ''",
            },
            "recordings": {
                "deleted": "INTEGER NOT NULL DEFAULT 0",
                "danmaku_path": "TEXT NOT NULL DEFAULT ''",
                "source_type": "TEXT NOT NULL DEFAULT 'live'",
                "source_url": "TEXT NOT NULL DEFAULT ''",
                "source_id": "TEXT NOT NULL DEFAULT ''",
                "metadata_json": "TEXT NOT NULL DEFAULT '{}'",
                "task_id": "INTEGER NOT NULL DEFAULT 0",
                "recap_path": "TEXT NOT NULL DEFAULT ''",
                "publish_package_path": "TEXT NOT NULL DEFAULT ''",
            },
            "clips": {
                "deleted": "INTEGER NOT NULL DEFAULT 0",
                "thumbnail_path": "TEXT NOT NULL DEFAULT ''",
                "task_id": "INTEGER NOT NULL DEFAULT 0",
                "metadata_json": "TEXT NOT NULL DEFAULT '{}'",
                "review_status": "TEXT NOT NULL DEFAULT 'candidate'",
                "review_flags": "TEXT NOT NULL DEFAULT '[]'",
            },
            "uploads": {
                "account_id": "INTEGER NOT NULL DEFAULT 0",
                "task_id": "INTEGER NOT NULL DEFAULT 0",
                "metadata_json": "TEXT NOT NULL DEFAULT '{}'",
            },
            "tasks": {"archived": "INTEGER NOT NULL DEFAULT 0"},
        }
        for table, wanted in migrations.items():
            columns = {str(row[1]) for row in conn.execute(f"PRAGMA table_info({table})").fetchall()}
            for column, definition in wanted.items():
                if column not in columns:
                    conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {definition}")

    @staticmethod
    def _rows(cursor: sqlite3.Cursor) -> list[dict[str, Any]]:
        return [dict(row) for row in cursor.fetchall()]

    def list_rooms(self) -> list[dict[str, Any]]:
        with self._connect() as conn:
            return self._rows(conn.execute("SELECT * FROM rooms ORDER BY room_id"))

    def add_room(self, room_id: str, name: str) -> None:
        with self._connect() as conn:
            conn.execute(
                """INSERT INTO rooms(room_id,name,created_at) VALUES(?,?,?)
                   ON CONFLICT(room_id) DO UPDATE SET name=excluded.name""",
                (room_id, name.strip() or room_id, now_text()),
            )

    def ensure_room(self, room_id: str, name: str = "") -> None:
        """Create a virtual/local room without changing an existing name."""
        with self._connect() as conn:
            conn.execute(
                """INSERT INTO rooms(room_id,name,created_at) VALUES(?,?,?)
                   ON CONFLICT(room_id) DO NOTHING""",
                (room_id, name.strip() or room_id, now_text()),
            )

    def update_room_config(self, room_id: str, **values: Any) -> None:
        allowed = {
            "name", "uid", "replay_source", "source_mode", "enabled", "auto_record",
            "auto_asr", "auto_slice", "auto_submit", "account_id", "llm_model", "recap_template", "editorial_profile",
        }
        updates = {key: value for key, value in values.items() if key in allowed}
        if updates.get("editorial_profile") and updates["editorial_profile"] not in EDITORIAL_PROFILES:
            raise ValueError("请选择有效的编辑风格。")
        if not updates:
            return
        assignments = ",".join(f"{key}=?" for key in updates)
        params = [updates[key] for key in updates]
        params.append(room_id)
        with self._connect() as conn:
            conn.execute(f"UPDATE rooms SET {assignments} WHERE room_id=?", params)

    def remove_room(self, room_id: str) -> None:
        with self._connect() as conn:
            conn.execute("DELETE FROM rooms WHERE room_id=?", (room_id,))

    def set_room_enabled(self, room_id: str, enabled: bool) -> None:
        with self._connect() as conn:
            conn.execute("UPDATE rooms SET enabled=? WHERE room_id=?", (int(enabled), room_id))

    def update_room_status(self, room_id: str, live_status: bool, title: str) -> None:
        with self._connect() as conn:
            conn.execute(
                "UPDATE rooms SET live_status=?,last_title=?,last_checked=? WHERE room_id=?",
                (int(live_status), title, now_text(), room_id),
            )

    def get_room(self, room_id: str) -> dict[str, Any] | None:
        with self._connect() as conn:
            row = conn.execute("SELECT * FROM rooms WHERE room_id=?", (room_id,)).fetchone()
            return dict(row) if row else None

    def create_recording(
        self,
        room_id: str,
        live_id: str,
        title: str,
        path: str,
        started_at: str,
        source_type: str = "live",
        source_url: str = "",
        source_id: str = "",
        metadata: dict[str, Any] | None = None,
        task_id: int = 0,
        *, media_root: Path | None = None,
    ) -> int:
        with self._connect() as conn:
            cursor = conn.execute(
                """INSERT INTO recordings(room_id,live_id,title,path,source_type,source_url,source_id,metadata_json,task_id,status,started_at)
                   VALUES(?,?,?,?,?,?,?,?,?,?,?)""",
                (room_id, live_id, title, path, source_type or "live", source_url or "", source_id or "", json.dumps(metadata or {}, ensure_ascii=False), int(task_id or 0), RecordingState.STARTING, started_at),
            )
            recording_id = int(cursor.lastrowid)
            if media_root is not None:
                folder = recording_files.allocate(media_root, {"id": recording_id, "started_at": started_at,
                                                              "room_id": room_id, "live_id": live_id})
                conn.execute("UPDATE recordings SET path=? WHERE id=?", (str(folder / "source.ts"), recording_id))
            return recording_id

    def find_recording_by_source(self, source_type: str, source_id: str) -> dict[str, Any] | None:
        if not source_id:
            return None
        with self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM recordings WHERE source_type=? AND source_id=? ORDER BY id DESC LIMIT 1",
                (source_type, source_id),
            ).fetchone()
            return dict(row) if row else None

    def update_recording_metadata(self, recording_id: int, metadata: dict[str, Any]) -> None:
        with self._connect() as conn:
            conn.execute("UPDATE recordings SET metadata_json=? WHERE id=?", (json.dumps(metadata or {}, ensure_ascii=False), recording_id))

    def set_recording_recap_path(self, recording_id: int, path: str) -> None:
        with self._connect() as conn:
            conn.execute("UPDATE recordings SET recap_path=? WHERE id=?", (str(path or ""), int(recording_id)))

    def set_recording_publish_package_path(self, recording_id: int, path: str) -> None:
        with self._connect() as conn:
            conn.execute("UPDATE recordings SET publish_package_path=? WHERE id=?", (str(path or ""), int(recording_id)))

    def set_recording_status(self, recording_id: int, status: str) -> None:
        with self._connect() as conn:
            transition(conn, RecordingState(status), "id=?", (recording_id,))

    def finish_recording(
        self,
        recording_id: int,
        status: str,
        path: str,
        ended_at: str,
        duration: float,
        error: str = "",
        *,
        active_only: bool = False,
    ) -> None:
        with self._connect() as conn:
            transition(conn, RecordingState(status),
                       "id=? AND (NOT ? OR (deleted=0 AND status IN ('starting','recording','stopping')))",
                       (recording_id, active_only), "path=?,ended_at=?,duration=?,error=?,deleted=0",
                       (path, ended_at, max(0, duration), error))

    def get_recording(self, recording_id: int) -> dict[str, Any] | None:
        with self._connect() as conn:
            row = conn.execute("SELECT * FROM recordings WHERE id=?", (recording_id,)).fetchone()
            return dict(row) if row else None

    def active_recording(self, room_id: str) -> dict[str, Any] | None:
        with self._connect() as conn:
            row = conn.execute(
                """SELECT * FROM recordings WHERE room_id=? AND status IN ('starting','recording','stopping')
                   ORDER BY id DESC LIMIT 1""",
                (room_id,),
            ).fetchone()
            return dict(row) if row else None

    def list_recordings(self, limit: int = 300, *, overview: bool = False) -> list[dict[str, Any]]:
        columns = ("id,title,status,duration,source_type,room_id,path,started_at,metadata_json,task_id,error,"
                   "transcript_path<>'' AS has_transcript,summary<>'' AS has_summary") if overview else "*"
        with self._connect() as conn:
            return self._rows(conn.execute(f"SELECT {columns} FROM recordings WHERE deleted=0 ORDER BY id DESC LIMIT ?", (limit,)))

    def update_recording_analysis(
        self,
        recording_id: int,
        transcript_path: str,
        summary: str,
        highlights: list[dict[str, Any]],
        error: str = "",
        danmaku_path: str = "",
    ) -> None:
        with self._connect() as conn:
            conn.execute(
                """UPDATE recordings SET transcript_path=?,danmaku_path=?,summary=?,highlights_json=?,error=? WHERE id=?""",
                (transcript_path, danmaku_path, summary, json.dumps(highlights, ensure_ascii=False), error, recording_id),
            )

    def set_recording_danmaku_path(self, recording_id: int, path: str) -> None:
        with self._connect() as conn:
            conn.execute("UPDATE recordings SET danmaku_path=? WHERE id=?", (path, recording_id))

    def create_clip(
        self,
        recording_id: int,
        title: str,
        start: float,
        end: float,
        path: str,
        task_id: int = 0,
        metadata: dict[str, Any] | None = None,
        review_status: str = "candidate",
        review_flags: list[str] | None = None,
    ) -> int:
        state = str(review_status or "candidate").strip().lower()
        if state not in CLIP_REVIEW_STATES:
            state = "candidate"
        with self._connect() as conn:
            cursor = conn.execute(
                """INSERT INTO clips(recording_id,title,start_time,end_time,path,status,task_id,metadata_json,review_status,review_flags,created_at)
                   VALUES(?,?,?,?,?,?,?,?,?,?,?)""",
                (recording_id, title, start, end, path, ClipState.PROCESSING, int(task_id or 0), json.dumps(metadata or {}, ensure_ascii=False), state, json.dumps(list(review_flags or []), ensure_ascii=False), now_text()),
            )
            return int(cursor.lastrowid)

    def set_clip_status(self, clip_id: int, status: str, error: str = "", thumbnail_path: str | None = None, *, task_id: int | None = None) -> None:
        with self._connect() as conn:
            transition(conn, ClipState(status), "id=?", (clip_id,),
                       "error=?, thumbnail_path=COALESCE(?,thumbnail_path),task_id=COALESCE(?,task_id)", (error, thumbnail_path, task_id))

    def set_clip_review(
        self,
        clip_id: int,
        review_status: str,
        review_flags: list[str] | None = None,
        metadata: dict[str, Any] | None = None,
    ) -> None:
        state = str(review_status or "candidate").strip().lower()
        if state not in CLIP_REVIEW_STATES:
            raise ValueError(f"未知的切片审核状态：{state}")
        assignments = ["review_status=?", "review_flags=?"]
        params: list[Any] = [state, json.dumps(list(dict.fromkeys(str(value) for value in (review_flags or []))), ensure_ascii=False)]
        if metadata is not None:
            assignments.append("metadata_json=?")
            params.append(json.dumps(metadata, ensure_ascii=False))
        params.append(int(clip_id))
        with self._connect() as conn:
            conn.execute(f"UPDATE clips SET {','.join(assignments)} WHERE id=?", params)

    def clip_review(self, clip_id: int) -> tuple[str, list[str], dict[str, Any]]:
        with self._connect() as conn:
            row = conn.execute("SELECT review_status,review_flags,metadata_json FROM clips WHERE id=?", (int(clip_id),)).fetchone()
        if not row:
            return "", [], {}
        try:
            flags = json.loads(row[1] or "[]")
        except (TypeError, json.JSONDecodeError):
            flags = []
        try:
            metadata = json.loads(row[2] or "{}")
        except (TypeError, json.JSONDecodeError):
            metadata = {}
        return str(row[0] or "candidate"), [str(value) for value in flags] if isinstance(flags, list) else [], metadata if isinstance(metadata, dict) else {}

    def get_clip(self, clip_id: int) -> dict[str, Any] | None:
        with self._connect() as conn:
            row = conn.execute(
                """SELECT clips.*, recordings.room_id, recordings.title AS recording_title,
                          recordings.path AS recording_path, recordings.source_type,
                          recordings.source_id, recordings.source_url, recordings.started_at
                   FROM clips JOIN recordings ON recordings.id=clips.recording_id WHERE clips.id=?""",
                (clip_id,),
            ).fetchone()
            return dict(row) if row else None

    def find_clip(self, recording_id: int, start: float, end: float, title: str, editor_key: str = "") -> dict[str, Any] | None:
        with self._connect() as conn:
            row = conn.execute(
                """SELECT clips.*, recordings.room_id, recordings.title AS recording_title, recordings.path AS recording_path
                   FROM clips JOIN recordings ON recordings.id=clips.recording_id
                   WHERE clips.deleted=0 AND clips.recording_id=? AND ABS(clips.start_time-?)<0.0005 AND ABS(clips.end_time-?)<0.0005 AND clips.title=?
                   AND COALESCE(CASE WHEN json_valid(clips.metadata_json) THEN json_extract(clips.metadata_json,'$.editor_key') END,'')=?
                   ORDER BY clips.id DESC LIMIT 1""",
                (int(recording_id), float(start), float(end), title, editor_key),
            ).fetchone()
            return dict(row) if row else None

    def list_clips(self, limit: int = 500) -> list[dict[str, Any]]:
        with self._connect() as conn:
            return self._rows(
                conn.execute(
                    """SELECT clips.*, recordings.room_id, recordings.title AS recording_title,
                              recordings.started_at, recordings.source_type,
                              recordings.metadata_json AS recording_metadata_json
                       FROM clips JOIN recordings ON recordings.id=clips.recording_id
                       WHERE clips.deleted=0
                       ORDER BY clips.id DESC LIMIT ?""",
                    (limit,),
                )
            )

    def create_upload(
        self,
        clip_id: int,
        title: str,
        description: str,
        tags: str,
        tid: int,
        account_id: int = 0,
        task_id: int = 0,
        metadata: dict[str, Any] | None = None,
        *, reuse_unbound: bool = False, reopen: bool = False,
    ) -> int:
        timestamp = now_text()
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            clip = conn.execute("SELECT deleted FROM clips WHERE id=?", (clip_id,)).fetchone()
            if not clip or clip["deleted"]:
                raise ValueError("切片已删除或不存在，无法投稿。")
            existing = conn.execute("SELECT id FROM uploads WHERE clip_id=? AND account_id=? ORDER BY id LIMIT 1", (clip_id, int(account_id or 0))).fetchone()
            if not existing and reuse_unbound and account_id:
                existing = conn.execute("SELECT id FROM uploads WHERE clip_id=? AND account_id=0 ORDER BY id LIMIT 1", (clip_id,)).fetchone()
            if existing:
                if reopen:
                    conn.execute("UPDATE uploads SET archived=0 WHERE id=? AND archived=1", (existing[0],))
                return int(existing[0])
            cursor = conn.execute(
                """INSERT INTO uploads(clip_id,title,description,tags,tid,account_id,task_id,status,metadata_json,created_at,updated_at)
                   VALUES(?,?,?,?,?,?,?,?,?,?,?)""",
                (clip_id, clean_publish_title(title), description, tags, tid, int(account_id or 0), int(task_id or 0), UploadState.PENDING, json.dumps(metadata or {}, ensure_ascii=False), timestamp, timestamp),
            )
            return int(cursor.lastrowid)

    def get_upload(self, upload_id: int) -> dict[str, Any] | None:
        with self._connect() as conn:
            row = conn.execute(
                """SELECT uploads.*, clips.path AS clip_path, clips.title AS clip_title,
                          clips.recording_id, clips.start_time, clips.end_time,
                          clips.review_status, clips.review_flags, clips.metadata_json AS clip_metadata,
                          clips.thumbnail_path, clips.deleted AS clip_deleted, clips.status AS clip_status,
                          tasks.status AS task_status, tasks.cancel_requested AS cancelling,
                          CASE WHEN json_valid(tasks.payload_json) THEN json_extract(tasks.payload_json, '$.auto') END AS task_auto
                   FROM uploads JOIN clips ON clips.id=uploads.clip_id
                   LEFT JOIN tasks ON tasks.id=uploads.task_id
                   WHERE uploads.id=?""",
                (upload_id,),
            ).fetchone()
            return dict(row) if row else None

    def list_uploads(self, limit: int = 500) -> list[dict[str, Any]]:
        with self._connect() as conn:
            return self._rows(
                conn.execute(
                    """SELECT uploads.*, clips.path AS clip_path, clips.title AS clip_title, tasks.status AS task_status,
                              clips.deleted AS clip_deleted, tasks.cancel_requested AS cancelling,
                          CASE WHEN tasks.status IN ('queued','retry') AND json_valid(tasks.result_json)
                            THEN json_extract(tasks.result_json, '$.not_before') END AS not_before
                       FROM uploads JOIN clips ON clips.id=uploads.clip_id
                       LEFT JOIN tasks ON tasks.id=uploads.task_id
                       WHERE uploads.archived=0 ORDER BY uploads.id DESC LIMIT ?""",
                    (limit,),
                )
            )

    # 创建任务和回填 task_id 之间也要保护已入队的稿件。
    _INACTIVE_UPLOAD = """archived=0
        AND NOT EXISTS (SELECT 1 FROM tasks t WHERE t.id=uploads.task_id
                        AND t.status IN ('queued','retry','running','waiting'))
        AND id NOT IN (SELECT CAST(json_extract(payload_json,'$.upload_id') AS INTEGER)
                       FROM tasks WHERE kind='upload' AND status IN ('queued','retry','running','waiting')
                       AND CASE WHEN json_valid(payload_json) THEN json_extract(payload_json,'$.upload_id') IS NOT NULL END)"""

    def completed_upload_ids(self) -> list[int]:
        with self._connect() as conn:
            return [r[0] for r in conn.execute("SELECT id FROM uploads WHERE status='success' AND " + self._INACTIVE_UPLOAD)]

    def archive_uploads(self, ids: list[int], *, completed_only: bool) -> list[int]:
        if (not isinstance(ids, list) or not ids or any(type(i) is not int or i <= 0 for i in ids)
                or (not completed_only and len(ids) != 1)):
            raise ValueError("投稿清理范围无效，请重新确认。")
        eligible = "status='success'" if completed_only else """(
            status IN ('success','rejected','visibility_mismatch') OR
            (status IN ('pending','error','cancelled') AND bvid='' AND
             CASE WHEN json_valid(metadata_json) THEN json_type(metadata_json,'$.submission') IS NULL END))"""
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            rows = conn.execute("UPDATE uploads SET archived=1 WHERE id IN (SELECT value FROM json_each(?)) AND "
                                + self._INACTIVE_UPLOAD + " AND " + eligible + " RETURNING id,task_id",
                                (json.dumps(ids),)).fetchall()
            if not rows and not completed_only:
                raise ValueError("稿件正在处理、等待平台回执或已移除，请刷新后重试。")
            # 不让任务抽屉的批量重试重新发出已移除的失败稿件。
            conn.executemany("""UPDATE tasks SET archived=1 WHERE id=? AND kind='upload' AND archived=0
                              AND status IN ('complete','success','error','cancelled')""",
                             [(r["task_id"],) for r in rows if r["task_id"]])
            return [r["id"] for r in rows]

    def list_receipt_uploads(self) -> list[dict[str, Any]]:
        with self._connect() as conn:
            return self._rows(conn.execute("""SELECT id,status,task_id FROM uploads
                WHERE status IN ('processing','submitting','uncertain') OR
                    (status IN ('pending','uploading','error') AND (bvid<>'' OR
                        CASE WHEN json_valid(metadata_json) THEN json_type(metadata_json,'$.submission')='object' END))
                ORDER BY id"""))

    def pipeline_outputs(self, recording_ids=None) -> list[dict[str, Any]]:
        with self._connect() as conn:
            sql = """SELECT * FROM (
                SELECT '切片' AS stage,recording_id,task_id,status,error FROM clips WHERE deleted=0
                  AND CASE WHEN json_valid(metadata_json) THEN json_extract(metadata_json,'$.source') END IS NOT 'song'
                UNION ALL SELECT '投稿',c.recording_id,u.task_id,u.status,u.error
                FROM uploads u JOIN clips c ON c.id=u.clip_id)"""
            params = ()
            if recording_ids is not None:
                sql += " WHERE recording_id IN (SELECT value FROM json_each(?))"
                params = (json.dumps(recording_ids),)
            return self._rows(conn.execute(sql + " ORDER BY task_id DESC", params))

    def update_upload(self, upload_id: int, status: str, error: str = "", bvid: str = "", attempts: int | None = None) -> None:
        with self._connect() as conn:
            transition(conn, UploadState(status), "id=?", (upload_id,),
                       "error=?,bvid=?,attempts=COALESCE(?,attempts),updated_at=?", (error, bvid, attempts, now_text()))

    def set_upload_task(self, upload_id: int, task_id: int, account_id: int | None = None) -> None:
        with self._connect() as conn:
            if account_id is None:
                conn.execute("UPDATE uploads SET task_id=?,updated_at=? WHERE id=?", (int(task_id), now_text(), int(upload_id)))
            else:
                conn.execute("UPDATE uploads SET task_id=?,account_id=?,updated_at=? WHERE id=?", (int(task_id), int(account_id), now_text(), int(upload_id)))

    def set_upload_metadata(self, upload_id: int, metadata: dict[str, Any]) -> None:
        with self._connect() as conn:
            conn.execute("UPDATE uploads SET metadata_json=?,updated_at=? WHERE id=?", (json.dumps(metadata or {}, ensure_ascii=False), now_text(), int(upload_id)))

    def save_upload_checkpoint(self, upload_id: int, metadata: dict[str, Any]) -> None:
        # The worker may issue the platform POST only after this transaction commits.
        with self._connect() as conn:
            if not transition(conn, UploadState.SUBMITTING, """id=? AND archived=0 AND status='uploading'
                              AND NOT EXISTS (SELECT 1 FROM tasks t WHERE t.id=uploads.task_id AND t.cancel_requested=1)""",
                              (upload_id,), "metadata_json=?,updated_at=?", (json.dumps(metadata, ensure_ascii=False), now_text())):
                raise TaskCancelled("投稿已取消，尚未提交稿件")

    _EDITABLE_UPLOAD = """archived=0 AND status IN ('pending','error','cancelled') AND bvid=''
        AND CASE WHEN json_valid(metadata_json) THEN json_type(metadata_json,'$.submission') IS NULL END
        AND NOT EXISTS (SELECT 1 FROM tasks t WHERE t.id=uploads.task_id AND t.status IN ('queued','retry','running','waiting'))
        AND EXISTS (SELECT 1 FROM clips c WHERE c.id=uploads.clip_id AND c.deleted=0)"""

    def bind_upload(self, upload: dict[str, Any], account_id: int, metadata: dict[str, Any]) -> None:
        """Bind before scheduling. Never silently switch a queued post to a different account."""
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            if not account_id or upload["account_id"] not in (0, account_id):
                raise ValueError("请先选择正确的投稿账号。")
            existing = conn.execute("SELECT id FROM uploads WHERE clip_id=? AND account_id=? AND id<>?",
                                    (upload["clip_id"], account_id, upload["id"])).fetchone()
            if existing:
                raise ValueError(f"该账号已有同一切片的稿件，请查看投稿 #{existing[0]}。")
            changed = conn.execute("""UPDATE uploads SET account_id=?,metadata_json=?,updated_at=?
                WHERE id=? AND archived=0 AND account_id=? AND metadata_json=? AND status=? AND task_id=?
                AND title=? AND description=? AND tags=? AND tid=?""",
                (account_id, json.dumps(metadata, ensure_ascii=False), now_text(), upload["id"], upload["account_id"],
                 upload["metadata_json"], upload["status"], upload["task_id"], upload["title"], upload["description"],
                 upload["tags"], upload["tid"]))
            if not changed.rowcount:
                raise ValueError("投稿信息已变化，请重新核对。")

    def update_upload_fields(self, upload_id: int, title: str, description: str, tags: str, tid: int) -> None:
        clean_title = clean_publish_title(title)
        with self._connect() as conn:
            changed = conn.execute(
                "UPDATE uploads SET title=?,description=?,tags=?,tid=?,updated_at=? WHERE id=? AND " + self._EDITABLE_UPLOAD,
                (clean_title, str(description or "")[:2000], str(tags or "")[:500], max(1, int(tid or DEFAULT_PUBLISH_TID)), now_text(), int(upload_id)),
            )
            if not changed.rowcount:
                raise ValueError("稿件已排队、已提交或不存在，不能修改字段")

    def increment_upload_attempt(self, upload_id: int) -> int:
        with self._connect() as conn:
            conn.execute("UPDATE uploads SET attempts=attempts+1,updated_at=? WHERE id=?", (now_text(), upload_id))
            row = conn.execute("SELECT attempts FROM uploads WHERE id=?", (upload_id,)).fetchone()
            return int(row[0]) if row else 1

    def update_upload_batch(self, ids: list[int], tags: str | None, tid: int | None) -> None:
        if not ids or any(type(i) is not int or i <= 0 for i in ids) or (tags is None and tid is None):
            raise ValueError("请选择稿件及要修改的字段")
        if tid is not None and (type(tid) is not int or tid < 1):
            raise ValueError("投稿分区必须是正整数")
        keys = json.dumps(list(dict.fromkeys(ids)))
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            changed = conn.execute("""UPDATE uploads SET tags=coalesce(?,tags),tid=coalesce(?,tid),updated_at=?
                WHERE id IN (SELECT value FROM json_each(?)) AND """ + self._EDITABLE_UPLOAD,
                (tags[:500] if tags is not None else None, tid, now_text(), keys))
            if changed.rowcount != len(set(ids)):
                raise ValueError("有稿件已提交、正在处理或不存在，本批次未修改")

    # ---- Cookie account pool -------------------------------------------------
    def upsert_cookie_account(self, name: str, cookie: str, role: str = "both", account_id: int | None = None) -> int:
        clean_name = str(name or "").strip()
        if not clean_name:
            raise ValueError("账号名称不能为空")
        role = str(role or "both").strip().lower()
        if role not in {"both", "download", "publish"}:
            role = "both"
        timestamp = now_text()
        encrypted = encrypt_cookie(cookie)
        uid = parse_cookie(cookie).get("DedeUserID", "")
        with self._connect() as conn:
            if account_id:
                conn.execute(
                    """UPDATE cookie_accounts SET name=?,cookie_ciphertext=?,uid=?,role=?,updated_at=? WHERE id=?""",
                    (clean_name, encrypted, uid, role, timestamp, int(account_id)),
                )
                return int(account_id)
            conn.execute(
                """INSERT INTO cookie_accounts(name,cookie_ciphertext,uid,role,created_at,updated_at)
                   VALUES(?,?,?,?,?,?)
                   ON CONFLICT(name) DO UPDATE SET cookie_ciphertext=excluded.cookie_ciphertext,uid=excluded.uid,role=excluded.role,updated_at=excluded.updated_at""",
                (clean_name, encrypted, uid, role, timestamp, timestamp),
            )
            row = conn.execute("SELECT id FROM cookie_accounts WHERE name=?", (clean_name,)).fetchone()
            return int(row[0])

    def save_bilibili_account(self, cookie: str, profile: dict[str, Any], avatar_png: bytes = b"", account_id: int | None = None, cancelled: Callable[[], bool] | None = None) -> int:
        uid = bilibili_login_uid(cookie)
        if str(profile.get("mid") or "") != uid or not profile.get("isLogin"):
            raise ValueError("登录账号信息不一致，请重新扫码。")
        name = str(profile.get("uname") or f"B站用户 {uid}").strip()[:100]
        timestamp = now_text()
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            accounts = self._rows(conn.execute("SELECT * FROM cookie_accounts"))
            existing = next((item for item in accounts if item["uid"] == uid), None)
            if account_id:
                target = next((item for item in accounts if item["id"] == account_id), None)
                if not target:
                    raise ValueError("原账号已移除，请重新添加账号。")
                old_uid = target["uid"]
                if (old_uid and old_uid != uid) or (existing and existing["id"] != account_id):
                    raise ValueError("扫码账号与原账号不一致，请使用原账号扫码，或通过「添加账号」登录。")
                existing = target
            used_names = {item["name"] for item in accounts if not existing or item["id"] != existing["id"]}
            if name in used_names:
                name = f"{name}（UID {uid}）"
                while name in used_names:
                    name += "·"
            encrypted = encrypt_cookie(cookie)
            # Qt 的保存发生在工作线程：等待数据库锁期间关闭的二维码不能再落库。
            if cancelled and cancelled():
                raise TaskCancelled("扫码登录已取消")
            if existing:
                conn.execute(
                    "UPDATE cookie_accounts SET name=?,cookie_ciphertext=?,uid=?,avatar_png=?,enabled=1,last_status='登录有效',last_checked=?,updated_at=? WHERE id=?",
                    (name, encrypted, uid, avatar_png or existing["avatar_png"], timestamp, timestamp, existing["id"]),
                )
                return int(existing["id"])
            cursor = conn.execute(
                "INSERT INTO cookie_accounts(name,cookie_ciphertext,uid,avatar_png,last_status,last_checked,created_at,updated_at) VALUES(?,?,?,?,'登录有效',?,?,?)",
                (name, encrypted, uid, avatar_png, timestamp, timestamp, timestamp),
            )
            return int(cursor.lastrowid)

    def account_summaries(self) -> list[dict[str, Any]]:
        with self._connect() as conn:
            return self._rows(conn.execute("SELECT id,name,role,enabled,last_status,uid,avatar_png FROM cookie_accounts ORDER BY name"))

    def list_cookie_accounts(self, include_disabled: bool = True) -> list[dict[str, Any]]:
        from app import decrypt_cookie
        query = "SELECT * FROM cookie_accounts"
        if not include_disabled:
            query += " WHERE enabled=1"
        query += " ORDER BY name"
        with self._connect() as conn:
            rows = self._rows(conn.execute(query))
        for row in rows:
            row["cookie"] = decrypt_cookie(str(row.get("cookie_ciphertext") or ""))
            row.pop("cookie_ciphertext", None)
        return rows

    def get_cookie_account(self, account_id: int) -> dict[str, Any] | None:
        from app import decrypt_cookie
        with self._connect() as conn:
            row = conn.execute("SELECT * FROM cookie_accounts WHERE id=?", (int(account_id),)).fetchone()
        if not row:
            return None
        result = dict(row)
        result["cookie"] = decrypt_cookie(str(result.get("cookie_ciphertext") or ""))
        result.pop("cookie_ciphertext", None)
        return result

    def set_cookie_account_status(self, account_id: int, enabled: bool, status: str = "") -> None:
        with self._connect() as conn:
            conn.execute("UPDATE cookie_accounts SET enabled=?,last_status=?,last_checked=?,updated_at=? WHERE id=?", (int(enabled), status[:200], now_text(), now_text(), int(account_id)))

    def remove_cookie_account(self, account_id: int) -> None:
        with self._connect() as conn:
            conn.execute("DELETE FROM cookie_accounts WHERE id=?", (int(account_id),))

    def cookie_for_account(self, account_id: int, role: str = "both") -> str:
        if not account_id:
            return ""
        account = self.get_cookie_account(int(account_id))
        if not account or not account.get("enabled"):
            return ""
        account_role = str(account.get("role") or "both").lower()
        if role not in {"both", account_role} and account_role != "both":
            return ""
        return str(account.get("cookie") or "")

    # ---- Persistent task state machine --------------------------------------
    def create_task(self, kind: str, unique_key: str, payload: dict[str, Any] | None = None, force: bool = False) -> tuple[int, bool]:
        clean_kind = str(kind or "generic").strip() or "generic"
        clean_key = str(unique_key or uuid.uuid4().hex).strip()
        timestamp = now_text()
        encoded = json.dumps(payload or {}, ensure_ascii=False)
        with self._connect() as conn:
            # Serialize task creation with recording deletion so neither can pass a stale check.
            conn.execute("BEGIN IMMEDIATE")
            if clean_kind == "upload" and (payload or {}).get("upload_id"):
                clip = conn.execute("SELECT clips.deleted,uploads.archived FROM uploads JOIN clips ON clips.id=uploads.clip_id WHERE uploads.id=?", (int(payload["upload_id"]),)).fetchone()
                if clip and clip["archived"]:
                    raise ValueError("稿件已移出投稿队列，请先从切片成品重新加入。")
                if clip and clip["deleted"]:
                    raise ValueError("切片已删除，无法重新投稿。")
            if clean_kind in {"analysis", "clip", "song_scan", "song_render", "recover"} and (payload or {}).get("recording_id"):
                record = conn.execute("SELECT deleted FROM recordings WHERE id=?", (int(payload["recording_id"]),)).fetchone()
                if record and record["deleted"]:
                    raise ValueError("录播已删除，请重新下载或导入后再处理。")
            row = conn.execute(
                """SELECT id, status, CASE WHEN kind='upload' AND json_valid(payload_json)
                          THEN json_extract(payload_json, '$.auto') END AS previous_auto
                   FROM tasks WHERE kind=? AND unique_key=?""", (clean_kind, clean_key),
            ).fetchone()
            if (clean_kind == "song_render" and payload and payload.get("candidate_id")
                    and (not row or row["status"] in {"error", "cancelled"} or force and row["status"] == "complete")
                    and not conn.execute("""UPDATE song_candidates SET title=?,start=?,end=?
                        WHERE id=? AND recording_id=? AND (status='review' OR (status='complete' AND clip_id=?
                        AND EXISTS(SELECT 1 FROM clips c WHERE c.id=song_candidates.clip_id AND c.deleted=1)))""",
                        (payload["title"], payload["start"], payload["end"], payload["candidate_id"],
                         payload["recording_id"], payload.get("replace_clip_id"))).rowcount):
                raise ValueError("该歌切已处理或正在生成，请刷新候选列表。")
            if row:
                task_id = int(row["id"])
                status = str(row["status"] or "")
                if status in {"running", "queued", "retry"} or (status == "cancelled" and clean_kind == "clip" and (payload or {}).get("auto") and not force):
                    return task_id, False
                if force or status in {"error", "cancelled"}:
                    # Older automatic posts may carry their origin only in this task payload.
                    if row["previous_auto"]:
                        encoded = json.dumps({**(payload or {}), "auto": True}, ensure_ascii=False)
                    transition(conn, TaskState.QUEUED, "id=?", (task_id,),
                               "archived=0,progress=0,message='',payload_json=?,result_json='{}',error='',"
                               "cancel_requested=0,updated_at=?,started_at='',finished_at=''", (encoded, timestamp))
                    return task_id, True
                return task_id, False
            try:
                cursor = conn.execute(
                    """INSERT INTO tasks(kind,unique_key,payload_json,created_at,updated_at) VALUES(?,?,?,?,?)""",
                    (clean_kind, clean_key, encoded, timestamp, timestamp),
                )
                return int(cursor.lastrowid), True
            except sqlite3.IntegrityError:
                # Another worker won the idempotency race; return its row.
                row = conn.execute("SELECT id FROM tasks WHERE kind=? AND unique_key=?", (clean_kind, clean_key)).fetchone()
                if row:
                    return int(row[0]), False
                raise

    def get_task(self, task_id: int) -> dict[str, Any] | None:
        with self._connect() as conn:
            row = conn.execute("SELECT * FROM tasks WHERE id=?", (int(task_id),)).fetchone()
            return dict(row) if row else None

    def list_tasks(self, limit: int = 500, statuses: Iterable[str] | None = None) -> list[dict[str, Any]]:
        with self._connect() as conn:
            if statuses:
                values = [str(item) for item in statuses]
                placeholders = ",".join("?" for _ in values)
                return self._rows(conn.execute(f"SELECT * FROM tasks WHERE archived=0 AND status IN ({placeholders}) ORDER BY updated_at DESC,id DESC LIMIT ?", (*values, int(limit))))
            return self._rows(conn.execute("SELECT * FROM tasks WHERE archived=0 ORDER BY CASE WHEN status IN ('running','queued','waiting','retry') THEN 0 ELSE 1 END,updated_at DESC,id DESC LIMIT ?", (int(limit),)))

    def claim_task(self, task_id: int) -> bool:
        with self._connect() as conn:
            return bool(transition(conn, TaskState.RUNNING, "id=? AND status IN ('queued','retry') AND cancel_requested=0",
                                   (task_id,), "archived=0,attempts=attempts+1,started_at=?,updated_at=?",
                                   (now_text(), now_text())))

    def update_task(self, task_id: int, status: str | None = None, progress: float | None = None, message: str | None = None, result: dict[str, Any] | None = None, error: str | None = None) -> None:
        assignments: list[str] = []
        params: list[Any] = []
        if status is not None and status not in {"complete", "success", "error", "cancelled"}:
            assignments.append("archived=0")
        if progress is not None:
            try:
                value = max(0.0, min(100.0, float(progress)))
            except (TypeError, ValueError):
                value = 0.0
            assignments.append("progress=?")
            params.append(value)
        if message is not None:
            assignments.append("message=?")
            params.append(str(message)[:1000])
        if result is not None:
            assignments.append("result_json=?")
            params.append(json.dumps(result, ensure_ascii=False))
        if error is not None:
            assignments.append("error=?")
            params.append(str(error)[:2000])
        if status in {"complete", "success", "error", "cancelled"}:
            assignments.append("finished_at=?")
            params.append(now_text())
        if not assignments:
            return
        assignments.append("updated_at=?")
        params.append(now_text())
        with self._connect() as conn:
            if status is None:
                conn.execute(f"UPDATE tasks SET {','.join(assignments)} WHERE id=?", (*params, task_id))
            else:
                transition(conn, TaskState(status), "id=?", (task_id,), ",".join(assignments), tuple(params))

    def complete_task_if_active(self, task_id: int, message: str, result: dict, *,
                                conn: sqlite3.Connection | None = None) -> bool:
        """Commit completion before dispatching any downstream work; cancellation wins until this point."""
        stamp = now_text()
        with (nullcontext(conn) if conn is not None else self._connect()) as connection:
            return bool(transition(connection, TaskState.COMPLETE, "id=? AND status='running' AND cancel_requested=0",
                                   (task_id,), "progress=100,message=?,result_json=?,finished_at=?,updated_at=?",
                                   (message, json.dumps(result, ensure_ascii=False), stamp, stamp)))

    def request_task_cancel(self, task_id: int) -> None:
        with self._connect() as conn:
            stamp = now_text()
            if not transition(conn, TaskState.CANCELLED, "id=? AND status IN ('queued','retry')", (task_id,),
                              "cancel_requested=1,updated_at=?,finished_at=?", (stamp, stamp)):
                conn.execute("UPDATE tasks SET cancel_requested=1,updated_at=? WHERE id=? AND status='running'", (stamp, task_id))

    def task_cancel_requested(self, task_id: int) -> bool:
        with self._connect() as conn:
            row = conn.execute("SELECT cancel_requested FROM tasks WHERE id=?", (int(task_id),)).fetchone()
            return bool(row and row[0])

    def clear_finished_tasks(self, task_ids: list[int], *, songs: bool | None = None) -> int:
        """Hide confirmed terminal rows without losing idempotency or receipt checkpoints."""
        if not isinstance(task_ids, list) or any(type(item) is not int or item <= 0 for item in task_ids):
            raise ValueError("任务清理范围无效，请重新打开确认窗口。")
        scope = "" if songs is None else (" AND kind IN " if songs else " AND kind NOT IN ") + "(SELECT value FROM json_each(?))"
        params = () if songs is None else (json.dumps(SONG_TASK_KINDS),)
        with self._connect() as conn:
            cursor = conn.execute(
                """UPDATE tasks SET archived=1 WHERE id IN (SELECT value FROM json_each(?)) AND archived=0
                   AND status IN ('complete','success','error','cancelled')""" + scope,
                (json.dumps(task_ids), *params),
            )
            return cursor.rowcount

    def cleanup_tasks(self, keep_days: int = 30) -> int:
        """Archive old terminal tasks without discarding retry keys or receipts."""
        days = max(1, min(3650, int(keep_days)))
        with self._connect() as conn:
            cursor = conn.execute(
                """UPDATE tasks SET archived=1 WHERE archived=0 AND status IN ('complete','success','error','cancelled')
                   AND julianday(updated_at) < julianday('now', ?)""",
                (f"-{days} days",),
            )
            return int(cursor.rowcount)

    def requeue_running_tasks(self) -> list[dict[str, Any]]:
        with self._connect() as conn:
            stamp = now_text()
            conn.execute("BEGIN IMMEDIATE")
            # A request may already have reached the platform. Resume receipt lookup only.
            conn.execute("""UPDATE tasks SET cancel_requested=0 WHERE kind='upload' AND status='running'
                AND cancel_requested=1 AND EXISTS(SELECT 1 FROM uploads u WHERE u.task_id=tasks.id
                AND (u.status IN ('processing','submitting','uncertain') OR u.bvid<>''
                     OR CASE WHEN json_valid(u.metadata_json) THEN json_extract(u.metadata_json,'$.submission') IS NOT NULL END))""")
            transition(conn, UploadState.PENDING, """status='uploading' AND task_id IN
                       (SELECT id FROM tasks WHERE kind='upload' AND status='running' AND cancel_requested=1)""", ())
            transition(conn, ClipState.ERROR, """status='processing' AND task_id IN
                       (SELECT id FROM tasks WHERE kind='clip' AND status='running' AND cancel_requested=1)""", (),
                       "error='生成已取消'")
            transition(conn, TaskState.CANCELLED, "status='running' AND cancel_requested=1", (),
                       "finished_at=?,message='上次退出前已取消',updated_at=?", (stamp, stamp))
            conn.execute("""UPDATE song_candidates SET status='review' WHERE status='rendering' AND NOT EXISTS
                (SELECT 1 FROM tasks WHERE kind='song_render' AND unique_key=CAST(song_candidates.id AS TEXT)
                 AND status IN ('queued','retry','running'))""")
            transition(conn, TaskState.QUEUED, "status='running' AND cancel_requested=0", (),
                       "archived=0,message='程序重启后恢复',updated_at=?", (now_text(),))
            return self._rows(conn.execute("SELECT * FROM tasks WHERE status IN ('queued','retry') AND cancel_requested=0 ORDER BY id"))

    def stats(self) -> dict[str, int]:
        with self._connect() as conn:
            return {
                "rooms": int(conn.execute("SELECT COUNT(*) FROM rooms").fetchone()[0]),
                "recordings": int(conn.execute("SELECT COUNT(*) FROM recordings WHERE deleted=0").fetchone()[0]),
                "clips": int(conn.execute("SELECT COUNT(*) FROM clips WHERE deleted=0").fetchone()[0]),
                "uploads": int(conn.execute("SELECT COUNT(*) FROM uploads WHERE archived=0").fetchone()[0]),
                "tasks": int(conn.execute("SELECT COUNT(*) FROM tasks WHERE archived=0").fetchone()[0]),
            }

    def export_configuration(self) -> dict[str, Any]:
        """Export non-secret operational data for backup/migration."""
        return {
            "version": 1,
            "exported_at": now_text(),
            "rooms": self.list_rooms(),
            "glossary": {"global": self.glossary.export_json(""), "channels": [{**channel, "glossary": self.glossary.export_json(channel["channel_id"]), "candidates": self.glossary.candidates(channel["channel_id"], "all")} for channel in self.glossary.channels()]},
            "cookie_accounts": [
                {key: value for key, value in account.items() if key not in {"cookie", "avatar_png"}}
                for account in self.list_cookie_accounts()
            ],
        }
