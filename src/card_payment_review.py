"""Persistent manual confirm/reject decisions for proposed card payments.

A proposal is a bank debit and a card receipt of the same amount, unique in both
directions within PAYMENT_MATCH_WINDOW_DAYS, where the debit does not name the card.
Proposals are never deducted automatically. The user confirms or rejects them here.

Store: one local JSON file, default ``data/.card_payment_review.json`` (``data/`` is
git-ignored). Schema version 1:

    {"schemaVersion": 1,
     "decisions": [{"proposalId", "outflowFingerprint", "inflowFingerprint", "decision"}]}

Holds fingerprints and a decision only: no descriptions, no amounts.

Revalidation: decisions are keyed by ``proposal_id`` (deterministic in the two
fingerprints). ``finance_reporting.reconcile_imported_period`` applies a decision only
when the pair is still an eligible proposal in the current rows. Otherwise the id is
reported as stale and nothing is applied.

Public API
- proposal_id(outflow_fingerprint, inflow_fingerprint) -> str
- CardPaymentProposal (built by finance_reporting; carries fingerprints and dates)
- CardPaymentDecision
- CardPaymentReviewStore(path=DEFAULT_PATH)
    .read() -> tuple[CardPaymentDecision, ...]   (latest decision per proposal)
    .record(outflow_fingerprint=, inflow_fingerprint=, decision="confirm"|"reject")
    .forget(outflow_fingerprint=, inflow_fingerprint=) -> bool  (back to pending)
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import os
import tempfile
from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from pathlib import Path
from typing import Any

SCHEMA_VERSION = 1
DEFAULT_PATH = Path("data") / ".card_payment_review.json"
DECISIONS = frozenset({"confirm", "reject"})


class SchemaVersionError(ValueError):
    """Raised when the review store was written by an unknown schema version."""


def proposal_id(outflow_fingerprint: str, inflow_fingerprint: str) -> str:
    """Deterministic id for a (bank debit, card receipt) pair."""
    raw = f"card-payment|{outflow_fingerprint}|{inflow_fingerprint}"
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:32]


@dataclass(frozen=True)
class CardPaymentProposal:
    """A pending proposal. Totals are unaffected until it is confirmed."""

    proposal_id: str
    outflow_fingerprint: str  # bank debit leg
    inflow_fingerprint: str  # card receipt leg
    amount: Decimal  # positive magnitude
    outflow_on: date
    inflow_on: date
    outflow_source_ref: str
    inflow_source_ref: str
    card_account_id: str
    outflow_description: str = ""
    inflow_description: str = ""


@dataclass(frozen=True)
class CardPaymentDecision:
    proposal_id: str
    outflow_fingerprint: str
    inflow_fingerprint: str
    decision: str  # "confirm" | "reject"


def _decision_to_dict(d: CardPaymentDecision) -> dict[str, str]:
    return {
        "proposalId": d.proposal_id,
        "outflowFingerprint": d.outflow_fingerprint,
        "inflowFingerprint": d.inflow_fingerprint,
        "decision": d.decision,
    }


def _dict_to_decision(entry: Any) -> CardPaymentDecision:
    if not isinstance(entry, dict):
        raise ValueError("card payment review entry must be an object")
    decision = entry.get("decision")
    if decision not in DECISIONS:
        raise ValueError(f"unknown card payment decision {decision!r}")
    out_fp = entry.get("outflowFingerprint")
    in_fp = entry.get("inflowFingerprint")
    if not isinstance(out_fp, str) or not isinstance(in_fp, str):
        raise ValueError("card payment review entry needs fingerprints")
    pid = proposal_id(out_fp, in_fp)
    if entry.get("proposalId") != pid:
        raise ValueError("card payment review entry has a mismatched proposalId")
    return CardPaymentDecision(pid, out_fp, in_fp, decision)


class CardPaymentReviewStore:
    def __init__(self, path: Path | str = DEFAULT_PATH) -> None:
        self._path = Path(path)

    @property
    def path(self) -> Path:
        return self._path

    def read(self) -> tuple[CardPaymentDecision, ...]:
        """Latest decision per proposal. A missing file means no decisions."""
        latest: dict[str, CardPaymentDecision] = {}
        for entry in self._load()["decisions"]:
            d = _dict_to_decision(entry)
            latest.pop(d.proposal_id, None)
            latest[d.proposal_id] = d
        return tuple(latest.values())

    def record(
        self,
        *,
        outflow_fingerprint: str,
        inflow_fingerprint: str,
        decision: str,
    ) -> CardPaymentDecision:
        """Confirm or reject a proposal. Replaces any earlier decision for it."""
        if decision not in DECISIONS:
            raise ValueError(f"unknown card payment decision {decision!r}")
        if not outflow_fingerprint or not inflow_fingerprint:
            raise ValueError("both fingerprints are required")
        d = CardPaymentDecision(
            proposal_id(outflow_fingerprint, inflow_fingerprint),
            outflow_fingerprint,
            inflow_fingerprint,
            decision,
        )
        doc = self._load()
        kept = [e for e in doc["decisions"] if e.get("proposalId") != d.proposal_id]
        doc["decisions"] = [*kept, _decision_to_dict(d)]
        self._save(doc)
        return d

    def forget(self, *, outflow_fingerprint: str, inflow_fingerprint: str) -> bool:
        """Remove a decision so the proposal is pending again. True if one existed."""
        pid = proposal_id(outflow_fingerprint, inflow_fingerprint)
        doc = self._load()
        kept = [e for e in doc["decisions"] if e.get("proposalId") != pid]
        if len(kept) == len(doc["decisions"]):
            return False
        doc["decisions"] = kept
        self._save(doc)
        return True

    # -- storage -----------------------------------------------------------

    def _load(self) -> dict[str, Any]:
        if not self._path.exists():
            return {"schemaVersion": SCHEMA_VERSION, "decisions": []}
        try:
            doc = json.loads(self._path.read_text(encoding="utf-8"))
        except json.JSONDecodeError as exc:
            raise ValueError(f"card payment review store is not valid JSON: {exc}")
        if not isinstance(doc, dict) or doc.get("schemaVersion") != SCHEMA_VERSION:
            raise SchemaVersionError(
                f"unknown card payment review schemaVersion in {self._path}"
            )
        if not isinstance(doc.get("decisions"), list):
            raise ValueError("card payment review store needs a decisions list")
        return doc

    def _save(self, doc: dict[str, Any]) -> None:
        self._path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=self._path.parent, prefix=".cpr-", suffix=".tmp")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                json.dump(doc, fh, indent=2, sort_keys=True)
                fh.write("\n")
                fh.flush()
                os.fsync(fh.fileno())
            os.replace(tmp, self._path)
        except BaseException:
            with contextlib.suppress(FileNotFoundError):
                os.unlink(tmp)
            raise
