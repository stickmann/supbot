import time
import aiosqlite

SCHEMA = """
CREATE TABLE IF NOT EXISTS tickets (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id     INTEGER NOT NULL,
    user_name   TEXT,
    thread_id   INTEGER,
    status      TEXT NOT NULL DEFAULT 'open',   -- open | in_work | closed
    assignee    TEXT,
    card_msg_id INTEGER,
    rating      INTEGER,
    created_at  INTEGER NOT NULL,
    closed_at   INTEGER
);
CREATE INDEX IF NOT EXISTS idx_tickets_user ON tickets(user_id, status);
CREATE INDEX IF NOT EXISTS idx_tickets_thread ON tickets(thread_id);

CREATE TABLE IF NOT EXISTS banned (
    user_id INTEGER PRIMARY KEY
);
"""


class DB:
    def __init__(self, path: str):
        self.path = path
        self.conn: aiosqlite.Connection | None = None

    async def connect(self):
        self.conn = await aiosqlite.connect(self.path)
        self.conn.row_factory = aiosqlite.Row
        await self.conn.executescript(SCHEMA)
        await self.conn.commit()

    async def close(self):
        if self.conn:
            await self.conn.close()

    async def get_active_ticket(self, user_id: int):
        cur = await self.conn.execute(
            "SELECT * FROM tickets WHERE user_id=? AND status!='closed' ORDER BY id DESC LIMIT 1",
            (user_id,),
        )
        return await cur.fetchone()

    async def get_by_thread(self, thread_id: int):
        cur = await self.conn.execute(
            "SELECT * FROM tickets WHERE thread_id=? ORDER BY id DESC LIMIT 1", (thread_id,)
        )
        return await cur.fetchone()

    async def get(self, ticket_id: int):
        cur = await self.conn.execute("SELECT * FROM tickets WHERE id=?", (ticket_id,))
        return await cur.fetchone()

    async def create_ticket(self, user_id: int, user_name: str) -> int:
        cur = await self.conn.execute(
            "INSERT INTO tickets(user_id, user_name, created_at) VALUES (?,?,?)",
            (user_id, user_name, int(time.time())),
        )
        await self.conn.commit()
        return cur.lastrowid

    async def update(self, ticket_id: int, **fields):
        if not fields:
            return
        keys = ", ".join(f"{k}=?" for k in fields)
        await self.conn.execute(
            f"UPDATE tickets SET {keys} WHERE id=?", (*fields.values(), ticket_id)
        )
        await self.conn.commit()

    async def delete(self, ticket_id: int):
        await self.conn.execute("DELETE FROM tickets WHERE id=?", (ticket_id,))
        await self.conn.commit()

    async def stats(self):
        cur = await self.conn.execute(
            "SELECT status, COUNT(*) c FROM tickets GROUP BY status"
        )
        by_status = {r["status"]: r["c"] for r in await cur.fetchall()}
        cur = await self.conn.execute(
            "SELECT AVG(rating) a, COUNT(rating) n FROM tickets WHERE rating IS NOT NULL"
        )
        r = await cur.fetchone()
        return by_status, r["a"], r["n"]

    async def is_banned(self, user_id: int) -> bool:
        cur = await self.conn.execute("SELECT 1 FROM banned WHERE user_id=?", (user_id,))
        return await cur.fetchone() is not None

    async def set_banned(self, user_id: int, banned: bool):
        if banned:
            await self.conn.execute("INSERT OR IGNORE INTO banned VALUES (?)", (user_id,))
        else:
            await self.conn.execute("DELETE FROM banned WHERE user_id=?", (user_id,))
        await self.conn.commit()
