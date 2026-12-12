"""IMAP last_uid persistence — survives daemon restarts.

Why this lives in its own module
--------------------------------
The IMAP IDLE / polling daemon is the only component that needs to
remember the *last successfully ingested UID* per mailbox folder; the
state machine and ticket tables are upstream of that concern.

We persist the cursor in a dedicated ``imap_state`` table (one row per
``folder`` string) so that:

* A daemon restart resumes from the same UID instead of re-ingesting
  every mail since the beginning of the account (idempotency still
  saves us from double-create, but we don't want to *waste* the
  bandwidth / log noise).
* Multiple mailboxes (``INBOX``, ``INBOX/IT-Ops``, ``INBOX/Archive``)
  each keep their own cursor — the table is keyed by ``folder``.
* Operators can introspect the cursor directly:

      sqlite3 var/state.sqlite \
        "SELECT folder, last_uid, updated_at FROM imap_state;"

Concurrency / consistency
-------------------------
* ``get_last_uid`` is a single SELECT — never blocks, never raises
  on a missing row (returns ``0`` which means "start from the
  beginning").
* ``update_last_uid`` is an UPSERT: if the row doesn't exist we
  insert; if it does we update ``last_uid`` to ``max(stored, new)``
  so a stale replica with a smaller UID never reverts progress.
* The repository is **not** designed to be shared between threads.
  The IMAP intake runs single-threaded; tests that need concurrent
  access should each open their own engine/session.
"""

from __future__ import annotations

from datetime import datetime, timezone

from sqlmodel import Field, Session, SQLModel

from itops.common.db import get_engine


class ImapState(SQLModel, table=True):
    """One row per mailbox folder, tracking the last ingested UID.

    * ``folder`` is the primary key (e.g. ``"INBOX"``,
      ``"INBOX/IT-Ops"``).
    * ``last_uid`` is the maximum UID we have successfully
      ``FETCH``ed + ``STORE \Seen`` + ingested. ``0`` means
      "never ingested from this folder".
    * ``updated_at`` is bumped on every write so operators can see
      the daemon's last activity per folder.
    """

    __tablename__ = "imap_state"

    folder: str = Field(primary_key=True, max_length=128)
    last_uid: int = Field(default=0)
    updated_at: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))


class ImapStateRepository:
    """Thin CRUD wrapper around the :class:`ImapState` table.

    The constructor accepts an optional ``engine`` so tests can pass a
    throwaway in-memory SQLite engine and stay isolated from the
    production DB file.
    """

    def __init__(self, engine=None) -> None:
        self._engine = engine or get_engine()

    # ----------------------------------------------------------------- read

    def get_last_uid(self, folder: str) -> int:
        """Return the stored ``last_uid`` for *folder*, or ``0`` if none.

        Never raises on a missing row — the caller treats ``0`` as
        "ingest everything from the start of the mailbox". This makes
        the very first run of the daemon on a fresh folder
        well-defined.
        """

        if not folder:
            # Defensive — an empty folder name would key every state
            # row onto the same slot, which is almost certainly a bug.
            raise ValueError("ImapStateRepository.get_last_uid: folder is empty")
        with Session(self._engine) as session:
            row = session.get(ImapState, folder)
            if row is None:
                return 0
            return int(row.last_uid)

    # ----------------------------------------------------------------- write

    def update_last_uid(self, folder: str, uid: int) -> int:
        """Persist *uid* as the new cursor for *folder*.

        We use ``max(stored, new)`` semantics so a delayed or out-of-order
        call can never move the cursor **backwards**. Returns the value
        actually stored (the new cursor after the update).
        """

        if not folder:
            raise ValueError("ImapStateRepository.update_last_uid: folder is empty")
        if uid < 0:
            raise ValueError(f"ImapStateRepository.update_last_uid: negative uid={uid}")
        now = datetime.now(timezone.utc)
        with Session(self._engine) as session:
            row = session.get(ImapState, folder)
            if row is None:
                row = ImapState(folder=folder, last_uid=int(uid), updated_at=now)
                session.add(row)
            else:
                if int(uid) > int(row.last_uid):
                    row.last_uid = int(uid)
                row.updated_at = now
            session.commit()
            session.refresh(row)
            return int(row.last_uid)

    # ----------------------------------------------------------------- ops

    def reset(self, folder: str) -> None:
        """Test/admin helper: delete the cursor for *folder*.

        Production code never calls this; the daemon's contract is
        "remember forever unless a human intervenes". The CLI admin
        tool (``python -m itops ticket imap-reset <folder>``) is the
        blessed entry point.
        """

        with Session(self._engine) as session:
            row = session.get(ImapState, folder)
            if row is not None:
                session.delete(row)
                session.commit()


__all__ = ["ImapState", "ImapStateRepository"]
