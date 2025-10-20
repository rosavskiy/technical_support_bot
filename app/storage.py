import aiosqlite
import asyncio
from dataclasses import dataclass
from typing import Optional

from app.config import config

# Sentinel для различения "не менять" и "явно установить NULL"
_MISSING = object()

INIT_SQL = """
PRAGMA journal_mode = WAL;
CREATE TABLE IF NOT EXISTS tokens (
    token TEXT PRIMARY KEY,
    reserved_agent_id INTEGER,
    created_at INTEGER NOT NULL,
    used INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS sessions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    token TEXT NOT NULL,
    client_user_id INTEGER NOT NULL,
    agent_user_id INTEGER,
    created_at INTEGER NOT NULL,
    closed_at INTEGER,
    FOREIGN KEY(token) REFERENCES tokens(token)
);

CREATE INDEX IF NOT EXISTS idx_sessions_active ON sessions(closed_at);

CREATE TABLE IF NOT EXISTS messages (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    session_id INTEGER NOT NULL,
    sender_role TEXT NOT NULL, -- 'client' | 'agent'
    tg_message_id INTEGER NOT NULL,
    content_type TEXT NOT NULL,
    text TEXT,
    file_id TEXT,
    created_at INTEGER NOT NULL,
    FOREIGN KEY(session_id) REFERENCES sessions(id)
);

CREATE TABLE IF NOT EXISTS agent_active (
    agent_user_id INTEGER PRIMARY KEY,
    session_id INTEGER,
    updated_at INTEGER NOT NULL,
    FOREIGN KEY(session_id) REFERENCES sessions(id)
);

CREATE TABLE IF NOT EXISTS session_meta (
    session_id INTEGER PRIMARY KEY,
    tg_username TEXT,
    tg_name TEXT,
    contact_name TEXT,
    contact_info TEXT,
    onboarding_stage TEXT, -- expect_name | expect_contact | NULL (done)
    created_at INTEGER NOT NULL,
    updated_at INTEGER NOT NULL,
    FOREIGN KEY(session_id) REFERENCES sessions(id)
);
"""

@dataclass
class Session:
    id: int
    token: str
    client_user_id: int
    agent_user_id: Optional[int]
    created_at: int
    closed_at: Optional[int]

class Storage:
    def __init__(self, db_path: str):
        self.db_path = db_path
        self._lock = asyncio.Lock()

    async def init(self):
        async with aiosqlite.connect(self.db_path) as db:
            await db.executescript(INIT_SQL)
            await db.commit()

    async def add_token(self, token: str, reserved_agent_id: int):
        async with self._lock:
            async with aiosqlite.connect(self.db_path) as db:
                await db.execute(
                    "INSERT OR IGNORE INTO tokens(token, reserved_agent_id, created_at, used) VALUES(?, ?, strftime('%s','now'), 0)",
                    (token, reserved_agent_id),
                )
                await db.commit()

    async def mark_token_used(self, token: str):
        async with self._lock:
            async with aiosqlite.connect(self.db_path) as db:
                await db.execute("UPDATE tokens SET used=1 WHERE token=?", (token,))
                await db.commit()

    async def is_token_valid(self, token: str, for_agent_id: Optional[int] = None) -> bool:
        async with aiosqlite.connect(self.db_path) as db:
            async with db.execute("SELECT used, reserved_agent_id FROM tokens WHERE token=?", (token,)) as cur:
                row = await cur.fetchone()
                if not row:
                    return False
                used, reserved_agent_id = row
                if used != 0:
                    return False
                if for_agent_id is not None and reserved_agent_id is not None and reserved_agent_id != for_agent_id:
                    return False
                return True

    async def get_token_reserved_agent(self, token: str) -> Optional[int]:
        async with aiosqlite.connect(self.db_path) as db:
            async with db.execute("SELECT reserved_agent_id FROM tokens WHERE token=?", (token,)) as cur:
                row = await cur.fetchone()
                if not row:
                    return None
                return row[0]

    async def get_unused_token_by_agent(self, agent_user_id: int) -> Optional[str]:
        async with aiosqlite.connect(self.db_path) as db:
            async with db.execute(
                "SELECT token FROM tokens WHERE reserved_agent_id=? AND used=0 ORDER BY created_at DESC LIMIT 1",
                (agent_user_id,),
            ) as cur:
                row = await cur.fetchone()
                if not row:
                    return None
                return row[0]

    async def create_session(self, token: str, client_user_id: int) -> int:
        async with self._lock:
            async with aiosqlite.connect(self.db_path) as db:
                await db.execute(
                    "INSERT INTO sessions(token, client_user_id, created_at) VALUES(?, ?, strftime('%s','now'))",
                    (token, client_user_id),
                )
                await db.execute("UPDATE tokens SET used=1 WHERE token=?", (token,))
                await db.commit()
                async with db.execute("SELECT last_insert_rowid()") as cur:
                    (sid,) = await cur.fetchone()
                    return int(sid)

    async def attach_agent(self, session_id: int, agent_user_id: int):
        async with self._lock:
            async with aiosqlite.connect(self.db_path) as db:
                await db.execute("UPDATE sessions SET agent_user_id=? WHERE id=?", (agent_user_id, session_id))
                await db.commit()

    async def close_session(self, session_id: int):
        async with self._lock:
            async with aiosqlite.connect(self.db_path) as db:
                await db.execute("UPDATE sessions SET closed_at=strftime('%s','now') WHERE id=?", (session_id,))
                await db.commit()

    async def get_active_session_by_client(self, client_user_id: int) -> Optional[Session]:
        async with aiosqlite.connect(self.db_path) as db:
            async with db.execute(
                "SELECT id, token, client_user_id, agent_user_id, created_at, closed_at FROM sessions WHERE client_user_id=? AND closed_at IS NULL ORDER BY id DESC LIMIT 1",
                (client_user_id,),
            ) as cur:
                row = await cur.fetchone()
                if not row:
                    return None
                return Session(*row)

    async def get_active_session_by_agent(self, agent_user_id: int) -> Optional[Session]:
        async with aiosqlite.connect(self.db_path) as db:
            async with db.execute(
                "SELECT id, token, client_user_id, agent_user_id, created_at, closed_at FROM sessions WHERE agent_user_id=? AND closed_at IS NULL ORDER BY id DESC LIMIT 1",
                (agent_user_id,),
            ) as cur:
                row = await cur.fetchone()
                if not row:
                    return None
                return Session(*row)

    async def get_session_by_id(self, session_id: int) -> Optional[Session]:
        async with aiosqlite.connect(self.db_path) as db:
            async with db.execute(
                "SELECT id, token, client_user_id, agent_user_id, created_at, closed_at FROM sessions WHERE id=?",
                (session_id,),
            ) as cur:
                row = await cur.fetchone()
                if not row:
                    return None
                return Session(*row)

    async def get_active_sessions_by_agent(self, agent_user_id: int) -> list[Session]:
        async with aiosqlite.connect(self.db_path) as db:
            async with db.execute(
                "SELECT id, token, client_user_id, agent_user_id, created_at, closed_at FROM sessions WHERE agent_user_id=? AND closed_at IS NULL ORDER BY id DESC",
                (agent_user_id,),
            ) as cur:
                rows = await cur.fetchall()
                return [Session(*r) for r in rows]

    async def set_active_session_for_agent(self, agent_user_id: int, session_id: int):
        async with self._lock:
            async with aiosqlite.connect(self.db_path) as db:
                await db.execute(
                    "INSERT INTO agent_active(agent_user_id, session_id, updated_at) VALUES(?, ?, strftime('%s','now'))\n                     ON CONFLICT(agent_user_id) DO UPDATE SET session_id=excluded.session_id, updated_at=excluded.updated_at",
                    (agent_user_id, session_id),
                )
                await db.commit()

    async def get_active_selected_session_for_agent(self, agent_user_id: int) -> Optional[Session]:
        async with aiosqlite.connect(self.db_path) as db:
            async with db.execute(
                "SELECT s.id, s.token, s.client_user_id, s.agent_user_id, s.created_at, s.closed_at\n                 FROM agent_active a JOIN sessions s ON a.session_id = s.id\n                 WHERE a.agent_user_id=? AND s.closed_at IS NULL",
                (agent_user_id,),
            ) as cur:
                row = await cur.fetchone()
                if not row:
                    return None
                return Session(*row)

    async def save_message(self, session_id: int, sender_role: str, tg_message_id: int, content_type: str, text: Optional[str], file_id: Optional[str]):
        async with self._lock:
            async with aiosqlite.connect(self.db_path) as db:
                await db.execute(
                    "INSERT INTO messages(session_id, sender_role, tg_message_id, content_type, text, file_id, created_at) VALUES(?, ?, ?, ?, ?, ?, strftime('%s','now'))",
                    (session_id, sender_role, tg_message_id, content_type, text, file_id),
                )
                await db.commit()

    async def export_session_messages(self, session_id: int) -> list[dict]:
        async with aiosqlite.connect(self.db_path) as db:
            async with db.execute(
                "SELECT id, sender_role, tg_message_id, content_type, text, file_id, created_at FROM messages WHERE session_id=? ORDER BY id",
                (session_id,),
            ) as cur:
                rows = await cur.fetchall()
                result = []
                for r in rows:
                    result.append({
                        "id": r[0],
                        "sender": r[1],
                        "tg_message_id": r[2],
                        "content_type": r[3],
                        "text": r[4],
                        "file_id": r[5],
                        "created_at": r[6],
                    })
                return result

    async def get_session_messages(self, session_id: int, limit: int = 50, offset: int = 0) -> list[dict]:
        # Возвращает сообщения по убыванию id (последние), пачкой; вызывающий может развернуть порядок
        async with aiosqlite.connect(self.db_path) as db:
            async with db.execute(
                "SELECT id, sender_role, tg_message_id, content_type, text, file_id, created_at\n                 FROM messages WHERE session_id=? ORDER BY id DESC LIMIT ? OFFSET ?",
                (session_id, limit, offset),
            ) as cur:
                rows = await cur.fetchall()
                result = []
                for r in rows:
                    result.append({
                        "id": r[0],
                        "sender": r[1],
                        "tg_message_id": r[2],
                        "content_type": r[3],
                        "text": r[4],
                        "file_id": r[5],
                        "created_at": r[6],
                    })
                return result

    async def upsert_session_meta(
        self,
        session_id: int,
        tg_username: Optional[str] = None,
        tg_name: Optional[str] = None,
        contact_name: Optional[str] = None,
        contact_info: Optional[str] = None,
        onboarding_stage = _MISSING,  # str | None | _MISSING
    ):
        async with self._lock:
            async with aiosqlite.connect(self.db_path) as db:
                # Прочитаем текущее
                async with db.execute("SELECT tg_username, tg_name, contact_name, contact_info, onboarding_stage FROM session_meta WHERE session_id=?", (session_id,)) as cur:
                    row = await cur.fetchone()
                if row is None:
                    await db.execute(
                        "INSERT INTO session_meta(session_id, tg_username, tg_name, contact_name, contact_info, onboarding_stage, created_at, updated_at)\n                         VALUES(?, ?, ?, ?, ?, ?, strftime('%s','now'), strftime('%s','now'))",
                        (session_id, tg_username, tg_name, contact_name, contact_info, onboarding_stage),
                    )
                else:
                    cur_tg_username, cur_tg_name, cur_contact_name, cur_contact_info, cur_stage = row
                    new_tg_username = tg_username if tg_username is not None else cur_tg_username
                    new_tg_name = tg_name if tg_name is not None else cur_tg_name
                    new_contact_name = contact_name if contact_name is not None else cur_contact_name
                    new_contact_info = contact_info if contact_info is not None else cur_contact_info
                    # Если onboarding_stage не передан (_MISSING) — оставляем как есть;
                    # если передан None — явно сбрасываем в NULL; если строка — записываем строку
                    new_stage = cur_stage if onboarding_stage is _MISSING else onboarding_stage
                    await db.execute(
                        "UPDATE session_meta SET tg_username=?, tg_name=?, contact_name=?, contact_info=?, onboarding_stage=?, updated_at=strftime('%s','now') WHERE session_id=?",
                        (new_tg_username, new_tg_name, new_contact_name, new_contact_info, new_stage, session_id),
                    )
                await db.commit()

    async def get_session_meta(self, session_id: int) -> Optional[dict]:
        async with aiosqlite.connect(self.db_path) as db:
            async with db.execute(
                "SELECT tg_username, tg_name, contact_name, contact_info, onboarding_stage, created_at, updated_at FROM session_meta WHERE session_id=?",
                (session_id,),
            ) as cur:
                row = await cur.fetchone()
                if not row:
                    return None
                return {
                    "tg_username": row[0],
                    "tg_name": row[1],
                    "contact_name": row[2],
                    "contact_info": row[3],
                    "onboarding_stage": row[4],
                    "created_at": row[5],
                    "updated_at": row[6],
                }

storage = Storage(config.database_path)
