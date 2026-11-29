"""SQLite persistence for approved circuit plans.

Admission is a read-modify-write cycle: load the effective plans, evaluate
the candidate against them and, only if it passes, replace/insert the plan.
The whole cycle runs inside a ``BEGIN IMMEDIATE`` transaction guarded by a
process-wide lock, so concurrent applications are serialised and each commit
is checked against all plans approved before it.
"""

from __future__ import annotations

import json
import os
import sqlite3
import threading
from contextlib import contextmanager
from typing import Dict, Iterator, List, Optional, Tuple

from .engine import CircuitPlan, Evaluation


class CircuitRepository:
    def __init__(self, database_path: str):
        self.database_path = database_path
        directory = os.path.dirname(os.path.abspath(database_path))
        if directory:
            os.makedirs(directory, exist_ok=True)
        self._lock = threading.RLock()
        self._initialise()

    # ------------------------------------------------------------------ setup
    def _connect(self) -> sqlite3.Connection:
        connection = sqlite3.connect(
            self.database_path, timeout=30.0, isolation_level=None
        )
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA busy_timeout=30000")
        return connection

    @contextmanager
    def _connection(self) -> Iterator[sqlite3.Connection]:
        connection = self._connect()
        try:
            yield connection
        finally:
            connection.close()

    def _initialise(self) -> None:
        with self._lock, self._connection() as connection:
            connection.execute("PRAGMA journal_mode=WAL")
            connection.executescript(
                """
                CREATE TABLE IF NOT EXISTS circuits (
                    circuit_id   TEXT PRIMARY KEY,
                    bandwidth    REAL NOT NULL CHECK (bandwidth > 0),
                    primary_path TEXT NOT NULL,
                    backup_path  TEXT NOT NULL,
                    updated_at   TEXT NOT NULL DEFAULT (
                        strftime('%Y-%m-%dT%H:%M:%fZ', 'now')
                    )
                );

                CREATE TABLE IF NOT EXISTS decisions (
                    id           INTEGER PRIMARY KEY AUTOINCREMENT,
                    circuit_id   TEXT NOT NULL,
                    approved     INTEGER NOT NULL,
                    bandwidth    REAL NOT NULL,
                    primary_path TEXT NOT NULL,
                    backup_path  TEXT NOT NULL,
                    detail       TEXT,
                    created_at   TEXT NOT NULL DEFAULT (
                        strftime('%Y-%m-%dT%H:%M:%fZ', 'now')
                    )
                );
                """
            )

    @contextmanager
    def _transaction(self) -> Iterator[sqlite3.Connection]:
        with self._lock:
            connection = self._connect()
            try:
                connection.execute("BEGIN IMMEDIATE")
                yield connection
                connection.execute("COMMIT")
            except BaseException:
                connection.execute("ROLLBACK")
                raise
            finally:
                connection.close()

    # ------------------------------------------------------------------ reads
    @staticmethod
    def _row_to_plan(row: sqlite3.Row) -> CircuitPlan:
        return CircuitPlan(
            circuit_id=row["circuit_id"],
            bandwidth=float(row["bandwidth"]),
            primary_path=tuple(json.loads(row["primary_path"])),
            backup_path=tuple(json.loads(row["backup_path"])),
        )

    def load_plans(self, connection: Optional[sqlite3.Connection] = None) -> List[CircuitPlan]:
        sql = "SELECT * FROM circuits ORDER BY circuit_id"
        if connection is not None:
            rows = connection.execute(sql).fetchall()
        else:
            with self._lock, self._connection() as own:
                rows = own.execute(sql).fetchall()
        return [self._row_to_plan(row) for row in rows]

    def get(self, circuit_id: str) -> Optional[CircuitPlan]:
        with self._lock, self._connection() as connection:
            row = connection.execute(
                "SELECT * FROM circuits WHERE circuit_id = ?", (circuit_id,)
            ).fetchone()
        return self._row_to_plan(row) if row else None

    def list_decisions(self, circuit_id: Optional[str] = None) -> List[dict]:
        sql = "SELECT * FROM decisions"
        params: Tuple = ()
        if circuit_id is not None:
            sql += " WHERE circuit_id = ?"
            params = (circuit_id,)
        sql += " ORDER BY id"
        with self._lock, self._connection() as connection:
            rows = connection.execute(sql, params).fetchall()
        return [
            {
                "id": row["id"],
                "circuit_id": row["circuit_id"],
                "approved": bool(row["approved"]),
                "bandwidth": row["bandwidth"],
                "primary_path": json.loads(row["primary_path"]),
                "backup_path": json.loads(row["backup_path"]),
                "detail": json.loads(row["detail"]) if row["detail"] else None,
                "created_at": row["created_at"],
            }
            for row in rows
        ]

    # ----------------------------------------------------------------- writes
    def delete(self, circuit_id: str) -> bool:
        with self._transaction() as connection:
            cursor = connection.execute(
                "DELETE FROM circuits WHERE circuit_id = ?", (circuit_id,)
            )
            return cursor.rowcount > 0

    def preview(
        self, candidate: CircuitPlan, evaluate
    ) -> Tuple[Evaluation, Optional[CircuitPlan]]:
        """Evaluate ``candidate`` without writing anything."""

        with self._lock, self._connection() as connection:
            rows = connection.execute("SELECT * FROM circuits").fetchall()
            existing: Dict[str, CircuitPlan] = {
                row["circuit_id"]: self._row_to_plan(row) for row in rows
            }
            previous = existing.get(candidate.circuit_id)
            existing[candidate.circuit_id] = candidate
            return evaluate(list(existing.values())), previous

    def decide_and_store(
        self,
        candidate: CircuitPlan,
        evaluate,
    ) -> Tuple[Evaluation, Optional[CircuitPlan]]:
        """Atomically evaluate ``candidate`` and commit it when approved.

        ``evaluate`` receives the complete post-approval plan list (the
        candidate replaces any plan with the same circuit id).  It returns an
        ``Evaluation``.  On rejection nothing is written to ``circuits``, so
        the previously approved plan (if any) remains effective.
        """
        with self._transaction() as connection:
            rows = connection.execute("SELECT * FROM circuits").fetchall()
            existing: Dict[str, CircuitPlan] = {
                row["circuit_id"]: self._row_to_plan(row) for row in rows
            }
            previous = existing.get(candidate.circuit_id)
            existing[candidate.circuit_id] = candidate
            evaluation = evaluate(list(existing.values()))

            connection.execute(
                """
                INSERT INTO decisions
                    (circuit_id, approved, bandwidth, primary_path,
                     backup_path, detail)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (
                    candidate.circuit_id,
                    1 if evaluation.approved else 0,
                    candidate.bandwidth,
                    json.dumps(list(candidate.primary_path)),
                    json.dumps(list(candidate.backup_path)),
                    json.dumps(evaluation.to_dict(), ensure_ascii=False),
                ),
            )

            if evaluation.approved:
                connection.execute(
                    """
                    INSERT INTO circuits
                        (circuit_id, bandwidth, primary_path, backup_path,
                         updated_at)
                    VALUES (?, ?, ?, ?, strftime('%Y-%m-%dT%H:%M:%fZ', 'now'))
                    ON CONFLICT(circuit_id) DO UPDATE SET
                        bandwidth = excluded.bandwidth,
                        primary_path = excluded.primary_path,
                        backup_path = excluded.backup_path,
                        updated_at = excluded.updated_at
                    """,
                    (
                        candidate.circuit_id,
                        candidate.bandwidth,
                        json.dumps(list(candidate.primary_path)),
                        json.dumps(list(candidate.backup_path)),
                    ),
                )

        return evaluation, previous
