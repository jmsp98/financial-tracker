"""Synthetic tests for statement metadata wiring in the dashboard import path.

All PDFs, parsers and extracted text here are synthetic. PDF extraction, the
parser factory and the categorizer are mocked at the ingress boundary, so no
real statements are read.
"""

import json
from datetime import datetime
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace

import pytest

pytest.importorskip("dash")

from src import dashboard as dashboard_module  # noqa: E402
from src import pdf_extractor as pdf_extractor_module  # noqa: E402
from src import rule_categorizer as rule_categorizer_module  # noqa: E402
from src.parsers.advanced_hsbc_parser import AdvancedHSBCParser  # noqa: E402
from src.parsers.amex_parser import AmexParser  # noqa: E402
from src.parsers.base_parser import Transaction as ParsedTxn  # noqa: E402
from src.parsers.parser_factory import ParserFactory  # noqa: E402

FinancialDashboard = dashboard_module.FinancialDashboard
ACCOUNT = "0123456789ab"  # synthetic parser-style account id
CARD_TEXT = (
    "American Express\n"
    "Statement Period From 25October to24November2024\n"
    "£202.00 - £202.00 + £244.81 = £244.81\n"
)


def _txn(day, amount, account_id=ACCOUNT):
    return ParsedTxn(
        date=datetime.fromisoformat(day),
        description="SYNTHETIC SHOP",
        amount=amount,
        balance=None,
        transaction_type="debit" if amount < 0 else "credit",
        payment_method=None,
        merchant="SYNTHETIC SHOP",
        location=None,
        raw_description="SYNTHETIC SHOP",
        account="American Express",
        account_id=account_id,
    )


def _amex_parser(txns=(), account_id=ACCOUNT):
    """Real AmexParser instance with parsing and account lookup mocked."""
    parser = object.__new__(AmexParser)
    parser.parse_transactions_from_pdf = lambda pdf_path: list(txns)
    parser._extract_account_info = lambda pdf_path: {"account_id": account_id}
    return parser


def _patch_ingress(monkeypatch, parser, text=CARD_TEXT):
    """Mock PDF text extraction and parser selection at the ingress boundary."""
    monkeypatch.setattr(
        ParserFactory,
        "create_parser",
        lambda self, text=None, bank=None, pdf_path=None: parser,
    )
    monkeypatch.setattr(
        pdf_extractor_module.PDFExtractor,
        "extract_text",
        lambda self, pdf_path, method="pdfplumber": text,
    )


def _patch_paths(monkeypatch, root: Path):
    paths = {
        "data.raw": str(root / "raw"),
        "data.processed": str(root / "processed"),
        "data.categorized": str(root / "categorized"),
    }
    monkeypatch.setattr(
        dashboard_module.config,
        "get",
        lambda key, default=None: paths.get(key, default),
    )
    return paths


def _dashboard(force_reprocess=False):
    """Dashboard without Dash app construction or load_data side effects."""
    dash_obj = FinancialDashboard.__new__(FinancialDashboard)
    dash_obj.force_reprocess = force_reprocess
    dash_obj.categorized_data = []
    dash_obj.statement_coverage = None
    dash_obj.statement_coverage_notes = []
    return dash_obj


def _ok_record(
    account_id=ACCOUNT,
    start="2024-08-01",
    end="2024-08-31",
    opening="0.00",
    closing="-244.81",
    pdf="card.pdf",
    kind="liability",
):
    return {
        "source_pdf": pdf,
        "account_id": account_id,
        "bank": "amex",
        "kind": kind,
        "status": "ok",
        "reason": None,
        "period_start": start,
        "period_end": end,
        "opening": opening,
        "closing": closing,
    }


def _assert_no_floats(obj):
    if isinstance(obj, float):
        raise AssertionError(f"float found in metadata: {obj!r}")
    if isinstance(obj, dict):
        for value in obj.values():
            _assert_no_floats(value)
    elif isinstance(obj, list):
        for value in obj:
            _assert_no_floats(value)


class TestProcessSinglePdf:
    def test_returns_transactions_and_ok_metadata(self, monkeypatch):
        txns = [_txn("2024-11-02", -244.81)]
        _patch_ingress(monkeypatch, _amex_parser(txns))

        name, out_txns, error, metadata = dashboard_module._process_single_pdf(
            ("/synthetic/card.pdf", "card.pdf")
        )

        assert name == "card.pdf"
        assert error is None
        assert out_txns == txns
        assert metadata["status"] == "ok"
        assert metadata["kind"] == "liability"
        assert metadata["account_id"] == ACCOUNT
        assert metadata["period_start"] == "2024-10-25"
        assert metadata["period_end"] == "2024-11-24"
        # Printed amount owed is negated to ledger sign; strings, never floats.
        assert metadata["closing"] == "-244.81"
        assert metadata["opening"] == "-202.00"
        _assert_no_floats(metadata)

    def test_metadata_error_keeps_transactions(self, monkeypatch):
        txns = [_txn("2024-11-02", -12.5)]
        _patch_ingress(monkeypatch, _amex_parser(txns))

        def boom(self, pdf_path, method="pdfplumber"):
            raise RuntimeError("synthetic extraction failure")

        monkeypatch.setattr(pdf_extractor_module.PDFExtractor, "extract_text", boom)

        name, out_txns, error, metadata = dashboard_module._process_single_pdf(
            ("/synthetic/card.pdf", "card.pdf")
        )

        assert error is None
        assert out_txns == txns
        assert metadata["status"] == "unavailable"
        assert "synthetic extraction failure" in metadata["reason"]
        assert metadata["account_id"] == ACCOUNT

    def test_no_parser_returns_error_and_blank_metadata(self, monkeypatch):
        _patch_ingress(monkeypatch, None)

        name, out_txns, error, metadata = dashboard_module._process_single_pdf(
            ("/synthetic/x.pdf", "x.pdf")
        )

        assert out_txns == []
        assert error == "no suitable parser found"
        assert metadata["status"] == "unavailable"
        assert metadata["source_pdf"] == "x.pdf"

    def test_account_id_falls_back_when_no_transactions(self, monkeypatch):
        _patch_ingress(monkeypatch, _amex_parser([], account_id="fedcba987654"))

        _, out_txns, error, metadata = dashboard_module._process_single_pdf(
            ("/synthetic/card.pdf", "card.pdf")
        )

        assert out_txns == []
        assert error is None
        assert metadata["account_id"] == "fedcba987654"
        assert metadata["status"] == "ok"

    def test_unknown_parser_gets_no_kind_and_cannot_feed_balances(self, monkeypatch):
        txns = [_txn("2024-11-02", -5.0)]
        unknown = SimpleNamespace(parse_transactions_from_pdf=lambda p: list(txns))
        _patch_ingress(monkeypatch, unknown)

        _, out_txns, error, metadata = dashboard_module._process_single_pdf(
            ("/synthetic/other.pdf", "other.pdf")
        )

        assert out_txns == txns
        assert error is None
        assert metadata["status"] == "unavailable"
        assert metadata["kind"] is None
        assert metadata["reason"] == "unknown statement account kind"

    def test_hsbc_parser_is_asset_kind(self):
        parser = object.__new__(AdvancedHSBCParser)
        assert dashboard_module._parser_bank_and_kind(parser) == ("hsbc", "asset")


class TestStatementCoverageBuild:
    def test_builds_coverage_from_metadata_and_float_rows(self, monkeypatch, tmp_path):
        _patch_paths(monkeypatch, tmp_path)
        dash_obj = _dashboard()
        dash_obj._write_statement_metadata([_ok_record()])
        # Legacy float amounts: Decimal(str()) keeps the cents exact.
        rows = [
            {"account_id": ACCOUNT, "date": "2024-08-10", "amount": -100.1},
            {"account_id": ACCOUNT, "date": "2024-08-20", "amount": -144.71},
        ]

        coverage, notes = dash_obj.build_statement_coverage(
            rows, today=datetime(2024, 12, 1).date()
        )

        assert coverage is not None
        assert coverage.latest_common_month() == "2024-08"
        balance = coverage.combined_balance_at_shared_as_of()
        assert balance["status"] == "ok"
        assert notes == []

    def test_unknown_account_blocks_coverage(self, monkeypatch, tmp_path):
        _patch_paths(monkeypatch, tmp_path)
        dash_obj = _dashboard()
        dash_obj._write_statement_metadata([_ok_record()])
        rows = [
            {"account_id": "unknown0000aa", "date": "2024-08-10", "amount": -3.0},
        ]

        coverage, notes = dash_obj.build_statement_coverage(
            rows, today=datetime(2024, 12, 1).date()
        )

        assert coverage is not None
        assert coverage.latest_common_month() is None
        assert any("unknown0000aa" in n and "unavailable" in n for n in notes)

    def test_missing_metadata_file_gives_note_and_no_common_month(
        self, monkeypatch, tmp_path
    ):
        _patch_paths(monkeypatch, tmp_path)
        dash_obj = _dashboard()
        rows = [{"account_id": ACCOUNT, "date": "2024-08-10", "amount": -3.0}]

        coverage, notes = dash_obj.build_statement_coverage(rows)

        assert any("Statement metadata missing" in n for n in notes)
        assert coverage is not None
        assert coverage.latest_common_month() is None

    def test_rows_without_account_id_are_excluded_with_note(
        self, monkeypatch, tmp_path
    ):
        _patch_paths(monkeypatch, tmp_path)
        dash_obj = _dashboard()
        dash_obj._write_statement_metadata([_ok_record()])
        rows = [{"account_id": None, "date": "2024-08-10", "amount": -3.0}]

        coverage, notes = dash_obj.build_statement_coverage(
            rows, today=datetime(2024, 12, 1).date()
        )

        assert any("no account id" in n for n in notes)

    def test_no_accounts_gives_no_coverage(self, monkeypatch, tmp_path):
        _patch_paths(monkeypatch, tmp_path)
        coverage, notes = _dashboard().build_statement_coverage([])
        assert coverage is None
        assert any("No imported accounts" in n for n in notes)

    def test_metadata_file_is_hidden_and_float_free(self, monkeypatch, tmp_path):
        paths = _patch_paths(monkeypatch, tmp_path)
        dash_obj = _dashboard()
        dash_obj._write_statement_metadata(
            [_ok_record(), dashboard_module._blank_metadata_record("x.pdf", "why")]
        )

        path = Path(paths["data.categorized"]) / ".statement_metadata.json"
        payload = json.loads(path.read_text())
        _assert_no_floats(payload)
        assert payload["accounts"][ACCOUNT]["ok_statements"] == 1
        assert payload["accounts"][ACCOUNT]["kind"] == "liability"


class TestAutoProcessMetadata:
    @pytest.fixture
    def layout(self, monkeypatch, tmp_path):
        paths = _patch_paths(monkeypatch, tmp_path)
        raw = Path(paths["data.raw"])
        categorized = Path(paths["data.categorized"])
        raw.mkdir(parents=True)
        categorized.mkdir(parents=True)
        (raw / "card.pdf").write_bytes(b"synthetic")
        # Categorizer is mocked: its output is irrelevant to metadata wiring.
        monkeypatch.setattr(
            rule_categorizer_module.RuleCategorizer,
            "categorize_transactions",
            lambda self, transactions: [],
        )
        return SimpleNamespace(raw=raw, categorized=categorized)

    def _fake_processing(self, monkeypatch, record_for):
        calls = []

        def fake(args):
            _pdf_path, name = args
            calls.append(name)
            return (name, [_txn("2024-11-02", -5.0)], None, record_for(name))

        monkeypatch.setattr(dashboard_module, "_process_single_pdf", fake)
        return calls

    def test_rebuilds_once_when_metadata_absent(self, monkeypatch, layout):
        # Existing install: cache and cache meta exist, statement metadata never written.
        (layout.categorized / "all_categorized_transactions.json").write_text("[]")
        (layout.categorized / ".cache_meta.json").write_text(
            json.dumps({"source_pdfs": ["card.pdf"]})
        )
        calls = self._fake_processing(monkeypatch, lambda name: _ok_record(pdf=name))

        _dashboard().auto_process_bank_statements()
        assert calls == ["card.pdf"]
        assert (layout.categorized / ".statement_metadata.json").exists()

        # Second start uses the cache: no further rebuild.
        _dashboard().auto_process_bank_statements()
        assert calls == ["card.pdf"]

    def test_removed_pdf_prunes_metadata_but_keeps_transactions(
        self, monkeypatch, layout
    ):
        cache_file = layout.categorized / "all_categorized_transactions.json"
        cache_file.write_text(json.dumps([{"account_id": ACCOUNT, "amount": -1.0}]))
        (layout.categorized / ".cache_meta.json").write_text(
            json.dumps({"source_pdfs": ["card.pdf", "gone.pdf"]})
        )
        dash_obj = _dashboard()
        dash_obj._write_statement_metadata(
            [
                _ok_record(pdf="card.pdf"),
                _ok_record(
                    pdf="gone.pdf",
                    start="2024-09-01",
                    end="2024-09-30",
                    closing="-10.00",
                ),
            ]
        )
        calls = self._fake_processing(monkeypatch, lambda name: _ok_record(pdf=name))

        result = _dashboard().auto_process_bank_statements()

        assert result is None
        assert calls == []  # no reprocessing for a removal
        assert json.loads(cache_file.read_text()) == [
            {"account_id": ACCOUNT, "amount": -1.0}
        ]
        payload = json.loads(
            (layout.categorized / ".statement_metadata.json").read_text()
        )
        assert [r["source_pdf"] for r in payload["records"]] == ["card.pdf"]
