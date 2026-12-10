"""SQLite-backed local accounts and profiles.

One table for credentials, one for profile documents (JSON validated by `UserProfile` on every read and
write). Single-user-machine app: no sessions or tokens are stored here; the UI keeps the logged-in user
in its own session state.
"""

from __future__ import annotations

import re
import sqlite3
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path

from cartroute.accounts.profile import UserProfile
from cartroute.accounts.security import DEFAULT_ITERATIONS, hash_password, verify_password

USERNAME = re.compile(r"^[a-z0-9][a-z0-9_.-]{2,31}$")
MIN_PASSWORD_LEN = 8


class AccountError(ValueError):
    pass


class AccountStore:
    def __init__(self, db_path: Path, hash_iterations: int = DEFAULT_ITERATIONS) -> None:
        self.db_path = db_path
        self.hash_iterations = hash_iterations
        db_path.parent.mkdir(parents=True, exist_ok=True)
        with self._conn() as c:
            c.executescript(
                """
                CREATE TABLE IF NOT EXISTS users (
                    user_id TEXT PRIMARY KEY,
                    username TEXT NOT NULL UNIQUE,
                    password_hash TEXT NOT NULL,
                    created_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS profiles (
                    user_id TEXT PRIMARY KEY REFERENCES users(user_id) ON DELETE CASCADE,
                    doc TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS chat_messages (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    user_id TEXT NOT NULL REFERENCES users(user_id) ON DELETE CASCADE,
                    thread TEXT NOT NULL,
                    role TEXT NOT NULL CHECK (role IN ('user', 'assistant')),
                    content TEXT NOT NULL,
                    at TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS chat_by_user ON chat_messages (user_id, thread, id);
                CREATE TABLE IF NOT EXISTS pending_research (
                    user_id TEXT NOT NULL, card_id TEXT NOT NULL, result TEXT NOT NULL, at TEXT NOT NULL,
                    PRIMARY KEY (user_id, card_id)
                );
                """
            )

    @contextmanager
    def _conn(self) -> Iterator[sqlite3.Connection]:
        conn = sqlite3.connect(self.db_path)
        conn.execute("PRAGMA foreign_keys = ON")
        try:
            with conn:  # commits on success, rolls back on error
                yield conn
        finally:
            conn.close()

    # --- accounts ------------------------------------------------------------------------------

    def register(self, username: str, password: str, display_name: str | None = None) -> UserProfile:
        username = username.strip().lower()
        if not USERNAME.match(username):
            raise AccountError("username: 3-32 characters, lowercase letters, digits, '.', '_' or '-'")
        if len(password) < MIN_PASSWORD_LEN:
            raise AccountError(f"password: at least {MIN_PASSWORD_LEN} characters")
        user_id = uuid.uuid4().hex
        now = datetime.now(UTC).isoformat()
        profile = UserProfile(user_id=user_id, display_name=(display_name or username).strip() or username)
        try:
            with self._conn() as c:
                c.execute(
                    "INSERT INTO users VALUES (?, ?, ?, ?)",
                    (user_id, username, hash_password(password, self.hash_iterations), now),
                )
                c.execute("INSERT INTO profiles VALUES (?, ?, ?)", (user_id, profile.model_dump_json(), now))
        except sqlite3.IntegrityError as e:
            raise AccountError("that username is taken") from e
        return profile

    def authenticate(self, username: str, password: str) -> UserProfile | None:
        with self._conn() as c:
            row = c.execute(
                "SELECT user_id, password_hash FROM users WHERE username = ?", (username.strip().lower(),)
            ).fetchone()
        if row is None or not verify_password(password, row[1]):
            return None
        return self.get_profile(row[0])

    # --- profiles ------------------------------------------------------------------------------

    def get_profile(self, user_id: str) -> UserProfile:
        with self._conn() as c:
            row = c.execute("SELECT doc FROM profiles WHERE user_id = ?", (user_id,)).fetchone()
        if row is None:
            raise AccountError(f"no profile for user {user_id}")
        return UserProfile.model_validate_json(row[0])

    def save_profile(self, profile: UserProfile) -> None:
        doc = UserProfile.model_validate(profile.model_dump()).model_dump_json()  # re-validate before writing
        with self._conn() as c:
            updated = c.execute(
                "UPDATE profiles SET doc = ?, updated_at = ? WHERE user_id = ?",
                (doc, datetime.now(UTC).isoformat(), profile.user_id),
            ).rowcount
        if updated != 1:
            raise AccountError(f"no profile for user {profile.user_id}")

    # --- conversation transcripts --------------------------------------------------------------

    def append_message(self, user_id: str, role: str, content: str, thread: str = "onboarding") -> None:
        with self._conn() as c:
            c.execute(
                "INSERT INTO chat_messages (user_id, thread, role, content, at) VALUES (?, ?, ?, ?, ?)",
                (user_id, thread, role, content, datetime.now(UTC).isoformat()),
            )

    def messages(self, user_id: str, thread: str = "onboarding", limit: int = 100) -> list[tuple[str, str]]:
        """Most recent `limit` messages of a thread, oldest first, as (role, content)."""
        with self._conn() as c:
            rows = c.execute(
                "SELECT role, content FROM chat_messages WHERE user_id = ? AND thread = ? "
                "ORDER BY id DESC LIMIT ?",
                (user_id, thread, limit),
            ).fetchall()
        return [(r, t) for r, t in reversed(rows)]

    def message_count(self, user_id: str, thread: str = "onboarding") -> int:
        with self._conn() as c:
            return c.execute(
                "SELECT COUNT(*) FROM chat_messages WHERE user_id = ? AND thread = ?", (user_id, thread)
            ).fetchone()[0]

    def clear_messages(self, user_id: str, thread: str = "onboarding") -> None:
        with self._conn() as c:
            c.execute("DELETE FROM chat_messages WHERE user_id = ? AND thread = ?", (user_id, thread))

    # --- research waiting for the user's review (written by the scheduler) ----------------------------

    def put_pending_research(self, user_id: str, card_id: str, result_json: str) -> None:
        with self._conn() as c:
            c.execute(
                "INSERT OR REPLACE INTO pending_research VALUES (?, ?, ?, ?)",
                (user_id, card_id, result_json, datetime.now(UTC).isoformat()),
            )

    def peek_pending_research(self, user_id: str) -> dict[str, str]:
        """card id → research result JSON, left in place until the user saves or dismisses it."""
        with self._conn() as c:
            rows = c.execute(
                "SELECT card_id, result FROM pending_research WHERE user_id = ? ORDER BY card_id", (user_id,)
            ).fetchall()
        return {card_id: result for card_id, result in rows}

    def drop_pending_research(self, user_id: str, card_ids: list[str] | None = None) -> None:
        """Forget reviewed research: the given cards, or all of the user's when `card_ids` is None."""
        with self._conn() as c:
            if card_ids is None:
                c.execute("DELETE FROM pending_research WHERE user_id = ?", (user_id,))
            else:
                c.executemany(
                    "DELETE FROM pending_research WHERE user_id = ? AND card_id = ?",
                    [(user_id, cid) for cid in card_ids],
                )

    def take_pending_research(self, user_id: str) -> list[str]:
        """Return and remove the user's pending research results (JSON strings)."""
        with self._conn() as c:
            rows = c.execute("SELECT result FROM pending_research WHERE user_id = ?", (user_id,)).fetchall()
            c.execute("DELETE FROM pending_research WHERE user_id = ?", (user_id,))
        return [r[0] for r in rows]

    def user_ids(self) -> list[str]:
        with self._conn() as c:
            return [r[0] for r in c.execute("SELECT user_id FROM users").fetchall()]
