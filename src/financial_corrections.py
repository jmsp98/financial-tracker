"""Versioned, atomic local store for imported rows and user corrections.

Schema version 1, one JSON document:

    {
      "schemaVersion": 1,
      "imports": [ {"conflict": bool, "row": {...}} ],
      "corrections": [ {"correctionId", "fingerprint", "kind", "value"} ]
    }

Public API (stable; consumed by issue 08):
- CorrectionStore(path)
- read() -> StoreSnapshot(transactions, conflicts, corrections)
- import_transactions(batch) -> ImportResult(added, skipped, conflicts)
- append_correction(kind=..., fingerprint=..., value=None) -> Correction
- list_orphans() -> tuple[Correction, ...]

Rules
- Re-import is an upsert keyed by source_ref. An identical row is skipped.
  A changed row is kept as a conflict entry and never counted or overwritten.
- Fingerprints are allocated on first import: occurrence index = number of
  live rows already stored with the same base key, so reimports reuse them.
- Corrections and imports are append-only; nothing is deleted by an import.
- Writes go to a temp file in the same directory, fsync, then os.replace.
- An unknown schemaVersion raises SchemaVersionError rather than guessing.
"""

from __future__ import annotations

import contextlib
import json
import os
import tempfile
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from pathlib import Path
from typing import Any

from src.financial_flows import (
    CORRECTION_KINDS,
    TRANSFER_KINDS,
    Correction,
    Transaction,
    base_key,
    make_fingerprint,
)

SCHEMA_VERSION = 1
_NON_CONTENT_KEYS = frozenset({"fingerprint", "import_batch_id", "base_key"})


class SchemaVersionError(ValueError):
    """Raised when the store file was written by an unknown schema version."""


@dataclass(frozen=True)
class ImportResult:
    added: int
    skipped: int
    conflicts: int
    # Corrections on rows of an account present in this batch whose row is
    # absent from the batch. Rows are never deleted; the correction is kept.
    orphans: tuple[Correction, ...] = ()


@dataclass(frozen=True)
class StoreSnapshot:
    transactions: tuple[Transaction, ...]
    conflicts: tuple[Transaction, ...]
    corrections: tuple[Correction, ...]


def _tx_to_row(tx: Transaction, base: str) -> dict[str, Any]:
    return {
        "tx_id": tx.tx_id,
        "account_id": tx.account_id,
        "account_kind": tx.account_kind,
        "posted_on": tx.posted_on.isoformat(),
        "amount": str(tx.amount),
        "description": tx.description,
        "merchant": tx.merchant,
        "source_ref": tx.source_ref,
        "import_batch_id": tx.import_batch_id,
        "category": tx.category,
        "category_confident": tx.category_confident,
        "flow_hint": tx.flow_hint,
        "related_account_id": tx.related_account_id,
        "settled_on": tx.settled_on.isoformat() if tx.settled_on else None,
        "fingerprint": tx.fingerprint,
        "base_key": base,
    }


def _row_to_tx(row: dict[str, Any]) -> Transaction:
    return Transaction(
        tx_id=row["tx_id"],
        account_id=row["account_id"],
        account_kind=row["account_kind"],
        posted_on=date.fromisoformat(row["posted_on"]),
        amount=Decimal(row["amount"]),
        description=row["description"],
        source_ref=row["source_ref"],
        import_batch_id=row["import_batch_id"],
        merchant=row["merchant"],
        category=row["category"],
        category_confident=row["category_confident"],
        flow_hint=row["flow_hint"],
        related_account_id=row["related_account_id"],
        fingerprint=row["fingerprint"],
        settled_on=date.fromisoformat(row["settled_on"])
        if row.get("settled_on")
        else None,
    )


def _content(row: dict[str, Any]) -> dict[str, Any]:
    return {k: v for k, v in row.items() if k not in _NON_CONTENT_KEYS}


def _correction_to_dict(c: Correction) -> dict[str, Any]:
    return {
        "correctionId": c.correction_id,
        "fingerprint": c.fingerprint,
        "kind": c.kind,
        "value": c.value,
    }


def _dict_to_correction(d: dict[str, Any]) -> Correction:
    return Correction(
        correction_id=d["correctionId"],
        fingerprint=d["fingerprint"],
        kind=d["kind"],
        value=d["value"],
    )


class CorrectionStore:
    def __init__(self, path: Path | str) -> None:
        self._path = Path(path)

    # -- reads -------------------------------------------------------------

    def read(self) -> StoreSnapshot:
        doc = self._load()
        live = [entry["row"] for entry in doc["imports"] if not entry["conflict"]]
        conflicts = [entry["row"] for entry in doc["imports"] if entry["conflict"]]
        return StoreSnapshot(
            transactions=tuple(_row_to_tx(r) for r in live),
            conflicts=tuple(_row_to_tx(r) for r in conflicts),
            corrections=tuple(_dict_to_correction(c) for c in doc["corrections"]),
        )

    def list_orphans(self) -> tuple[Correction, ...]:
        snap = self.read()
        known = {tx.fingerprint for tx in snap.transactions}
        orphans = []
        for c in snap.corrections:
            missing = c.fingerprint not in known
            if c.kind in TRANSFER_KINDS and c.value not in known:
                missing = True
            if missing:
                orphans.append(c)
        return tuple(orphans)

    # -- writes ------------------------------------------------------------

    def import_transactions(self, batch: Iterable[Transaction]) -> ImportResult:
        doc = self._load()
        rows: list[dict[str, Any]] = doc["imports"]
        added = skipped = conflicts = 0
        batch = list(batch)
        resolved: set[str] = set()
        for tx in batch:
            payload = _tx_to_row(tx, base_key(tx))
            live_same_ref = [
                e["row"]
                for e in rows
                if not e["conflict"] and e["row"]["source_ref"] == tx.source_ref
            ]
            if live_same_ref:
                stored = live_same_ref[0]
                resolved.add(stored["fingerprint"])
                if _content(stored) == _content(payload):
                    skipped += 1
                    continue
                already = any(
                    e["conflict"]
                    and e["row"]["source_ref"] == tx.source_ref
                    and _content(e["row"]) == _content(payload)
                    for e in rows
                )
                if not already:
                    payload["fingerprint"] = stored["fingerprint"]
                    rows.append({"conflict": True, "row": payload})
                    conflicts += 1
                else:
                    skipped += 1
                continue
            occurrence = sum(
                1
                for e in rows
                if not e["conflict"] and e["row"]["base_key"] == payload["base_key"]
            )
            payload["fingerprint"] = make_fingerprint(payload["base_key"], occurrence)
            rows.append({"conflict": False, "row": payload})
            resolved.add(payload["fingerprint"])
            added += 1
        if added or conflicts:
            self._save(doc)
        accounts = {tx.account_id for tx in batch}
        live = {e["row"]["fingerprint"]: e["row"] for e in rows if not e["conflict"]}
        orphans = tuple(
            c
            for c in (_dict_to_correction(d) for d in doc["corrections"])
            if c.fingerprint in live
            and live[c.fingerprint]["account_id"] in accounts
            and c.fingerprint not in resolved
        )
        return ImportResult(
            added=added, skipped=skipped, conflicts=conflicts, orphans=orphans
        )

    def append_correction(
        self, *, kind: str, fingerprint: str, value: str | None = None
    ) -> Correction:
        if kind not in CORRECTION_KINDS:
            raise ValueError(f"unknown correction kind {kind!r}")
        doc = self._load()
        correction = Correction(
            correction_id=f"corr-{len(doc['corrections']) + 1}",
            fingerprint=fingerprint,
            kind=kind,
            value=value,
        )
        doc["corrections"].append(_correction_to_dict(correction))
        self._save(doc)
        return correction

    # -- internals ---------------------------------------------------------

    def _load(self) -> dict[str, Any]:
        if not self._path.exists():
            return {"schemaVersion": SCHEMA_VERSION, "imports": [], "corrections": []}
        doc = json.loads(self._path.read_text(encoding="utf-8"))
        version = doc.get("schemaVersion")
        if version != SCHEMA_VERSION:
            raise SchemaVersionError(
                f"store schema {version!r} is not supported (expected {SCHEMA_VERSION})"
            )
        return doc

    def _save(self, doc: dict[str, Any]) -> None:
        payload = {
            "schemaVersion": SCHEMA_VERSION,
            "imports": doc["imports"],
            "corrections": doc["corrections"],
        }
        self._path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp_name = tempfile.mkstemp(
            dir=self._path.parent, prefix=self._path.name + ".", suffix=".tmp"
        )
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                json.dump(payload, fh, indent=2, sort_keys=True)
                fh.flush()
                os.fsync(fh.fileno())
            os.replace(tmp_name, self._path)
        except BaseException:
            with contextlib.suppress(FileNotFoundError):
                os.unlink(tmp_name)
            raise
