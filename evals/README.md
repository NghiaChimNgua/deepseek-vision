# Offline Evaluations

`evals/run.py` runs golden cases in `evals/cases/` against the real tool functions of `deepseek-vision` (`extract.extract_document`, `server.verify_quotes`, and `server.read_source`). Every DeepSeek answer is simulated in-process and no request leaves the computer.

## What this measures (and does not measure)

**What it measures:**
- Document parsing and text/part extraction across formats (PDF, Office, HTML, CSV, Markdown, text).
- Local quote verification (`verify_quotes` and `extract_document`'s quote checking).
- Local number parsing and arithmetic recomputation (`match`, `mismatch`, `unverifiable`).
- Warnings and user-facing error messages (as seen by an MCP host through `server._safe_errors()`).

**What it does NOT measure:**
- **How well DeepSeek reads documents.** For `extract_document` cases, the DeepSeek answer (`model_answer`) is simulated by hand and delivered in-process through `httpx2.MockTransport` — no request leaves the computer and no money is spent. This runner does not evaluate prompt quality, model accuracy, or live API behavior, and it intentionally has no live mode.

## How to run

Run all cases in `evals/cases/`:

```bash
uv run python evals/run.py
```

Run specific cases by ID:

```bash
uv run python evals/run.py trade-line-arithmetic html-nested-table
```

Write deterministic, machine-readable JSON results:

```bash
uv run python evals/run.py --json eval-results.json
```

Run via pytest (included in CI):

```bash
uv run pytest tests/test_evals.py
```

### Exit codes

- `0`: all selected cases passed.
- `1`: one or more cases failed (stdout prints one `PASS <id>` / `FAIL <id>` line per case, plus `path`, `expected`, and `actual` for every difference).
- `2`: an invalid case (schema error, missing/escaping document, empty/missing `evals/cases/`) or invalid CLI usage.

### Offline and determinism guarantees

- `DEEPSEEK_VISION_ROOT` is set to the cases directory for every case.
- For `extract_document`, any real `DEEPSEEK_API_KEY` is replaced with a dummy value and `DEEPSEEK_MODEL` is not inherited; every HTTP call goes through `httpx2.MockTransport`. The case fails if the request count differs from `0` (when `model_answer` is `null`) or `1` (otherwise).
- For `verify_quotes` and `read_source`, both `DEEPSEEK_API_KEY` and `DEEPSEEK_MODEL` are unset so the tools are verified to run with no key at all.
- Two runs produce byte-identical `--json` output: no timestamps, random IDs, or absolute paths are emitted.

## Schema (version 1)

Each case lives in its own directory `evals/cases/<id>/` containing `case.json` and the document file next to it.

```json
{
  "schema_version": 1,
  "id": "sample-line-amount",
  "title": "One wrong line amount",
  "category": "trade_docs",
  "provenance": {
    "kind": "synthetic",
    "license": "MIT",
    "note": "Invented goods and amounts"
  },
  "document": "invoice.csv",
  "tool": "extract_document",
  "mode": "trade_docs",
  "pages": null,
  "model_answer": {
    "fields": [],
    "calculations": [
      {
        "name": "line 1",
        "operation": "product",
        "operands": [
          {"value": "15", "page": 1, "quote": "Flange | 15 | 8.00 | 140.00"},
          {"value": "8.00", "page": 1, "quote": "Flange | 15 | 8.00 | 140.00"}
        ],
        "result": {"value": "140.00", "page": 1, "quote": "Flange | 15 | 8.00 | 140.00"}
      }
    ],
    "discrepancies": []
  },
  "expect": {
    "calculations": [{"name": "line 1", "status": "mismatch", "computed": "120.00"}],
    "warnings": []
  }
}
```

With this `invoice.csv`, the example passes:

```csv
Item,Qty,Unit price,Amount
Flange,15,8.00,140.00
```

Unknown keys, missing required keys, wrong types, or missing/escaping documents are rejected as **invalid cases** (exit `2`), not failed cases.

### Common keys (all tools)

- `schema_version` (`1`, required): schema version integer.
- `id` (non-empty string, required): must match the folder name.
- `title` (non-empty string, required): short human description.
- `category` (non-empty string, required): grouping label (not restricted to modes; use `finance`, `contract`, `trade_docs`, `layout`, `html`, or `quote_context`).
- `provenance` (object, required): `kind`, `license`, `note` (required non-empty strings), and optional `source` (non-empty string). No other keys.
- `document` (non-empty string, required): relative path to an existing file inside `evals/cases/<id>/`. URLs, absolute paths, `..`, symlinks leaving the case folder, and missing files are invalid (even for `error` cases).
- `tool` (required): `"extract_document"`, `"verify_quotes"`, or `"read_source"`.
- `expect` (non-empty object, required): expected result or expected error.

### Tool-specific keys

- **`extract_document`**:
  - `mode` (required): `"finance"`, `"contract"`, `"trade_docs"`, or `"general"`.
  - `model_answer` (required): JSON object (serialized as the simulated response content), raw string (sent verbatim, e.g. to test invalid/empty JSON or truncated output), or `null` (expects **0** DeepSeek requests, e.g. blank pages or pre-API errors; any non-null value expects **1** request).
  - `pages` (optional): page selector string (e.g. `"1-3,7"`) or `null`.
  - `finish_reason` (optional): non-empty string, defaults to `"stop"` (e.g. `"length"` to simulate output truncation).
- **`verify_quotes`**:
  - `quotes` (required): list of `{"quote": "..."}` objects with optional `"page": int | null` (no other keys, matching `server.Quote`).
  - `include_context` (optional): boolean, passed to `server.verify_quotes` only when present in the case.
  - `pages` is not allowed.
- **`read_source`**:
  - `pages` (optional): page selector string or `null`.

### Comparison rules for `expect`

- **`error` (alone)**: `{"error": "<substring>"}` with no other keys. The tool must raise a `ToolError` whose message contains the given substring.
- **Otherwise**, `warnings` is required (a list of non-empty expected substrings; use `[]` when no warnings are expected):
  - **Object**: every listed key must exist in the tool result and match; unlisted keys are ignored.
  - **List**: exact same length and order, compared element by element (`[]` requires an empty list).
  - **`warnings`**: exact same length and order; each expected string must be a substring of the actual warning at that index.
  - **`text_in_order`** (`read_source` only): non-empty list of non-empty strings that must appear sequentially (in order, non-overlapping) in `result["text"]`.
  - **Other values**: exact equality (with JSON booleans distinct from integers).

## How to add a case

1. Prepare a small synthetic document or one whose license allows redistribution. Do not include private names, addresses, or confidential files.
2. Create a folder `evals/cases/<case-id>/` and put the document file inside it.
3. Add `evals/cases/<case-id>/case.json` following the schema above (`id` must equal `<case-id>`, and `expect` must state `warnings` explicitly unless expecting `error`).
4. Run your case and check for clean output:
   ```bash
   uv run python evals/run.py <case-id>
   ```
5. Verify the full eval test suite passes:
   ```bash
   uv run pytest tests/test_evals.py
   ```
