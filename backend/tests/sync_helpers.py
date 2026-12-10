"""Test world for the Gmail sync service (J3a): file-backed SQLite (real connections), fake Gmail, fixed clock."""
import asyncio
import uuid
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from sqlalchemy import Engine, select, text
from sqlalchemy.orm import Session, sessionmaker, undefer

from app.core.config import Settings
from app.core.database import create_db_engine
from app.gmail.crypto import TokenCipher, generate_key
from app.gmail.oauth import SCOPE_READONLY
from app.models import Base, Email, GmailAccount, GmailSyncRun
from app.services.gmail_sync_service import GmailSyncService

from .fakes_gmail import BASE_MS, REFRESH, FakeGmail, make_message

NOW = datetime.fromtimestamp(BASE_MS / 1000, UTC)
CLIENT_ID = "fake-client.apps.googleusercontent.com"


async def _no_sleep(_: float) -> None:
    return None


class World:
    def __init__(self, tmp_path: Path, fake: FakeGmail, **overrides: Any) -> None:
        self.engine: Engine = create_db_engine(f"sqlite:///{tmp_path / 'sync.db'}")
        Base.metadata.create_all(self.engine)
        self.factory = sessionmaker(bind=self.engine, autoflush=False, expire_on_commit=False)
        self.fake = fake
        self.key = generate_key()
        base: dict[str, Any] = {
            "gmail_enabled": True, "gmail_token_encryption_key": self.key, "gmail_oauth_client_id": CLIENT_ID,
            "gmail_oauth_client_secret": "GOCSPX-fake-client-secret-VALUE", "api_access_token": "t" * 40,
            "gmail_sync_retry_base_seconds": 0, "gmail_sync_retry_max_seconds": 0,
        }
        base.update(overrides)
        self.settings = Settings(_env_file=None, **base)
        self.service = GmailSyncService(
            self.settings, self.factory, transport=fake.transport(), sleep=_no_sleep, clock=lambda: NOW,
        )
        self.cipher = TokenCipher.from_encoded_key(self.key)

    # ------------------------------------------------------------------------------------- account
    def connect(self, *, status: str = "connected", history_id: str | None = None, token: str = REFRESH,
                scopes: list[str] | None = None) -> uuid.UUID:
        with self.factory() as db:
            acc = GmailAccount(
                google_email="me@example.com", status=status, refresh_token_encrypted=self.cipher.encrypt(token),
                granted_scopes=scopes or [SCOPE_READONLY], history_id=history_id,
            )
            db.add(acc)
            db.commit()
            return acc.id

    def account(self) -> GmailAccount | None:
        with self.factory() as db:
            return db.scalars(select(GmailAccount).options(undefer(GmailAccount.refresh_token_encrypted))).first()

    def stored_token(self) -> str:
        acc = self.account()
        assert acc is not None
        return self.cipher.decrypt(acc.refresh_token_encrypted)

    def reconnect(self, token: str = "1//0gFAKE-RECONNECTED-refresh-sentinel") -> str:
        """What J2's re-authorisation does: a new envelope on the same row, status connected."""
        envelope = self.cipher.encrypt(token)
        with self.factory() as db:
            db.execute(text("UPDATE gmail_accounts SET refresh_token_encrypted=:e, status='connected', "
                            "token_updated_at=:t, last_error_code=NULL"),
                       {"e": envelope, "t": NOW.strftime("%Y-%m-%d %H:%M:%S.%f")})
            db.commit()
        return envelope

    def set_cursor(self, history_id: str | None) -> None:
        with self.factory() as db:
            db.execute(text("UPDATE gmail_accounts SET history_id=:h"), {"h": history_id})
            db.commit()

    # --------------------------------------------------------------------------------------- reads
    def run_row(self, run_id: uuid.UUID) -> GmailSyncRun:
        with self.factory() as db:
            return db.get_one(GmailSyncRun, run_id)

    def runs(self) -> list[GmailSyncRun]:
        with self.factory() as db:
            return list(db.scalars(select(GmailSyncRun).order_by(GmailSyncRun.created_at)))

    def emails(self) -> dict[str, Email]:
        with self.factory() as db:
            return {e.gmail_message_id: e for e in db.scalars(select(Email))}

    def count(self, table: str) -> int:
        with self.factory() as db:
            return db.execute(text(f"SELECT count(*) FROM {table}")).scalar_one()

    # ------------------------------------------------------------------------------------- driving
    async def sync(self, mode: str = "auto", **kw: Any) -> GmailSyncRun:
        run_id = await self.service.start_run(mode, **kw)
        await self.service.wait_idle()
        return self.run_row(run_id)

    def db(self) -> Session:
        return self.factory()


def add_inbox(fake: FakeGmail, n: int, *, prefix: str = "m", start: int = 0, **kw: Any) -> list[str]:
    """n INBOX messages, newest first, all inside the 30-day window."""
    ids = []
    for i in range(start, start + n):
        mid = f"{prefix}{i}"
        fake.add(make_message(mid, internal_ms=BASE_MS - 1000 * (i + 1), **kw))
        ids.append(mid)
    return ids


def asyncio_run(coro: Any) -> Any:
    return asyncio.run(coro)


WorldFactory = Callable[..., World]
