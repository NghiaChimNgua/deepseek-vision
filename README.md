# deepseek-vision

A small MCP server (stdio) that lets an AI host pull evidence out of PDFs cheaply. DeepSeek reads the text layer; the server then checks every quote and recalculates every total locally. The host can view scanned pages as images.

## Install

Requires Python 3.11+ and [uv](https://docs.astral.sh/uv/).

```sh
git clone https://github.com/NghiaChimNgua/deepseek-vision.git
cd deepseek-vision
uv sync
```

## Configure

| Environment variable | Needed for | Meaning |
|---|---|---|
| `DEEPSEEK_VISION_ROOT` | all tools | Only PDFs inside this folder can be opened |
| `DEEPSEEK_API_KEY` | `extract_document` | Your DeepSeek API key |
| `DEEPSEEK_MODEL` | `extract_document` | A model name from [DeepSeek's model list](https://api-docs.deepseek.com/quick_start/pricing). There is no default |

**Claude Code**

```sh
claude mcp add deepseek-vision \
  --env DEEPSEEK_VISION_ROOT=/path/to/documents \
  --env DEEPSEEK_API_KEY=your-key \
  --env DEEPSEEK_MODEL=model-name \
  -- uv run --directory /path/to/deepseek-vision deepseek-vision
```

**Claude Desktop** (`claude_desktop_config.json`) and other hosts that use the common `mcpServers` JSON:

```json
{
  "mcpServers": {
    "deepseek-vision": {
      "command": "uv",
      "args": ["run", "--directory", "/path/to/deepseek-vision", "deepseek-vision"],
      "env": {
        "DEEPSEEK_VISION_ROOT": "/path/to/documents",
        "DEEPSEEK_API_KEY": "your-key",
        "DEEPSEEK_MODEL": "model-name"
      }
    }
  }
}
```

If the host cannot find `uv`, use its full path. A long extraction can take up to 5 minutes, so raise the host's tool timeout if it is shorter.

## Tools

Paths are absolute or relative to the root. Pages start at 1 and are written like `"1-3,7"`; omit `pages` for all of them.

### `extract_document(path, mode="general", pages=None)`

Modes: `finance`, `contract`, `trade_docs`, `general`. This is the only tool that calls DeepSeek.

```json
{"path": "invoice.pdf", "mode": "finance", "pages": "1-2"}
```

```json
{
  "document": "invoice.pdf", "mode": "finance", "page_count": 2,
  "pages": [1, 2], "pages_without_text": [2],
  "fields": [{"name": "total", "value": "$1,350.50", "page": 1, "quote": "Total due $1,350.50",
              "quote_status": "verified", "value_in_quote": true}],
  "calculations": [{"name": "total", "operation": "sum", "operands": ["..."], "stated": {"...": "..."},
                    "computed": "1250.50", "status": "mismatch"}],
  "discrepancies": [{"source": "computed", "description": "...", "evidence": ["..."]}],
  "warnings": ["Some pages have no text layer ..."],
  "model": "model-name",
  "usage": {"prompt_tokens": 900, "completion_tokens": 200, "total_tokens": 1100}
}
```

- `quote_status`: `verified`, `wrong_page` (see `found_on_pages`), `not_found` or `no_text`. Rely only on `verified` items.
- `value_in_quote`: `false` means the value is not written literally in its quote, so check it. This includes a currency sign that the model added (`$ 24,972` from `24,972`), but the warning does not count a value if that is the only difference.
- Values are as printed, not converted. In `finance` mode, DeepSeek is asked to report each stated unit, such as "in millions", in its own field; apply it to the amounts yourself.
- Calculation `status`: `match`, `mismatch`, or `unverifiable` when a number is missing from its verified quote or its format is ambiguous.
- Discrepancy `source`: `computed` was found by local arithmetic; `model` is DeepSeek's suggestion.

### `render_contact_sheet(path, pages=None)`

Returns one PNG with up to 20 labelled page thumbnails. Example: `{"path": "scan.pdf", "pages": "1-12"}`.

### `render_page_zoom(path, page, dpi=200)`

Returns one page as a PNG, at 72 to 400 dpi. Example: `{"path": "scan.pdf", "page": 3, "dpi": 300}`.

### `verify_quotes(path, quotes)`

```json
{"path": "invoice.pdf", "quotes": [{"quote": "Total due $1,350.50", "page": 1}]}
```

```json
{
  "document": "invoice.pdf", "page_count": 2, "pages_without_text": [2],
  "results": [{"quote": "Total due $1,350.50", "status": "verified", "claimed_page": 1,
               "match_count": 1, "matches": [{"page": 1, "start": 45, "end": 64}]}]
}
```

## Privacy

`extract_document` sends the text of the selected pages to DeepSeek. Do not use it on documents you may not share with them. The other tools run locally, but their results go to your AI host. The server does not log keys or document text. It keeps the text of recently checked pages in memory until it exits.

## Limitations

- No OCR. Scanned pages have no text to extract or verify; use the render tools.
- A verified quote proves that the words are on the page. It does not prove that DeepSeek understood them, found everything, or kept a governing "not" or "except" just outside the quote. Text that is invisible on the page also counts.
- Field names and descriptions come from DeepSeek unchecked.
- Each call reads one PDF. To compare related documents, such as an invoice and its packing list, merge them into one PDF first.
- A quote cannot cross a page break. `verify_quotes` accepts at most 200 quotes per call and 2,000 characters per quote, and returns at most 20 matches per quote (with `match_count` giving the total).
- Two-column pages can be read in mixed order, which breaks quotes that span lines. Check them with `render_page_zoom`.
- A quote that leaves out a leading or trailing minus sign or accounting brackets of its amount is usually `not_found` (quote `($500.00)`, not `$500.00`). Deliberate exceptions are bracketed rates (`(8%)`), plain counts before a lowercase word (`thirty (30) days`), ranges (`10 - 100`), and list bullets (`- 500 units`).
- Each PDF is read and rendered in a separate process that is stopped with an error after 20 seconds or 1 GB of memory. On Windows, only the time limit applies. Calls wait for each other, so parallel calls on slow files take longer. The limits do not protect against an unknown security hole in PDFium.
- A PDF is refused, never truncated, if one selected page has more than 200,000 characters of text, or all selected pages together more than 20 million. Leave out the long page or select fewer pages. `verify_quotes` always reads all pages, so there you must remove the page from the PDF or split the PDF.
- Matching quotes runs in the server and has no time or memory limit of its own. In tests with 13 to 20 million characters, checking one quote took 11 to 25 seconds; many quotes on a long PDF can take about a minute or more. Ordinary PDFs of that size used up to about 450 MB of server memory. A hostile PDF within the limits can still use 1.5 GB or more, and take a minute for one quote.
- A `match` covers only the numbers the model cited. A missing line item can cause a false `mismatch`.
- Numbers use `1,234.56` notation. Ambiguous forms such as `1.234`, `1.234,56`, `1 234`, `1.2 million` and a bracketed rate like `(8%)` are reported as `unverifiable`.
- A number is also `unverifiable` when the text next to it is unrecognized or doubtful, such as `200.00 -` or `— $500.00`.
- So is a sum or difference that mixes currencies, mixes percentages with amounts, or cites the same printed number twice.
- A difference whose deductions are all printed as negatives is checked, and reported, as a `sum`. If deductions mix negative and positive signs, or if only the literal subtraction fits, it is `unverifiable`.
- A small `mismatch` may only be rounding of the printed values; its description then says so.
- If a PDF's text layer stores a superscript as an ordinary digit, `10²` reads as `102`. Check such values with `render_page_zoom`.
- One request accepts up to 200,000 characters. Larger selections are refused, never truncated.
- DeepSeek's answer has a maximum length (32,768 tokens). Four pages of dense financial statements used about three quarters of it, so read long statements about four pages per call. A cut-off answer gives an error, but the request is still charged.
- Failed requests are not retried, because a retry can cost money. DeepSeek's thinking mode is turned off to limit cost.

## Tests

```sh
uv run pytest
```

The automated tests use mocked responses, block network access and never call the DeepSeek API. Separately, all four modes were tried by hand against the live API (`deepseek-flash`, December 2026) with a few short synthetic PDFs. One public document each was also tried in `finance` (Apple financial statements), `contract` (UN general conditions, 4 pages) and `general` (a Federal Reserve statement) mode, and every extracted value was correct; `trade_docs` was tried only with synthetic PDFs. The finance instructions about stated units and about periods in names both worked in a live request on the Apple statements.
