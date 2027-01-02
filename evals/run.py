"""Offline evaluation runner for deepseek-vision golden cases."""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import os
import re
import sys
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

import httpx2
from mcp.server.mcpserver.exceptions import ToolError

from deepseek_vision import extract, server

SCHEMA_VERSION = 1
CASES_DIR = Path(__file__).resolve().parent / "cases"
VALID_MODES = frozenset(extract.MODE_FOCUS)
BASE_KEYS = frozenset({"schema_version", "id", "title", "category", "provenance", "document", "tool", "expect"})
TOOL_KEYS: dict[str, tuple[frozenset[str], frozenset[str]]] = {
    "extract_document": (frozenset({"mode", "model_answer"}), frozenset({"pages", "finish_reason"})),
    "verify_quotes": (frozenset({"quotes"}), frozenset({"include_context"})),
    "read_source": (frozenset(), frozenset({"pages"})),
}
PROVENANCE_REQUIRED = frozenset({"kind", "license", "note"})
PROVENANCE_ALLOWED = PROVENANCE_REQUIRED | {"source"}
_UNTRUSTED_TAG = re.compile(r"<(/?)untrusted-document-[0-9a-f]{16}>")
_MISSING = "<missing>"


class InvalidCaseError(ValueError):
    """Raised when a case file, folder, or CLI case selection is invalid."""


def _require(condition: bool, message: str) -> None:
    if not condition:
        raise InvalidCaseError(message)


def _check_keys(prefix: str, obj: dict[str, Any], required: frozenset[str], allowed: frozenset[str]) -> None:
    _require(not (missing := sorted(required - obj.keys())), f"{prefix} missing key(s): {', '.join(missing)}")
    _require(not (unknown := sorted(obj.keys() - allowed)), f"{prefix} unknown key(s): {', '.join(unknown)}")


def _nonempty_str(value: Any) -> bool:
    return isinstance(value, str) and bool(value.strip())


def _scrub(value: Any) -> Any:
    if isinstance(value, str):
        return _UNTRUSTED_TAG.sub(r"<\1untrusted-document-REDACTED>", value)
    if isinstance(value, list):
        return [_scrub(item) for item in value]
    if isinstance(value, dict):
        return {k: _scrub(v) for k, v in value.items()}
    return value


def validate_case(case_dir: Path) -> dict[str, Any]:
    """Load and strictly validate ``case_dir / 'case.json'`` against schema version 1."""
    cid, root = case_dir.name, case_dir.resolve()

    def check(condition: bool, message: str) -> None:
        _require(condition, f"{cid}: {message}")

    case_file = case_dir / "case.json"
    check(case_file.is_file() and case_file.resolve().is_relative_to(root), "missing case.json")
    try:
        data = json.loads(case_file.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise InvalidCaseError(f"{cid}: invalid JSON in case.json ({exc})") from None
    check(isinstance(data, dict), "case.json must be a JSON object")

    tool = data.get("tool")
    check(isinstance(tool, str) and tool in TOOL_KEYS, f"tool must be one of {', '.join(sorted(TOOL_KEYS))}")
    tool_req, tool_opt = TOOL_KEYS[tool]
    _check_keys(f"{cid}:", data, BASE_KEYS | tool_req, BASE_KEYS | tool_req | tool_opt)

    check(type(data["schema_version"]) is int and data["schema_version"] == SCHEMA_VERSION, "schema_version must be 1")
    check(data["id"] == cid, f"id must equal folder name {cid!r}")
    for field in ("title", "category"):
        check(_nonempty_str(data[field]), f"{field} must be a non-empty string")

    prov = data["provenance"]
    check(isinstance(prov, dict), "provenance must be an object")
    _check_keys(f"{cid}: provenance", prov, PROVENANCE_REQUIRED, PROVENANCE_ALLOWED)
    for key, val in prov.items():
        check(_nonempty_str(val), f"provenance.{key} must be a non-empty string")

    doc = data["document"]
    check(_nonempty_str(doc) and "://" not in doc and "\x00" not in doc and "\\" not in doc, "invalid document path")
    doc_rel = Path(doc)
    check(not doc_rel.is_absolute() and ".." not in doc_rel.parts, "document must stay inside case folder")
    doc_path = (case_dir / doc_rel).resolve(strict=False)
    check(doc_path.is_relative_to(root) and doc_path.is_file(), f"document file not found inside case folder: {doc}")

    if data.get("pages") is not None:
        check(isinstance(data["pages"], str), "pages must be a string or null")

    if tool == "extract_document":
        check(isinstance(data["mode"], str) and data["mode"] in VALID_MODES, "invalid mode")
        ans = data["model_answer"]
        check(ans is None or isinstance(ans, (dict, str)), "model_answer must be object, string, or null")
        if "finish_reason" in data:
            check(_nonempty_str(data["finish_reason"]), "finish_reason must be a non-empty string")
    elif tool == "verify_quotes":
        check(isinstance(data["quotes"], list), "quotes must be a list")
        for idx, item in enumerate(data["quotes"]):
            check(isinstance(item, dict), f"quotes[{idx}] must be an object")
            _check_keys(f"{cid}: quotes[{idx}]", item, frozenset({"quote"}), frozenset({"quote", "page"}))
            check(isinstance(item["quote"], str), f"quotes[{idx}].quote must be a string")
            if item.get("page") is not None:
                check(type(item["page"]) is int, f"quotes[{idx}].page must be an integer or null")
        if "include_context" in data:
            check(type(data["include_context"]) is bool, "include_context must be a boolean")

    expect = data["expect"]
    check(isinstance(expect, dict) and bool(expect), "expect must be a non-empty object")
    if "error" in expect:
        check(
            set(expect) == {"error"} and _nonempty_str(expect["error"]), "expect.error must be a non-empty string alone"
        )
    else:
        check("warnings" in expect, "expect.warnings is required unless expect.error is set")
        warnings = expect["warnings"]
        check(isinstance(warnings, list) and all(_nonempty_str(w) for w in warnings), "expect.warnings must be strings")
        if "text_in_order" in expect:
            check(tool == "read_source", "expect.text_in_order is only valid for read_source")
            tio = expect["text_in_order"]
            check(
                isinstance(tio, list) and bool(tio) and all(_nonempty_str(s) for s in tio),
                "invalid expect.text_in_order",
            )
    return data


def discover_cases(cases_dir: Path, case_ids: list[str] | None = None) -> list[dict[str, Any]]:
    """Find and validate selected (or all) cases under ``cases_dir``."""
    _require(cases_dir.is_dir(), f"Cases directory not found: {cases_dir.name}")
    if case_ids:
        dirs = []
        for cid in dict.fromkeys(case_ids):
            _require(
                _nonempty_str(cid) and Path(cid).name == cid and cid != ".." and "\\" not in cid,
                f"Invalid case id: {cid!r}",
            )
            target = cases_dir / cid
            _require(target.is_dir(), f"Case not found: {cid}")
            dirs.append(target)
    else:
        dirs = sorted(entry for entry in cases_dir.iterdir() if entry.is_dir() and not entry.name.startswith("."))
        _require(bool(dirs), f"No evaluation cases found in {cases_dir.name}")
    return [validate_case(case_dir) for case_dir in dirs]


def compare_expect(expect: dict[str, Any], actual: dict[str, Any]) -> list[dict[str, Any]]:
    """Compare a non-error ``expect`` object against a tool result dict."""
    diffs: list[dict[str, Any]] = []

    def add(path: str, expected: Any, got: Any) -> None:
        diffs.append({"path": path, "expected": expected, "actual": _scrub(got)})

    def walk(path: str, expected: Any, got: Any) -> None:
        if isinstance(expected, dict):
            if not isinstance(got, dict):
                add(path, expected, got)
                return
            for key, exp_val in expected.items():
                subpath = f"{path}.{key}"
                add(subpath, exp_val, _MISSING) if key not in got else walk(subpath, exp_val, got[key])
        elif isinstance(expected, list):
            if not isinstance(got, list) or len(got) != len(expected):
                add(path, expected, got)
                return
            for idx, (exp_item, act_item) in enumerate(zip(expected, got)):
                walk(f"{path}[{idx}]", exp_item, act_item)
        elif (type(expected) is bool) != (type(got) is bool) or expected != got:
            add(path, expected, got)

    for key, exp_val in expect.items():
        if key == "warnings":
            act_warnings = actual.get("warnings", _MISSING)
            if not isinstance(act_warnings, list) or len(act_warnings) != len(exp_val):
                add("warnings", exp_val, act_warnings)
            else:
                for idx, (e_text, a_text) in enumerate(zip(exp_val, act_warnings)):
                    if not isinstance(a_text, str) or e_text not in a_text:
                        add(f"warnings[{idx}]", e_text, a_text)
        elif key == "text_in_order":
            text = actual.get("text")
            if not isinstance(text, str):
                add("text_in_order", exp_val, text)
                continue
            pos = 0
            for idx, needle in enumerate(exp_val):
                found = text.find(needle, pos)
                if found == -1:
                    note = "not found after previous match" if text.find(needle) != -1 else "not found in text"
                    add(f"text_in_order[{idx}]", needle, note)
                    break
                pos = found + len(needle)
        elif key not in actual:
            add(key, exp_val, _MISSING)
        else:
            walk(key, exp_val, actual[key])
    return diffs


@contextmanager
def _isolated_env(cases_dir: Path, tool: str) -> Iterator[None]:
    keys = ("DEEPSEEK_VISION_ROOT", "DEEPSEEK_API_KEY", "DEEPSEEK_MODEL")
    saved = {key: os.environ.get(key) for key in keys}
    http_logger = logging.getLogger("httpx2")
    saved_level = http_logger.level
    try:
        http_logger.setLevel(logging.WARNING)
        os.environ["DEEPSEEK_VISION_ROOT"] = str(cases_dir.resolve())
        if tool == "extract_document":
            os.environ["DEEPSEEK_API_KEY"] = "sk-eval-offline-dummy"
            os.environ["DEEPSEEK_MODEL"] = "deepseek-eval-offline"
        else:
            os.environ.pop("DEEPSEEK_API_KEY", None)
            os.environ.pop("DEEPSEEK_MODEL", None)
        yield
    finally:
        http_logger.setLevel(saved_level)
        for key, val in saved.items():
            os.environ.pop(key, None) if val is None else os.environ.__setitem__(key, val)


async def run_case(case: dict[str, Any], cases_dir: Path) -> dict[str, Any]:
    """Execute one validated case offline and return its deterministic result record."""
    tool = case["tool"]
    rel_path = (Path(case["id"]) / case["document"]).as_posix()
    requests, result, error, diffs = 0, None, None, []

    with _isolated_env(cases_dir, tool):
        try:
            if tool == "extract_document":

                def handler(request: httpx2.Request) -> httpx2.Response:
                    nonlocal requests
                    requests += 1
                    ans = case["model_answer"]
                    content = "" if ans is None else (ans if isinstance(ans, str) else json.dumps(ans))
                    choice = {"message": {"content": content}, "finish_reason": case.get("finish_reason", "stop")}
                    return httpx2.Response(200, json={"model": "deepseek-eval-offline", "choices": [choice]})

                with server._safe_errors():
                    result = await extract.extract_document(
                        rel_path, case["mode"], case.get("pages"), transport=httpx2.MockTransport(handler)
                    )
            elif tool == "verify_quotes":
                quotes = [server.Quote(**item) for item in case["quotes"]]
                kwargs = {"include_context": case["include_context"]} if "include_context" in case else {}
                try:
                    result = await server.verify_quotes(rel_path, quotes, **kwargs)
                except TypeError as exc:
                    diffs.append({"path": "error", "expected": None, "actual": f"TypeError: {exc}"})
            elif tool == "read_source":
                result = await server.read_source(rel_path, case.get("pages"))
        except ToolError as exc:
            error = str(exc)

    if tool == "extract_document":
        expected_requests = 0 if case["model_answer"] is None else 1
        if requests != expected_requests:
            diffs.append({"path": "$requests", "expected": expected_requests, "actual": requests})

    expect = case["expect"]
    if not diffs or tool == "extract_document":
        if "error" in expect:
            if error is None or expect["error"] not in error:
                diffs.append({"path": "error", "expected": expect["error"], "actual": _scrub(error)})
        elif error is not None:
            diffs.append({"path": "error", "expected": None, "actual": _scrub(error)})
        elif result is None:
            diffs.append({"path": "$result", "expected": "a result or an error", "actual": None})
        else:
            diffs.extend(compare_expect(expect, result))

    return {"id": case["id"], "category": case["category"], "tool": tool, "passed": not diffs, "differences": diffs}


def run_cases(cases_dir: Path = CASES_DIR, case_ids: list[str] | None = None) -> dict[str, Any]:
    """Discover, validate, and run cases offline, returning a deterministic report dict."""
    cases = discover_cases(cases_dir, case_ids)

    async def _run_all() -> list[dict[str, Any]]:
        return [await run_case(case, cases_dir) for case in cases]

    results = asyncio.run(_run_all())
    passed = sum(1 for item in results if item["passed"])
    return {
        "schema_version": SCHEMA_VERSION,
        "passed": passed,
        "failed": len(results) - passed,
        "total": len(results),
        "cases": results,
    }


def main(argv: list[str] | None = None, *, cases_dir: Path = CASES_DIR) -> int:
    parser = argparse.ArgumentParser(description="Run offline deepseek-vision evaluation cases.")
    parser.add_argument("case_ids", nargs="*", help="Optional case IDs to run (defaults to all cases).")
    parser.add_argument("--json", dest="json_path", type=Path, help="Write deterministic JSON results to FILE.")
    try:
        args = parser.parse_args(argv)
    except SystemExit as exc:
        return exc.code if isinstance(exc.code, int) else 2

    try:
        report = run_cases(cases_dir, args.case_ids or None)
    except InvalidCaseError as exc:
        print(f"INVALID: {exc}", file=sys.stderr)
        return 2

    for item in report["cases"]:
        print(f"{'PASS' if item['passed'] else 'FAIL'} {item['id']}")
        for diff in item["differences"]:
            exp, act = json.dumps(diff["expected"], ensure_ascii=False), json.dumps(diff["actual"], ensure_ascii=False)
            print(f"  {diff['path']}: expected {exp}, actual {act}")
    print(f"{report['passed']} passed, {report['failed']} failed")

    if args.json_path is not None:
        try:
            args.json_path.parent.mkdir(parents=True, exist_ok=True)
            args.json_path.write_text(json.dumps(report, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
        except OSError as exc:
            print(f"ERROR: could not write JSON output: {exc}", file=sys.stderr)
            return 2

    return 0 if report["failed"] == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
