"""Connections to the controller's lease ledger, one per call.

SQLite allows one write transaction at a time. A thread that opens a second
connection and writes while its first one is inside a transaction waits for
itself: "database is locked" after the busy timeout, during which no other
process can write either. Each ledger method opens its own connection, so
nothing in the code shows the nesting (2026-12-22: a host request read
Forgejo's queue inside the command's transaction, and every tick failed).

These connections notice it: the inner call fails at once, naming the fault.
It can never fail where SQLite would have succeeded.
"""

import sqlite3
import threading
from weakref import WeakSet

_threads = threading.local()


class NestedLedgerWrite(AssertionError):
    """One thread wrote the ledger on a second connection inside its own transaction: always a programming error.

    Not a ``sqlite3.Error``, so no handler takes it for a busy or damaged ledger."""


def _connections() -> WeakSet:
    if not hasattr(_threads, "connections"):
        _threads.connections = WeakSet()
    return _threads.connections


class LedgerConnection(sqlite3.Connection):
    def __init__(self, database, *args, **kwargs):
        super().__init__(database, *args, **kwargs)
        self.database = database
        _connections().add(self)

    def close(self):
        _connections().discard(self)
        super().close()

    def _checked(self, call, sql, *args):
        if not any(other is not self and other.database == self.database and other.in_transaction
                   for other in _connections()):
            return call(sql, *args)
        # The other transaction ends only after this call, so waiting for its lock is useless.
        wait = super().execute("PRAGMA busy_timeout").fetchone()[0]
        super().execute("PRAGMA busy_timeout=0")
        try:
            return call(sql, *args)
        except sqlite3.OperationalError as error:
            if "locked" not in str(error):
                raise
            raise NestedLedgerWrite("a second ledger connection wrote inside this thread's open transaction: "
                                    + " ".join(sql.split())[:80]) from error
        finally:
            super().execute(f"PRAGMA busy_timeout={wait}")

    def execute(self, sql, *args):
        return self._checked(super().execute, sql, *args)

    def executemany(self, sql, *args):
        return self._checked(super().executemany, sql, *args)

    def executescript(self, sql):
        return self._checked(super().executescript, sql)


def connect(path) -> LedgerConnection:
    """Open an existing ledger; a missing one is an error, never a new empty file."""
    return sqlite3.connect(path.absolute().as_uri() + "?mode=rw", uri=True, factory=LedgerConnection)
