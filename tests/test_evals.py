import importlib.util
import json
import logging
import os
import re
import subprocess
import sys
from pathlib import Path

import pytest
from reportlab.pdfgen import canvas

from deepseek_vision import server

REPO_ROOT = Path(__file__).resolve().parent.parent
RUN_PATH = REPO_ROOT / "evals" / "run.py"


def _load_runner():
    spec = importlib.util.spec_from_file_location("evals_run", RUN_PATH)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


runner = _load_runner()


def _base_case(case_id: str, document: str = "doc.txt", **overrides):
    data = {
        "schema_version": 1,
        "id": case_id,
        "title": "Sample case",
        "category": "trade_docs",
        "provenance": {"kind": "synthetic", "license": "MIT", "note": "Synthetic test fixture"},
        "document": document,
        "tool": "read_source",
        "expect": {"text_in_order": ["hello"], "warnings": []},
    }
    data.update(overrides)
    return data


def _write_case(cases_dir: Path, case_id: str, case_data: dict, files: dict[str, bytes | str] | None = None) -> Path:
    case_dir = cases_dir / case_id
    case_dir.mkdir(parents=True, exist_ok=True)
    for name, content in (files or {}).items():
        target = case_dir / name
        target.parent.mkdir(parents=True, exist_ok=True)
        if isinstance(content, bytes):
            target.write_bytes(content)
        else:
            target.write_text(content, encoding="utf-8")
    (case_dir / "case.json").write_text(json.dumps(case_data), encoding="utf-8")
    return case_dir


def _make_blank_pdf(path: Path) -> None:
    pdf = canvas.Canvas(str(path))
    pdf.showPage()
    pdf.save()


# --- comparison rules -------------------------------------------------------


def test_compare_object_ignores_unlisted_keys_and_checks_nested():
    actual = {
        "document": "a.csv",
        "fields": [{"name": "total", "value": "$10", "quote_status": "verified"}],
        "warnings": [],
    }
    assert (
        runner.compare_expect({"fields": [{"name": "total", "quote_status": "verified"}], "warnings": []}, actual) == []
    )

    diffs = runner.compare_expect({"fields": [{"name": "total", "missing_key": 1}], "warnings": []}, actual)
    assert diffs == [{"path": "fields[0].missing_key", "expected": 1, "actual": "<missing>"}]


def test_compare_list_requires_exact_length_and_order():
    actual = {"pages": [1, 2], "calculations": [{"name": "a"}], "warnings": []}
    assert runner.compare_expect({"pages": [1, 2], "warnings": []}, actual) == []
    assert runner.compare_expect({"pages": [2, 1], "warnings": []}, actual) == [
        {"path": "pages[0]", "expected": 2, "actual": 1},
        {"path": "pages[1]", "expected": 1, "actual": 2},
    ]
    assert runner.compare_expect({"calculations": [], "warnings": []}, actual) == [
        {"path": "calculations", "expected": [], "actual": [{"name": "a"}]}
    ]


def test_compare_distinguishes_bool_from_int():
    actual = {"page_count": 1, "flag": True, "warnings": []}
    assert runner.compare_expect({"page_count": True, "warnings": []}, actual) == [
        {"path": "page_count", "expected": True, "actual": 1}
    ]
    assert runner.compare_expect({"flag": 1, "warnings": []}, actual) == [
        {"path": "flag", "expected": 1, "actual": True}
    ]


def test_compare_warnings_length_order_and_substring():
    actual = {"warnings": ["First warning: page 2 empty", "Second warning: rounded"]}
    assert runner.compare_expect({"warnings": ["page 2 empty", "rounded"]}, actual) == []
    assert runner.compare_expect({"warnings": ["rounded", "page 2 empty"]}, actual) == [
        {"path": "warnings[0]", "expected": "rounded", "actual": "First warning: page 2 empty"},
        {"path": "warnings[1]", "expected": "page 2 empty", "actual": "Second warning: rounded"},
    ]
    assert runner.compare_expect({"warnings": ["page 2 empty"]}, actual) == [
        {"path": "warnings", "expected": ["page 2 empty"], "actual": actual["warnings"]}
    ]


def test_compare_text_in_order_and_scrubs_untrusted_token():
    text = "<untrusted-document-0123456789abcdef>\nAlpha\nBeta\nGamma\n</untrusted-document-0123456789abcdef>"
    assert (
        runner.compare_expect(
            {"text_in_order": ["Alpha", "Beta", "Gamma"], "warnings": []}, {"text": text, "warnings": []}
        )
        == []
    )

    out_of_order = runner.compare_expect(
        {"text_in_order": ["Beta", "Alpha"], "warnings": []}, {"text": text, "warnings": []}
    )
    assert out_of_order == [
        {"path": "text_in_order[1]", "expected": "Alpha", "actual": "not found after previous match"}
    ]

    missing = runner.compare_expect(
        {"text_in_order": ["Alpha", "Delta"], "warnings": []}, {"text": text, "warnings": []}
    )
    assert missing == [{"path": "text_in_order[1]", "expected": "Delta", "actual": "not found in text"}]

    direct_diff = runner.compare_expect({"text": "wrong", "warnings": []}, {"text": text, "warnings": []})
    assert "0123456789abcdef" not in direct_diff[0]["actual"]


# --- invalid cases ----------------------------------------------------------


@pytest.mark.parametrize(
    "overrides",
    [
        {"schema_version": 2},
        {"schema_version": True},
        {"id": "other-id"},
        {"title": ""},
        {"category": "   "},
        {"unknown_top_key": 1},
        {"provenance": {"kind": "synthetic", "license": "MIT"}},
        {"provenance": {"kind": "synthetic", "license": "MIT", "note": "ok", "extra": "no"}},
        {"provenance": {"kind": "synthetic", "license": "MIT", "note": "ok", "source": ""}},
        {"document": "../outside.txt"},
        {"document": "/etc/passwd"},
        {"document": "https://example.com/a.pdf"},
        {"document": "missing.txt"},
        {"document": "missing.txt", "expect": {"error": "not exist"}},
        {"tool": "discover_sources"},
        {"tool": "read_source", "mode": "general"},
        {"tool": "read_source", "pages": 1},
        {"tool": "read_source", "expect": {"text_in_order": [], "warnings": []}},
        {"tool": "read_source", "expect": {"text_in_order": ["ok"]}},
        {"tool": "read_source", "expect": {"error": "bad", "warnings": []}},
        {"tool": "read_source", "expect": {"error": ""}},
        {"tool": "read_source", "expect": {"warnings": [""]}},
        {"tool": "extract_document", "mode": "poetry", "model_answer": None, "expect": {"warnings": []}},
        {"tool": "extract_document", "mode": "general", "model_answer": [], "expect": {"warnings": []}},
        {
            "tool": "extract_document",
            "mode": "general",
            "model_answer": None,
            "finish_reason": "",
            "expect": {"warnings": []},
        },
        {
            "tool": "extract_document",
            "mode": "general",
            "model_answer": None,
            "expect": {"text_in_order": ["a"], "warnings": []},
        },
        {"tool": "verify_quotes", "quotes": [{"quote": "hi"}], "pages": "1", "expect": {"warnings": []}},
        {"tool": "verify_quotes", "quotes": [{"quote": "hi", "extra": 1}], "expect": {"warnings": []}},
        {"tool": "verify_quotes", "quotes": [{"quote": "hi", "page": True}], "expect": {"warnings": []}},
        {"tool": "verify_quotes", "quotes": [{"quote": "hi"}], "include_context": "yes", "expect": {"warnings": []}},
    ],
)
def test_invalid_cases_exit_2(tmp_path, overrides, capsys):
    _write_case(tmp_path, "bad-case", _base_case("bad-case", **overrides), {"doc.txt": "hello"})
    assert runner.main([], cases_dir=tmp_path) == 2
    assert "INVALID:" in capsys.readouterr().err


def test_missing_key_and_bad_json_and_symlink_escape_exit_2(tmp_path, capsys):
    # Missing required key
    case = _base_case("missing-key")
    del case["title"]
    _write_case(tmp_path, "missing-key", case, {"doc.txt": "hello"})
    assert runner.main(["missing-key"], cases_dir=tmp_path) == 2

    # Invalid JSON
    bad_json = tmp_path / "bad-json"
    bad_json.mkdir()
    (bad_json / "case.json").write_text("{broken", encoding="utf-8")
    assert runner.main(["bad-json"], cases_dir=tmp_path) == 2

    # Symlink escaping case folder
    outside = tmp_path / "secret.txt"
    outside.write_text("secret", encoding="utf-8")
    sym_dir = _write_case(tmp_path, "symlink-case", _base_case("symlink-case", document="link.txt"))
    (sym_dir / "link.txt").symlink_to(outside)
    assert runner.main(["symlink-case"], cases_dir=tmp_path) == 2
    assert "INVALID:" in capsys.readouterr().err


def test_provenance_optional_source_is_accepted(tmp_path):
    case = _base_case(
        "with-source",
        provenance={"kind": "public", "license": "CC0-1.0", "note": "Public sample", "source": "example-corpus"},
    )
    _write_case(tmp_path, "with-source", case, {"doc.txt": "hello world"})
    assert runner.main([], cases_dir=tmp_path) == 0


def test_missing_or_empty_cases_dir_and_bad_cli_exit_2(tmp_path, capsys):
    assert runner.main([], cases_dir=tmp_path / "does-not-exist") == 2
    empty = tmp_path / "empty"
    empty.mkdir()
    assert runner.main([], cases_dir=empty) == 2
    assert runner.main(["nonexistent"], cases_dir=empty) == 2
    assert runner.main(["--unknown-flag"], cases_dir=empty) == 2
    assert capsys.readouterr().err


# --- end-to-end tool execution, offline isolation & determinism -------------


def test_extract_verify_and_read_source_pass_and_json_is_deterministic(tmp_path, monkeypatch, capsys):
    # Prove caller's real-looking env vars are replaced (and restored afterwards).
    monkeypatch.setenv("DEEPSEEK_API_KEY", "sk-real-should-not-be-used")
    monkeypatch.setenv("DEEPSEEK_MODEL", "deepseek-real-should-not-be-inherited")
    monkeypatch.setenv("DEEPSEEK_VISION_ROOT", str(tmp_path / "other"))

    invoice = "Item,Qty,Unit,Amount\nBolts,10,$12.00,$125.00\n"
    _write_case(
        tmp_path,
        "a-extract",
        _base_case(
            "a-extract",
            document="invoice.csv",
            tool="extract_document",
            mode="trade_docs",
            pages=None,
            model_answer={
                "fields": [{"name": "item", "value": "Bolts", "page": 1, "quote": "Bolts | 10 | $12.00 | $125.00"}],
                "calculations": [
                    {
                        "name": "line 1",
                        "operation": "product",
                        "operands": [
                            {"value": "10", "page": 1, "quote": "Bolts | 10 | $12.00 | $125.00"},
                            {"value": "$12.00", "page": 1, "quote": "Bolts | 10 | $12.00 | $125.00"},
                        ],
                        "result": {"value": "$125.00", "page": 1, "quote": "Bolts | 10 | $12.00 | $125.00"},
                    }
                ],
                "discrepancies": [],
            },
            expect={
                "model": "deepseek-eval-offline",
                "fields": [{"name": "item", "quote_status": "verified", "value_in_quote": True}],
                "calculations": [{"name": "line 1", "status": "mismatch", "computed": "120.00"}],
                "warnings": [],
            },
        ),
        {"invoice.csv": invoice},
    )
    _write_case(
        tmp_path,
        "b-quotes",
        _base_case(
            "b-quotes",
            document="notes.txt",
            tool="verify_quotes",
            quotes=[{"quote": "Total due $50", "page": 1}, {"quote": "not present"}],
            expect={
                "results": [{"status": "verified", "match_count": 1}, {"status": "not_found", "match_count": 0}],
                "warnings": [],
            },
        ),
        {"notes.txt": "Invoice summary\nTotal due $50\n"},
    )
    _write_case(
        tmp_path,
        "c-read",
        _base_case(
            "c-read",
            document="notes.txt",
            tool="read_source",
            pages="1",
            expect={"pages": [1], "text_in_order": ["Line one", "Line two"], "warnings": []},
        ),
        {"notes.txt": "Line one\nLine two\n"},
    )

    out1, out2 = tmp_path / "run1.json", tmp_path / "run2.json"
    assert runner.main(["--json", str(out1)], cases_dir=tmp_path) == 0
    stdout = capsys.readouterr().out
    assert "PASS a-extract\nPASS b-quotes\nPASS c-read\n3 passed, 0 failed\n" == stdout
    assert runner.main(["--json", str(out2)], cases_dir=tmp_path) == 0

    raw1, raw2 = out1.read_bytes(), out2.read_bytes()
    assert raw1 == raw2
    text1 = raw1.decode("utf-8")
    assert str(tmp_path) not in text1
    assert not re.search(r"untrusted-document-[0-9a-f]{16}", text1)
    assert os.environ["DEEPSEEK_API_KEY"] == "sk-real-should-not-be-used"
    assert os.environ["DEEPSEEK_MODEL"] == "deepseek-real-should-not-be-inherited"


def test_verify_quotes_and_read_source_run_without_api_key(tmp_path, monkeypatch):
    seen_envs: list[tuple[str | None, str | None]] = []
    real_verify, real_read = server.verify_quotes, server.read_source

    async def spy_verify(*args, **kwargs):
        seen_envs.append((os.environ.get("DEEPSEEK_API_KEY"), os.environ.get("DEEPSEEK_MODEL")))
        return await real_verify(*args, **kwargs)

    async def spy_read(*args, **kwargs):
        seen_envs.append((os.environ.get("DEEPSEEK_API_KEY"), os.environ.get("DEEPSEEK_MODEL")))
        return await real_read(*args, **kwargs)

    monkeypatch.setenv("DEEPSEEK_API_KEY", "sk-caller-secret")
    monkeypatch.setenv("DEEPSEEK_MODEL", "caller-model")
    monkeypatch.setattr(server, "verify_quotes", spy_verify)
    monkeypatch.setattr(server, "read_source", spy_read)

    _write_case(
        tmp_path,
        "q",
        _base_case(
            "q",
            tool="verify_quotes",
            quotes=[{"quote": "hello"}],
            expect={"results": [{"status": "verified"}], "warnings": []},
        ),
        {"doc.txt": "hello"},
    )
    _write_case(tmp_path, "r", _base_case("r"), {"doc.txt": "hello"})
    assert runner.main([], cases_dir=tmp_path) == 0
    assert seen_envs == [(None, None), (None, None)]


def test_extract_document_replaces_caller_key_and_model_and_wraps_internal_errors(tmp_path, monkeypatch):
    seen_env: list[tuple[str | None, str | None]] = []
    real_extract = runner.extract.extract_document

    async def spy_extract(*args, **kwargs):
        seen_env.append((os.environ.get("DEEPSEEK_API_KEY"), os.environ.get("DEEPSEEK_MODEL")))
        return await real_extract(*args, **kwargs)

    monkeypatch.setenv("DEEPSEEK_API_KEY", "sk-real-secret")
    monkeypatch.setenv("DEEPSEEK_MODEL", "real-model")
    monkeypatch.setattr(runner.extract, "extract_document", spy_extract)

    _write_case(
        tmp_path,
        "env-check",
        _base_case(
            "env-check",
            tool="extract_document",
            mode="general",
            model_answer={"fields": [], "calculations": [], "discrepancies": []},
            expect={"fields": [], "warnings": []},
        ),
        {"doc.txt": "hello"},
    )
    assert runner.main(["env-check"], cases_dir=tmp_path) == 0
    assert seen_env == [("sk-eval-offline-dummy", "deepseek-eval-offline")]

    async def crash(*args, **kwargs):
        raise RuntimeError("CONFIDENTIAL_TEXT")

    monkeypatch.setattr(runner.extract, "extract_document", crash)
    _write_case(
        tmp_path,
        "internal-err",
        _base_case(
            "internal-err",
            tool="extract_document",
            mode="general",
            model_answer=None,
            expect={"error": "Internal error (RuntimeError)"},
        ),
        {"doc.txt": "hello"},
    )
    report = runner.run_cases(tmp_path, ["internal-err"])
    assert report["failed"] == 0
    assert "CONFIDENTIAL_TEXT" not in json.dumps(report)


def test_extract_document_zero_request_and_request_count_failures(tmp_path, capsys):
    # Blank PDF with model_answer null -> 0 requests -> PASS
    blank_dir = _write_case(
        tmp_path,
        "blank-pass",
        _base_case(
            "blank-pass",
            document="blank.pdf",
            tool="extract_document",
            mode="general",
            model_answer=None,
            expect={"pages_without_text": [1], "fields": [], "warnings": ["no text layer"]},
        ),
    )
    _make_blank_pdf(blank_dir / "blank.pdf")
    assert runner.main(["blank-pass"], cases_dir=tmp_path) == 0

    # Blank PDF with non-null model_answer -> expected 1 request, actual 0 -> FAIL
    blank_fail = _write_case(
        tmp_path,
        "blank-fail",
        _base_case(
            "blank-fail",
            document="blank.pdf",
            tool="extract_document",
            mode="general",
            model_answer={"fields": []},
            expect={"pages_without_text": [1], "warnings": ["no text layer"]},
        ),
    )
    _make_blank_pdf(blank_fail / "blank.pdf")
    assert runner.main(["blank-fail"], cases_dir=tmp_path) == 1
    out = capsys.readouterr().out
    assert "FAIL blank-fail" in out
    assert "$requests: expected 1, actual 0" in out

    # Text doc with model_answer null -> expected 0 requests, actual 1 -> FAIL
    _write_case(
        tmp_path,
        "unexpected-req",
        _base_case(
            "unexpected-req",
            document="doc.txt",
            tool="extract_document",
            mode="general",
            model_answer=None,
            expect={"error": "empty answer"},
        ),
        {"doc.txt": "some text"},
    )
    assert runner.main(["unexpected-req"], cases_dir=tmp_path) == 1
    out = capsys.readouterr().out
    assert "FAIL unexpected-req" in out
    assert "$requests: expected 0, actual 1" in out


def test_tool_without_result_or_error_fails(tmp_path, monkeypatch, capsys):
    async def nothing(*args, **kwargs):
        return None

    monkeypatch.setattr(server, "read_source", nothing)
    _write_case(tmp_path, "no-result", _base_case("no-result"), {"doc.txt": "hello"})
    assert runner.main(["no-result"], cases_dir=tmp_path) == 1
    assert "$result" in capsys.readouterr().out


def test_error_cases_match_server_user_messages(tmp_path):
    # finish_reason="length" -> DeepSeekError via server._safe_errors()
    _write_case(
        tmp_path,
        "cut-off",
        _base_case(
            "cut-off",
            document="doc.txt",
            tool="extract_document",
            mode="general",
            model_answer="{",
            finish_reason="length",
            expect={"error": "cut off at the output limit"},
        ),
        {"doc.txt": "Total $10"},
    )
    # Invalid JSON string from simulated model
    _write_case(
        tmp_path,
        "bad-model-json",
        _base_case(
            "bad-model-json",
            document="doc.txt",
            tool="extract_document",
            mode="general",
            model_answer="not json",
            expect={"error": "invalid JSON"},
        ),
        {"doc.txt": "Total $10"},
    )
    # Pre-API DocumentError (invalid page range, 0 requests)
    _write_case(
        tmp_path,
        "bad-pages",
        _base_case(
            "bad-pages",
            document="doc.txt",
            tool="extract_document",
            mode="general",
            pages="99",
            model_answer=None,
            expect={"error": "page"},
        ),
        {"doc.txt": "Total $10"},
    )
    # Unexpected error when expecting success -> exit 1
    _write_case(
        tmp_path,
        "unexpected-err",
        _base_case("unexpected-err", tool="read_source", pages="99", expect={"warnings": []}),
        {"doc.txt": "hello"},
    )
    assert runner.main(["cut-off", "bad-model-json", "bad-pages"], cases_dir=tmp_path) == 0
    assert runner.main(["unexpected-err"], cases_dir=tmp_path) == 1


def test_include_context_forwarding_and_unsupported_handling(tmp_path, monkeypatch):
    _write_case(
        tmp_path,
        "ctx-case",
        _base_case(
            "ctx-case",
            tool="verify_quotes",
            quotes=[{"quote": "hello"}],
            include_context=True,
            expect={"results": [{"status": "verified", "context_passed": True}], "warnings": []},
        ),
        {"doc.txt": "hello"},
    )

    async def fake_verify(path: str, quotes: list[server.Quote], include_context: bool = False):
        return {"results": [{"status": "verified", "context_passed": include_context}], "warnings": []}

    monkeypatch.setattr(server, "verify_quotes", fake_verify)
    assert runner.main(["ctx-case"], cases_dir=tmp_path) == 0

    async def legacy_verify(path: str, quotes: list[server.Quote]):
        return {"results": [{"status": "verified"}], "warnings": []}

    monkeypatch.setattr(server, "verify_quotes", legacy_verify)
    assert runner.main(["ctx-case"], cases_dir=tmp_path) == 1


def test_cli_subprocess_wrong_usage_exits_2():
    done = subprocess.run([sys.executable, str(RUN_PATH), "--not-a-flag"], capture_output=True, text=True, timeout=30)
    assert done.returncode == 2


def test_runner_does_not_log_deepseek_api_address(tmp_path, caplog, capsys):
    _write_case(
        tmp_path,
        "silent-http",
        _base_case(
            "silent-http",
            tool="extract_document",
            mode="general",
            model_answer={"fields": [], "calculations": [], "discrepancies": []},
            expect={"fields": [], "warnings": []},
        ),
        {"doc.txt": "Total $10"},
    )
    with caplog.at_level(logging.INFO):
        assert runner.main(["silent-http"], cases_dir=tmp_path) == 0
    captured = capsys.readouterr()
    assert "api.deepseek.com" not in caplog.text
    assert "api.deepseek.com" not in captured.out
    assert "api.deepseek.com" not in captured.err

    # Also verify via a fresh subprocess with root INFO logging enabled (like CLI runs after mcp import).
    script = (
        f"import importlib.util, logging; from pathlib import Path; "
        f"logging.basicConfig(level=logging.INFO); "
        f"spec = importlib.util.spec_from_file_location('r', {str(RUN_PATH)!r}); "
        f"m = importlib.util.module_from_spec(spec); spec.loader.exec_module(m); "
        f"raise SystemExit(m.main(['silent-http'], cases_dir=Path({str(tmp_path)!r})))"
    )
    done = subprocess.run([sys.executable, "-c", script], capture_output=True, text=True, timeout=30)
    assert done.returncode == 0
    assert "api.deepseek.com" not in done.stdout
    assert "api.deepseek.com" not in done.stderr


# --- CI coverage of all golden cases in evals/cases -------------------------


def _assert_all_cases_pass(cases_dir: Path) -> None:
    assert cases_dir.is_dir(), f"Missing golden cases directory: {cases_dir}"
    report = runner.run_cases(cases_dir)
    assert report["total"] > 0, f"{cases_dir} contains no golden cases"
    failures = [item for item in report["cases"] if not item["passed"]]
    assert not failures, json.dumps(failures, indent=2)


def test_golden_cases_helper_on_temporary_dirs(tmp_path):
    # Fails when missing
    with pytest.raises(AssertionError):
        _assert_all_cases_pass(tmp_path / "missing")

    # Fails when empty
    empty = tmp_path / "empty"
    empty.mkdir()
    with pytest.raises(runner.InvalidCaseError):
        _assert_all_cases_pass(empty)

    # Passes when populated with valid passing cases
    populated = tmp_path / "populated"
    _write_case(populated, "ok", _base_case("ok"), {"doc.txt": "hello"})
    _assert_all_cases_pass(populated)

    # Fails when a case fails
    _write_case(
        populated,
        "bad",
        _base_case("bad", expect={"text_in_order": ["not here"], "warnings": []}),
        {"doc.txt": "hello"},
    )
    with pytest.raises(AssertionError):
        _assert_all_cases_pass(populated)


def test_golden_cases():
    """Run every golden case in evals/cases; fails if evals/cases is missing, empty, invalid, or failing."""
    _assert_all_cases_pass(runner.CASES_DIR)
