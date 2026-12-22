# Architecture

## Code layers

| Layer | Where | Rule |
|---|---|---|
| Core logic | `src/app/*.py` | Pure functions, fully typed, no I/O. Unit-tested directly. |
| Adapters | `src/app/<adapter>.py` (add when needed) | The only place for network, file, or database I/O. |
| Entry points | CLI / app module (add when needed) | Wire adapters to core logic; keep them thin. |

## Quality gate flow

```
Claude edits a .py file  -> PostToolUse hook: ruff format (that file only)
Claude stops             -> Stop hook: if .py files changed, run the gate; exit 2 = keep working
git commit               -> pre-commit: the gate on staged files
push / pull request      -> CI: uv sync --locked, then the gate on all files (Python 3.11 and 3.14)
```

The gate itself is defined once, in `.pre-commit-config.yaml`. The Stop hook and CI only call it.

## Design decisions

- **One gate definition.** The pre-commit config is the only list of checks. The Stop hook and CI
  run `pre-commit run --all-files`, so the three can't drift apart.
- **Tool versions come from `uv.lock`.** The local pre-commit hooks use `language: unsupported`
  (the new name for `system`) and call `uv run <tool>`, so ruff, pyright and pytest aren't
  pinned a second time in the pre-commit config.
- **The edit hook formats but never lint-fixes.** `ruff check --fix` would delete an import
  that Claude adds one edit before its first use.
- **The Stop hook is cheap and can't loop.** It only runs when `.py` files changed. The
  `stop_hook_active` flag allows at most one forced continuation per stop.
- **Coverage runs only in the gate** (`pytest --cov`), not in `addopts`. Running a single test
  file must not fail on the coverage threshold.
- **Function length is checked by an AST test.** ruff has no rule for function lines;
  `tests/test_code_rules.py` has one.

## Known limits

- `pre-commit run --all-files` checks only files git tracks. New untracked files are formatted by
  the edit hook, and pyright and pytest cover the whole project. ruff lint reaches new files at
  commit time.
- gitleaks scans staged changes, so it protects commits but CI doesn't rescan history.
  Contributors must run `uv run pre-commit install`.
- Claude Code permission rules are not a security boundary. `Read(.env)` stops the Read tool,
  not every shell command. Keep real secrets out of the repo directory where you can.

## Document model (`src/app/document.py`)

- **One flat `Block` type** with a `Kind` enum; inline text stays a raw Markdown string.
- **`translate` flag** (extends PRD §5.2): False for HTML, code and image placeholders, so the
  translation core has one check for "leave untouched".
- **Canonical Markdown:** ATX headings, `-` bullets, `1.` renumbered ordered lists, nesting by
  marker width, fenced code, GFM tables. Non-canonical input is normalised, not preserved.
- **Known limitations (flat model):** extra paragraphs, code or tables inside a list item become
  top-level blocks; quote paragraphs become separate `quote` blocks and nested quotes are
  flattened; `---` maps to `page_break`; two adjacent lists of the same type merge on write.
- Empty or image-only input raises `EmptyDocumentError("Dokument enthält keinen Text")`.

## Glossary (`src/app/glossary.py`, `src/app/readers.py`)

- `read_glossary_rows` (adapter) turns any of the four formats into rows; `build_glossary`
  (pure) filters them for one language pair and reports issues with spreadsheet row numbers
  (header = row 1).
- **Duplicates:** identical source and target twice keeps the first and reports the rest. Same
  source with different targets is a conflict: all its rows are dropped and reported.
- **Matching:** suffixes `e en er es n s` apply to source and target terms in every language;
  matching a term as the end of a compound noun applies only when the language is `de`.
  Longer terms claim their text span first. Verification needs the target at least as often
  as the source matched.
- A glossary with 0 usable entries is not an error; the UI warns (M8).

## Translation core (`segment.py`, `prompt.py`, `translate.py`)

- **Units:** each translatable block, table cell or sentence group (for text longer than
  `segment_chars`) is one unit. Units without letters, and texts of 40+ characters already in
  the target language (FR-6a, `langdetect`), are skipped and copied unchanged. Units are packed
  into segments of at most `segment_chars`: each registry model has its own size
  (`models.ModelInfo.segment_chars`, smaller for small models); `SEGMENT_CHARS` overrides it.
- **Prompt:** `build_prompt` returns `system + SYSTEM_SPLIT + user`; `llm_ollama` sends the two
  parts as a system and a user message. The system part holds the role, rules and answer format;
  the user part holds glossary, strict note, context, and ends with "Translate every numbered
  line into <target>. Answer only in <target>." right before the text. The rule "Keep tags such
  as <b>…</b> …" is sent only if the segment contains run tags (DOCX): sent with plain PDF/MD
  text, `gemma4:e4b` copied the example tags into its answers ([benchmark](benchmark.md)).
- **Per segment:** call 1; if the answer is unusable (ID or protected token missing or extra,
  IDs out of order) or a glossary term is missing, or the answer still reads as the source
  language, one strict retry. If the answer stays unusable, the segment is split in halves and
  each half is tried the same way, down to single units; a unit that still fails stays in the
  source language and its block is listed in `TranslationResult.failed`. An exception from
  `llm` counts as an unusable answer; `FatalLlmError` aborts the job.
- **Bilingual answers:** adjacent lines with the same ID (models sometimes repeat the source
  line first) collapse to the last one. This relaxes the PRD M3 wording "duplicated IDs →
  unusable"; a wrong pick is still caught by the language check.
- **Untranslated output:** the language check runs on each unit of 40+ characters and on the
  whole segment (so short lines count too). The strict retry then adds "Translate every line
  completely into <language>". A long answer still identical to the source is listed in
  `failed` (term misses kept), unless it is mostly capitalised words (names, titles).
- **Language review** (after the last segment, skipped on cancel): every translated unit is
  checked again, as a whole and per sentence of 40+ characters (`lang.has_source_sentence`).
  Failed units and units with source-language text left are retranslated one by one, without
  context, with the strict "translate everything" prompt; at most `REVIEW_ROUNDS` = 2 rounds.
  A new answer replaces the old one only if it is cleaner (untranslated > mixed > clean), and
  then also replaces that unit's term misses. Blocks still mixed afterwards are kept (mostly
  translated) and listed in `TranslationResult.mixed`; this is an addition beyond PRD FR-10.
- **Context:** the last unit of the previous segment is passed on only if its segment passed
  the language check. An echoed answer is never used as context, which would prime the next
  segment to echo too (the cascade behind the "first 70 % English" report).
- **Term check is per unit**, so a miss is attributed to its block (needed for the DOCX
  highlight in M7). `hits` counts matched entries per unit; `enforced = hits - misses`.
- **Progress** is `progress(done, total, review=0)` so the UI can show "Abschnitt n von N";
  during the language review `review` is the round, `(0, 0, r)` while round r checks the text,
  then `(n, N, r)` per retranslated passage. Cancel is checked after each segment.

## Input readers (`readers.py`, `docx_reader.py`, `pdf_reader.py`)

- `read_document(name, data)` dispatches on the extension. Errors are `DocumentReadError`
  (unsupported type, corrupt file, scanned PDF, > 200 pages) or `EmptyDocumentError`; both carry
  user-facing German messages.
- **DOCX:** body paragraphs and tables in order. Headings from the `Title`/`Heading n` styles or
  an outline level (paragraph or style chain). Lists from `numPr` (paragraph or style chain);
  depth from `ilvl` or a "List Bullet 2" style suffix; ordered if the numbering format is not
  `bullet`. Runs with the same bold/italic are merged into `**`/`*` markup; hyperlinks become
  Markdown links; images become `[Bild: <alt or name>]`. Table cells are joined into one line;
  merged cells repeat their text. Headers, footers and notes are not read here (M7 handles them).
- **PDF:** text lines come with their font size. Lines in the top or bottom 10 % whose text
  (digits normalised) repeats on at least 60 % of the pages (min. 2) are dropped. The most common
  size is body text; sizes at least 15 % larger become headings, ranked by size. Lines join into a
  paragraph unless the gap exceeds half the body size; hyphenated line ends are joined. No tables
  or lists are recovered.
- **Plain text:** blank-line separated paragraphs; inline Markdown characters are not escaped.
- `pillow` (HPND, permissive) arrives as a dependency of reportlab.

## Output writers (`writers.py`, `docx_writer.py`, `pdf_writer.py`, `inline.py`)

- `write_md` is the M1 writer; `output_name(stem, target, ext)` gives `<stem>_<target>.<ext>`.
- **DOCX:** Word's default template. Title, language and author go to the core properties (no
  title paragraph). Headings use `Heading n`; lists `List Bullet|Number [2|3]` (depth above 3 is
  clamped); tables use `Light Grid Accent 1` (header bold via the style, not runs); links are real
  hyperlinks. Quote and code have no reader counterpart and read back as paragraphs. Ordered lists
  share one numbering instance, so a second list continues the count in Word.
- **PDF:** A4, DejaVu Sans/Mono from `src/app/fonts/` (notice in THIRD_PARTY_NOTICES.md). Headings
  are bold with `keepWithNext`; tables repeat their header row on each page. `PAGE_BREAK` is a page
  break in both formats.
- **Wide tables:** if any table has more than 8 columns, the whole document is landscape (PDF
  tables also use a smaller font).
- `inline.py` parses Markdown inline syntax once for both writers; images become `[Bild: alt]`.

## DOCX in-place (`docx_inplace.py`, `run_tags.py`, `lang.py`)

- `translate_docx(data, glossary, llm)` returns the translated bytes, a `Document` (re-read from
  those bytes, for the md/pdf writers), the `TranslationResult` and the `untouched` features.
- **Units:** a text group is a run of adjacent plain text runs and hyperlinks inside one paragraph
  (body, table cells at any depth, header/footer unless linked). Images, fields (including field
  results and TOC hyperlinks), page breaks and other elements end a group and stay in place.
  Each group goes through `translate_document` as a paragraph block, so `failed`, `mixed` and
  `misses` index groups, not `document` blocks.
- **Tags:** bold/italic/underline become `<b> <i> <u>`, the n-th hyperlink `<an>`. A translation is
  accepted only if it is balanced and has exactly the source's opening tags; otherwise the group
  becomes one run with the first run's formatting and hyperlinks in it are flattened to text.
- **Write-back:** new runs are copies of the source run with the same formatting, inserted where
  the group started; hyperlink elements (and so their targets) are reused.
- **Misses** and `mixed` groups highlight every run of the paragraph yellow. Texts already in the target language
  are skipped by `plan_units` (see translation core).
- **Untouched and reported:** footnotes, endnotes, comments, text boxes. Only the core-property
  language changes.

## UI (`ui.py`, `pipeline.py`, `runner.py`)

- `ui.py` only wires widgets; logic lives in `pipeline.py` (pure, in memory) and is tested
  without Streamlit. `AppTest` drives the script with a stubbed `llm_ollama`.
- **Job:** `run_job` sends `.docx` through `translate_docx`, everything else through
  `read_document` + `translate_document` + `write_docx`. MD and PDF are always built from the
  translated `Document`. `report_csv` lists term misses, failed blocks, `language` rows (mixed
  blocks) and untouched features.
- **Background run:** `JobHandle` runs the job on a daemon thread; the thread never calls
  Streamlit. A `st.fragment(run_every=1)` polls it for a CSS spinner (`.trns-spinner` in
  `theme.py`), the progress bar and the cancel button, and triggers a full rerun when it finishes. The start button is disabled while a handle exists,
  which prevents a second job. Uploads are held in memory only, so there is no temp dir to clean.
- **Result panel:** passages left in the source language (`pipeline.failed_excerpts`) and
  passages still mixed after the review (`pipeline.mixed_excerpts`) are listed above the
  downloads and marked ⚠️ in the preview (`pipeline.preview_markdown`, only
  for rebuilt documents; DOCX failures index text groups). The preview escapes `$` so Streamlit
  does not render amounts as LaTeX; the downloads are unaffected. Below the preview an expander
  shows the Markdown download as source (`st.code`), whose copy icon gives clean text where
  copying the rendered preview is lossy.
- **Upload check:** right after upload, `inspect_upload` (one read, cached per upload) also
  returns the blocks, the translatable characters and, for a PDF, the pages without a text
  layer (`pdf_reader.read_pdf_counted`). The UI shows green "Übersetzung möglich" with
  `request_count` (segments for the model's size; an upper bound, text already in the target
  language is counted), yellow "möglich, aber unvollständig" when pages have no text layer
  (they are skipped, not translated), and red "nicht möglich" for read errors. No LLM call;
  for the 184-page StrlSchV the read takes ~12 s, the count < 0.1 s.
- **Ollama calls:** chat requests use `keep_alive="30m"`, so a long job does not reload the
  model. The UI caches the installed-model list (30 s) and the VRAM list (10 s), because every
  click reruns the script.
- **Session state:** `result` survives reruns; a new upload (name, size, file id) cancels the
  old job and drops result, error and cached file info. Logout clears everything except the GUI
  language.
- **Login:** `auth.ensure_seeded` creates `data/users.json` once from `SEED_PW_*`; an empty or
  unreadable store denies everyone. "App beenden" (admins from `ADMIN_USERS`) sends SIGTERM to
  its own PID after a confirmation.
- **Usage log:** `usage.log_event` appends one JSON line per event to `data/usage.jsonl`
  (gitignored, never in the repo). Every line has `ts` (local ISO time with offset), `event`,
  `user` and, after login, `session` (random 8-hex id per login). Events and extra fields:
  `login_ok`; `login_failed` (`user` is the name typed); `logout`; `job_start` (`model`,
  `source`, `target`, `file_type`, `size_kb`, `glossary_terms`); `job_end` (`status`
  ok/cancelled/error/abandoned, `duration_s`, `failed_blocks` = failed plus mixed blocks of a rebuilt document, for ok/cancelled); `download`
  (`format` md/docx/pdf/report). No passwords, file names or text. A write error is
  ignored so logging never blocks the app. Read it with `usage.read_events` or
  `pandas.read_json(path, lines=True)`; broken lines are skipped.
- **Usage statistics:** admins (`ADMIN_USERS`, default "T. Hein") get a collapsed
  "Nutzungsstatistik" expander above the main panel (`ui_stats.py`). A slider picks the
  period (all, 30 days, 7 days), a select box the metric (jobs, translation minutes, logins,
  downloads), a toggle the split by user. It shows KPI tiles, a stacked daily bar chart and a
  per-user table. User colors come from the full log in order of first appearance, so a period
  change never repaints a user; beyond eight users the rest fold into "Andere".
- **Admin options:** show loaded models with their VRAM (Ollama `ps`) and "VRAM leeren"
  (`keep_alive=0`). Unlike the summarizer there is no GPU pinning: `qwen4:35b-a3b` (36 GB) does
  not fit one 24 GB card, so its placement is left to the shared Ollama daemon.

## Ollama adapter (`models.py`, `llm_ollama.py`, `benchmark.py`)

- `make_llm(client, model, host, think="low")` returns the `llm(prompt) -> str` that
  `translate_document` expects. `think` is the Ollama thinking level from the registry
  (`ModelInfo.think`): `"low"` by default, `"xhigh"` for `muse-glimmer-1.5:30b` ("Sehr genau").
  Ollama returns the reasoning separately, so the answer content stays clean; the benchmark
  uses the registry level too (`"low"` for tags outside it). One `ResponseError` or `ConnectionError` is retried once; a second `ConnectionError`
  raises `OllamaUnavailableError(host)`. HTTP timeouts become the builtin `TimeoutError`.
- `OllamaUnavailableError` derives from `FatalLlmError` (defined in `translate.py`), which aborts
  the whole job instead of marking one segment failed (NFR-7).
- The client is typed by a small protocol so tests pass a stub; there is no network in tests.
- Results of the benchmark are in [benchmark.md](benchmark.md).
