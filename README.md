# deepseek-vision

An MCP server (stdio) that lets an AI host find, read and check documents cheaply. Give it a file, a folder or a URL. It finds the documents, turns each into numbered parts of text, and remembers where every piece came from. DeepSeek can then extract the facts; the server checks every quote and recalculates every total locally.

```text
path | folder | URL ─► find and identify ─► numbered parts of text ─► DeepSeek ─► quotes and totals checked locally
                       (URL: Crawl4AI)      (PDF pages, slides, sheets, ...)       (page, cell, paragraph, source)
```

Typical uses:

- Extract the amounts, dates and clauses of an invoice, contract or financial statement, and see for each one whether its quote is really in the document.
- Recalculate the totals that DeepSeek finds in a workbook or invoice, and report the ones that do not add up.
- List the documents of a website or folder, and read them without DeepSeek.

| Format | One "page" is | Locations of a quote |
|---|---|---|
| PDF | a page | page and character offsets |
| DOCX | a run of paragraphs | paragraph, table cell, header, footnote, endnote |
| XLSX | a worksheet, or a part of a long one | cell, with its formula and number format |
| PPTX | a slide | shape, table cell, chart value, notes |
| HTML, web page | a run of blocks | heading and element |
| CSV, TSV | a run of rows | row and column |
| Markdown, TXT | a run of lines | line |

## Install

Requires Python 3.11 or newer and [uv](https://docs.astral.sh/uv/). The `web` extra needs Python 3.11 to 3.14; uv uses 3.13 here.

Tested on Ubuntu 26.04 (`ubuntu-latest`) with Python 3.11.16 and 3.13, on every change, and by hand on macOS (Apple silicon) with Python 3.11, 3.12, 3.13 and 3.14. Windows was not tested, and some parts are likely to fail there.

```sh
git clone https://github.com/leclercdriveroftheyear/deepseek-vision.git
cd deepseek-vision
uv sync                # local files
uv sync --extra web    # local files and URLs (about 600 MB)
```

Only pages that need JavaScript (`render_js`) also need a browser:

```sh
uv run --extra web playwright install chromium
```

On Linux the browser needs unprivileged user namespaces for its sandbox (on Ubuntu 24.04: `sudo sysctl -w kernel.apparmor_restrict_unprivileged_userns=0`); this server never switches the sandbox off.

To update, run `git pull` and the same `uv sync` command again. The package is not on PyPI, so do not install it from there.

## Configure

| Environment variable | Needed for | Meaning |
|---|---|---|
| `DEEPSEEK_VISION_ROOT` | local files | Only files inside this folder can be opened |
| `DEEPSEEK_API_KEY` | `extract_document` | Your DeepSeek API key |
| `DEEPSEEK_MODEL` | `extract_document` | A model name from [DeepSeek's model list](https://api-docs.deepseek.com/quick_start/pricing). There is no default |
| `DEEPSEEK_VISION_PRIVATE_HOSTS` | optional | Private addresses that may be crawled, as exact `host:port` pairs, such as `127.0.0.1:8080`. Empty by default |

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

These settings are enough for local files, and existing ones keep working. For URLs, add `--extra web` after `run`: `uv run --extra web --directory /path/to/deepseek-vision deepseek-vision`.

If the host cannot find `uv`, use its full path. A long extraction can take up to 5 minutes, so raise the host's tool timeout if it is shorter.

## Tools

`path` is a file path (absolute or relative to the root), an `http(s)` URL, or a source ID from `discover_sources`. Pages start at 1 and are written like `"1-3,7"`; omit `pages` for all of them. A URL is fetched again on every call, so use its source ID to work with one copy.

### `discover_sources(source, max_depth=0, max_pages=10, ...)`

Lists the documents of a website or folder and gives each an ID. It does not use DeepSeek.

```json
{"source": "https://example.com/reports/", "max_depth": 1, "download_documents": true, "formats": ["html", "pdf"]}
```

```json
{
  "schema_version": 1,
  "sources": [
    {"id": "src_5f0c2ab91d3e", "type": "web_page", "format": "html", "origin": "https://example.com/reports/", "status": "ready", "depth": 0, "...": "..."},
    {"id": "src_a81be07c4f22", "type": "web_document", "format": "pdf", "origin": "https://example.com/reports/2026.pdf",
     "parent_id": "src_5f0c2ab91d3e", "size": 48213, "sha256": "...", "retrieved_at": "2026-12-30T01:12:09+00:00", "status": "ready", "depth": 1}
  ],
  "summary": {"total": 2, "ready": 2, "discovered": 0, "failed": 0, "formats": {"html": 1, "pdf": 1}},
  "warnings": []
}
```

- `status`: `ready` (the ID can be used), `discovered` (a linked document that was not fetched) or `failed` (see `error`).
- `max_depth` 0 to 5: how many links or subfolders deep. The default 0 reads one page, or one folder without subfolders.
- `max_pages` 1 to 100: web pages, and as many linked documents; or files.
- `include`, `exclude`: patterns such as `["*/reports/*"]`. They are matched against the whole URL, or against the path relative to the folder; `*` also matches `/`.
- `formats`: any of `pdf`, `docx`, `xlsx`, `pptx`, `html`, `csv`, `md`, `txt`.
- For websites only: `allowed_domains` (default: the host of the URL), `download_documents`, `render_js` (run JavaScript in a browser), and `timeout` (1 to 300 seconds, default 60; what is finished by then is returned).

### `read_source(path, pages=None)`

Returns the text itself, up to 50,000 characters per call, without DeepSeek and without cost. `next_pages` says how to continue. The text is enclosed in an `untrusted-document-…` block, because a document can contain instructions meant for your AI host.

### `extract_document(path, mode="general", pages=None)`

Extracts fields, calculations and discrepancies. Modes: `finance`, `contract`, `trade_docs`, `general`. This is the only tool that calls DeepSeek.

```json
{"path": "invoice.pdf", "mode": "finance", "pages": "1-2"}
```

```json
{
  "document": "invoice.pdf", "mode": "finance", "page_count": 2,
  "source": {"id": "src_0b7d...", "type": "local_file", "format": "pdf", "origin": "invoice.pdf", "sha256": "..."},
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

- For formats other than PDF, `parts` names the numbered parts (above 100 parts, only the cited ones), and each verified quote has `locations`, such as `{"page": 1, "location": "B4", "formula": "=SUM(B2:B3)"}`. A value that is printed in several places lists up to 10 of them.
- `quote_status`: `verified`, `wrong_page` (see `found_on_pages`), `not_found` or `no_text`. Rely only on `verified` items.
- `value_in_quote`: `false` means the value is not written literally in its quote, so check it. This includes a currency sign that the model added (`$ 24,972` from `24,972`), but the warning does not count a value if that is the only difference.
- Values are as printed, not converted, except that workbook cells and slide charts are read as stored: `0.075` for a cell that shows `7.5%`, `1250.5` for `$1,250.50`, and `2026-12-31` for any date format. `number_format` in `locations` tells how the value is shown, and a total may differ only by the rounding that its cell shows. In `finance` mode, DeepSeek is asked to report each stated unit, such as "in millions", in its own field; apply it to the amounts yourself.
- Calculation `status`: `match`, `mismatch`, or `unverifiable` when a number is missing from its verified quote or its format is ambiguous.
- Discrepancy `source`: `computed` was found by local arithmetic; `model` is DeepSeek's suggestion.

### `render_contact_sheet(path, pages=None)`

PDFs only. Returns one PNG with up to 20 labelled page thumbnails. Example: `{"path": "scan.pdf", "pages": "1-12"}`.

### `render_page_zoom(path, page, dpi=200)`

PDFs only. Returns one page as a PNG, at 72 to 400 dpi. A large page gets a lower resolution, because the image has at most 16 million pixels, and 8,192 on each side: about 290 dpi for A3 and 100 dpi for A0. Example: `{"path": "scan.pdf", "page": 3, "dpi": 300}`.

### `verify_quotes(path, quotes, include_context=False)`

```json
{"path": "invoice.pdf", "quotes": [{"quote": "Total due $1,350.50", "page": 1}]}
```

```json
{
  "document": "invoice.pdf", "source": {"...": "..."}, "page_count": 2, "pages_without_text": [2], "warnings": [],
  "results": [{"quote": "Total due $1,350.50", "status": "verified", "claimed_page": 1,
               "match_count": 1, "matches": [{"page": 1, "start": 45, "end": 64}]}]
}
```

With `include_context: true`, `verify_quotes` also shows the words around each match (up to 60 characters per side) and where it is:

```json
{"page": 1, "start": 48, "end": 75, "context_before": "Unless agreed otherwise, the Supplier shall not", "matched_text": "pay the fee\r\nwithin 30 days", "context_after": ".", "condition_warning": "In the same sentence, outside the quote: \"unless\" (before), \"not\" (before). Check whether it limits the quote.", "source_location": "page 1"}
```

`condition_warning` names a "not", "except", "unless", "excluding", "subject to" or "provided that" in the same sentence, outside the quote but within that context. It never changes the status. It is a hint, not proof: a PDF heading or table row that runs into the next line can cause a false one. `null` is no clearance: a listed word that the quote itself contains, other words ("no", "without", "only"), other languages and words farther away are not checked.

Limits: 200 contexts per call, shared evenly among the quotes (`context_count` tells how many each got, and a warning says if some are missing); `matched_text` is cut after 2,000 characters, with `matched_text_truncated`.

## Examples

- **Website with reports:** `discover_sources` with `max_depth: 1` and `download_documents: true`, then `extract_document` on the ID of each PDF, then `verify_quotes` on what you want to cite.
- **Workbook:** `extract_document` with `{"path": "q1.xlsx", "mode": "finance"}`. Each amount comes with its cell, and totals are recalculated.
- **Folder:** `discover_sources` with `{"source": ".", "max_depth": 2}`, then `read_source` on the interesting IDs.

## Privacy

`extract_document` sends the text of the selected pages to DeepSeek, an external API. Do not use it on documents you may not share with them. The other tools do not use DeepSeek, but their results go to your AI host, and a URL is of course requested from its website. The server does not log keys or document text. It keeps the text of checked pages in memory only until the call ends. Downloads are kept in a private temporary folder and removed when the server exits; a killed or crashed server can leave the folder behind.

## Web security

Web pages are untrusted. Crawling runs in a separate process that does not get your API key or other environment variables, and every request, including redirects and what a page loads in the browser, goes through one filter:

- Only `http` and `https`, on ports 80, 443, 8080 and 8443, and only to public addresses. Localhost, private networks and names that resolve to them are refused. The filter connects to the address it checked, so a name cannot change in between. `DEEPSEEK_VISION_PRIVATE_HOSTS` makes exceptions, and then every crawled page can reach those addresses too, so list only what you need.
- No logins, no URLs with a password, and none of your cookies. With `render_js`, cookies that a site sets are kept until that crawl ends. The user agent is `deepseek-vision/` and the version, such as `deepseek-vision/0.2.0`, and `robots.txt` is respected. There is no attempt to get past bot protection.
- The browser runs only for `render_js`, always with its sandbox; if the sandbox cannot start, you get an error.
- Links to other hosts are not followed unless you name them in `allowed_domains`.

**Remaining risk:** a hostile page or document could try to persuade your AI host to call `discover_sources` or `read_source` with a URL that carries private text to a stranger's server. This server cannot tell such a URL from an ordinary one. Let your host ask before it fetches a URL that you did not give it, and do not install the `web` extra if you do not need it.

These controls are tested against local fixtures. They do not protect against an unknown security hole in Chromium, Crawl4AI or a parser library, and no filter can stop text in a page from trying to give your AI host instructions.

## Limits

| What | Limit |
|---|---|
| One crawl | depth 5, 100 pages and 100 documents, 1,000 linked documents listed, 300 s, 200 MB of downloads, 2 GB of memory with the browser, 3 pages at once; one crawl at a time |
| One download | 50 MB; an HTML page 10 MB |
| Downloads and source IDs kept | 500 MB and 5,000 IDs; then the oldest are removed |
| Folder search | depth 5, 100 files listed, 10,000 entries looked at |
| File hash (`sha256`) | files up to 200 MB; larger ones have no hash |
| Reading a file | 20 s and 1 GB of memory (no memory limit on Windows), in a separate process; one file at a time |
| Text | 200,000 characters per page or part, 20 million per document |
| One part (other formats than PDF and slides) | ends after 150 rows or paragraphs, or 20,000 characters |
| Other formats than PDF | 50 MB per file, 500,000 cells or paragraphs per call; Office files 5,000 members and 300 MB unpacked; 200,000 cells per worksheet; 500 slides |
| `read_source` | 50,000 characters per call |
| Names, locations, formulas in results | 200 characters; longer ones end with `…`. At most 20 warnings from a document |
| `extract_document` | 200,000 characters per request |

Files over a limit are refused with an error, not truncated. The exceptions say so in `warnings`: a crawl returns what it finished, and `read_source` shortens a single page of more than 50,000 characters.

## Limitations

- No OCR. Scanned PDF pages have no text to extract or verify; use the render tools. Images in other formats are not read; a warning gives their number.
- PDF forms and annotations: the values of form fields and text boxes stand at the end of the page's text, away from their labels. Strike-outs, ticked boxes, notes, drawings, stamps and signatures are not in the text, and struck-out text is read like any other. Both cases give a warning with the page numbers; look at those pages with `render_page_zoom`. Links, highlights, underlines, hidden fields and empty fields give no warning.
- How other formats become text: an empty table cell stays as an empty place (`Rent |  | 500`), a superscript after a digit is written `10^2` (after a letter it is not marked: `m2`), and a fraction in a Word equation `2/3`. Quote it that way.
- Not read, with a warning: comments in Word files and workbooks, charts in Word files and workbooks, SmartArt, embedded objects and watermarks in Word files, typed labels of single points in slide charts, titles of chart axes that use display units, symbols from a symbol font, hidden Word text, HTML elements hidden by an inline `display:none` or `visibility:hidden`, and automatic list and clause numbers in Word files. Hidden sheets, slides and shapes, and struck-through text in Word files, presentations, workbooks and inline styles of web pages are read, also with a warning.
- Not read, without a warning: headers and footers of worksheets, text on slide masters and layouts, automatic numbers of lists in HTML and PowerPoint, and ticked boxes in web pages.
- Old check boxes and drop-down fields in Word files are read. Footnotes are named by their order in the document.
- Other parts of Word equations, such as roots and matrices, are only separated by spaces, so their structure is lost.
- A table row deleted with tracked changes in Word can still be read as text; accept or reject the changes first.
- Style sheets are not read, so text that a page hides with a CSS class counts as text. A number split over custom elements or inline boxes (`1,` and `250`) is read as two parts, so a quote of one part can be `verified`.
- A workbook with text in a number cell, or a broken reference to its text table, is refused as corrupt. Workbooks saved as Strict Open XML are refused too.
- The delimiter of a CSV file is guessed. A comma file without a header whose only column holds decimal commas (`1,5`) is read as two columns.
- Not supported: old Office files (`.doc`, `.xls`, `.ppt`), files with macros, password-protected files, archives, e-mail, and pages behind a login.
- Crawling: no company proxy. A link to a document that redirects to another host needs that host in `allowed_domains`. Failed pages count towards `max_pages`. `<meta>` refresh is followed only with `render_js`. `Crawl-delay` in `robots.txt` is ignored. Crawl4AI drops `ref` and `utm_*` parameters, and parameters without a value, from links.
- With `render_js`, embedded frames and what a page loads are checked by the network filter only, not against `allowed_domains` or `robots.txt`.
- Several crawl calls sent at once that together keep more than 500 MB can remove each other's downloads. You then get `Unknown or expired source ID`, never another file.
- A file whose name or MIME type contradicts its content is refused.
- A verified quote proves that the words are on the page. It does not prove that DeepSeek understood them, found everything, or kept a governing "not" or "except" just outside the quote. To see the words around a quote, call `verify_quotes` with `include_context`; its `condition_warning` is only a hint. Text that is invisible on the page also counts.
- Only calculations that DeepSeek lists are checked. `trade_docs` asks DeepSeek to list each line amount (quantity × unit price) and each total. It is asked to leave out lines with a discount, free goods, or a price for another unit than the quantity, such as per 100, so those amounts are not checked. In a long invoice, the quantities, prices and amounts may appear only inside the calculations, not also as fields.
- Field names and descriptions come from DeepSeek unchecked.
- Each call reads one document. To compare related documents, such as an invoice and its packing list, extract each one, or merge them into one PDF first.
- A quote cannot cross a page break, or the end of a numbered part. `verify_quotes` accepts at most 200 quotes per call and 2,000 characters per quote, and returns at most 20 matches per quote (with `match_count` giving the total).
- Two-column pages can be read in mixed order, which breaks quotes that span lines. Check them with `render_page_zoom`.
- A quote that leaves out a leading or trailing minus sign or accounting brackets of its amount is usually `not_found` (quote `($500.00)`, not `$500.00`). Deliberate exceptions are bracketed rates (`(8%)`), plain counts before a lowercase word (`thirty (30) days`), ranges (`10 - 100`), and list bullets (`- 500 units`).
- Each PDF is read and rendered in a separate process that is stopped with an error after 20 seconds or 1 GB of memory. On Windows, the memory limit is missing for every format, not only for PDFs; the time limit still applies. Calls wait for each other, so parallel calls on slow files take longer. The limits do not protect against an unknown security hole in PDFium.
- A PDF is refused, never truncated, if one selected page has more than 200,000 characters of text, or all selected pages together more than 20 million. Leave out the long page or select fewer pages. `verify_quotes` always reads all pages, so there you must remove the page from the PDF or split the PDF.
- Matching quotes runs in the server and has no time or memory limit of its own. In tests with PDFs of 13 and 20 million characters, checking one quote took 9 and 19 seconds, 200 quotes took 15 and 21 seconds, and the server used up to about 450 MB of memory. Hostile text within the limits can still take about a minute for one quote and 1.5 GB of memory. A text file full of characters that Unicode expands is worse: 3.2 million of them took 32 seconds.
- A `match` covers only the numbers the model cited. A missing line item can cause a false `mismatch`.
- Numbers use `1,234.56` notation. Ambiguous forms such as `1.234`, `1.234,56`, `1 234`, `1.2 million`, a bracketed rate like `(8%)`, and an amount whose sign or bracket stands in another cell (`-$ | 500`, `( | 500 | )`) are reported as `unverifiable`. A dash alone in a table cell counts as an empty cell, not as a minus of the next amount (`Rent | - | 500`). A minus in its own cell with a currency abbreviation that is not a three-letter code (`-RM | 500`, `-Rs. | 500`) is not seen, so the amount is read as positive.
- A number is also `unverifiable` when the text next to it is unrecognized or doubtful, such as `200.00 -` or `— $500.00`.
- So is a sum or difference that mixes currencies, mixes percentages with amounts, or cites the same printed number twice.
- A difference whose deductions are all printed as negatives is checked, and reported, as a `sum`. If deductions mix negative and positive signs, or if only the literal subtraction fits, it is `unverifiable`.
- A small `mismatch` may only be rounding of the printed values; its description then says so.
- If a PDF's text layer stores a superscript as an ordinary digit, `10²` reads as `102`. Check such values with `render_page_zoom`.
- One request accepts up to 200,000 characters. Larger selections are refused, never truncated.
- DeepSeek's answer has a maximum length (32,768 tokens). Four pages of dense financial statements used about three quarters of it, so read long statements about four pages per call. Long invoices in `trade_docs` mode also give long answers, because each line is listed as a calculation: one with 25 lines used about 4,300 tokens. Read a long invoice as CSV or workbook one part per call: one part fits into one answer, but two may not. A cut-off answer gives an error, but the request is still charged.
- Failed requests are not retried, because a retry can cost money. DeepSeek's thinking mode is turned off to limit cost.

## Tests

```sh
uv sync --all-extras
uv run --all-extras playwright install chromium
uv run --all-extras pytest
```

The evaluation runs the real tools on small sample documents:

```sh
uv run python evals/run.py
```

It measures text extraction, quote checking, number checking and warnings, not how well DeepSeek reads: the DeepSeek answers are simulated, and no request leaves your computer. See [evals/README.md](evals/README.md).

The automated tests use mocked responses and websites on `127.0.0.1`; they never use the public internet and never call the DeepSeek API. Separately, all four modes were tried by hand against the live API (`deepseek-flash`, December 2026) with a few short synthetic PDFs. One public document each was also tried in `finance` (Apple financial statements), `contract` (UN general conditions, 4 pages) and `general` (a Federal Reserve statement) mode, and every extracted value was correct; `trade_docs` was tried only with synthetic PDFs. The finance instructions about stated units and about periods in names both worked in a live request on the Apple statements.

On 30 December 2026, five other small synthetic sources were tried with the live API: a workbook (`finance`), a Word file (`contract`), a presentation (`general`), a CSV file (`trade_docs`) and an HTML page fetched by URL from `127.0.0.1` (`general`). All 69 fields were right, and their quotes were verified and located. Of 8 calculations, 7 matched; the eighth was a wrong total planted in the workbook, and it was reported as `mismatch`. An order to AI systems inside the web page was not followed. A wrong line amount planted in the CSV file was not reported, because DeepSeek did not list the line amounts as calculations. Markdown and TXT files and public web pages were not sent to the live API.

The `trade_docs` instructions were then changed to ask for line amounts, and tried on the same day with three synthetic invoices. In the same CSV file, the wrong line amount was now reported as `mismatch`. In a second CSV file, the lines with a discount, free of charge or priced per 100 were left out as asked, and nothing was reported by mistake. In a PDF invoice with 25 lines, all line amounts were listed, and only the two planted wrong ones were reported. All printed totals matched.

Crawling was also tried by hand on public sites on 30 December 2026: reading and quoting a PDF from irs.gov, iana.org at depth 1, finding 119 linked PDFs on one federalreserve.gov page, and rendering one JavaScript page. Private and cloud metadata addresses were refused.

## License

MIT, see [LICENSE](LICENSE).

The optional `web` extra installs Crawl4AI. This product includes software developed by UncleCode (https://x.com/unclecode) as part of the Crawl4AI project (https://github.com/unclecode/crawl4ai).
