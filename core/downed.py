"""按机器人、群和玩家保存游戏禁言的绝对到期时间。"""

import sqlite3
from collections.abc import Awaitable, Callable, Iterator
from contextlib import closing, contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from time import time
from typing import NamedTuple


class PlayerKey(NamedTuple):
    platform_id: str
    group_id: str
    member_id: str
    appid: str
    sandbox: bool


@dataclass(frozen=True)
class MuteWindow:
    seconds: int
    expires_at: datetime

    @classmethod
    def start(cls, seconds: int, *, whole_seconds: bool) -> "MuteWindow":
        now = time()
        deadline = (int(now) if whole_seconds else now) + seconds
        return cls(seconds, datetime.fromtimestamp(deadline, UTC))


MuteWriter = Callable[[MuteWindow], Awaitable[str | None]]
_KEY = "(platform_id, group_id, member_id, appid, sandbox) = (?, ?, ?, ?, ?)"


class DownedPlayers:
    def __init__(self, path: Path):
        self.path = path
        self._pending: set[PlayerKey] = set()
        with self._connect() as db:
            db.execute("""CREATE TABLE IF NOT EXISTS downed_players (
                platform_id TEXT NOT NULL, group_id TEXT NOT NULL, member_id TEXT NOT NULL,
                appid TEXT NOT NULL, sandbox INTEGER NOT NULL, expires_at REAL NOT NULL,
                PRIMARY KEY (platform_id, group_id, member_id, appid, sandbox))""")
            self._prune(db)

    def _connect(self):
        return closing(sqlite3.connect(self.path, isolation_level=None))

    @staticmethod
    def _prune(db: sqlite3.Connection) -> None:
        db.execute("DELETE FROM downed_players WHERE expires_at <= ?", (time(),))

    def is_downed(self, player: PlayerKey) -> bool:
        if player in self._pending:
            return True
        with self._connect() as db:
            row = db.execute(
                f"SELECT 1 FROM downed_players WHERE {_KEY} AND expires_at > ?",
                (*player, time()),
            ).fetchone()
            return row is not None

    @contextmanager
    def reserve(self, player: PlayerKey) -> Iterator[bool]:
        """在结算完成或任务取消前，阻止同一玩家重复操作。"""
        if self.is_downed(player):
            yield False
            return
        self._pending.add(player)
        try:
            yield True
        finally:
            self._pending.remove(player)

    def record(self, player: PlayerKey, expires_at: datetime) -> bool:
        """写出前落盘，使丢回执、任务取消和插件重载共用原定期限。"""
        with self._connect() as db:
            self._prune(db)
            cursor = db.execute(
                "INSERT INTO downed_players VALUES (?, ?, ?, ?, ?, ?) ON CONFLICT DO NOTHING",
                (*player, expires_at.timestamp()),
            )
            return cursor.rowcount == 1

    def release(self, player: PlayerKey, expires_at: datetime) -> None:
        with self._connect() as db:
            db.execute(
                f"DELETE FROM downed_players WHERE {_KEY} AND expires_at = ?",
                (*player, expires_at.timestamp()),
            )
