"""One translation job from file bytes to the three outputs (pure, in memory)."""

import csv
import io
from collections.abc import Callable
from dataclasses import dataclass, replace
from pathlib import Path

from app.document import Document, DocumentReadError, EmptyDocumentError, write_markdown
from app.docx_inplace import translate_docx
from app.glossary import Glossary
from app.lang import detect_language
from app.pdf_reader import read_pdf_counted
from app.readers import read_document
from app.run_tags import strip_tags
from app.segment import pack, plan_units
from app.translate import Llm, Progress, TranslationResult, translate_document
from app.writers import write_docx, write_md, write_pdf

_EXCERPT = 80


@dataclass(frozen=True)
class JobResult:
    stem: str
    target: str
    document: Document  # translated text as blocks (preview, md, pdf)
    md: bytes
    docx: bytes
    pdf: bytes
    translation: TranslationResult
    untouched: tuple[str, ...]  # DOCX features that were not translated
    marked: tuple[int, ...] = ()  # ``document`` blocks with source-language text left

    @property
    def hits(self) -> int:
        return self.translation.hits

    @property
    def enforced(self) -> int:
        return self.translation.enforced

    @property
    def cancelled(self) -> bool:
        return self.translation.cancelled


@dataclass(frozen=True)
class UploadInfo:
    language: str | None  # detected source language, if supported
    error: str  # user-facing message, empty if the file is readable
    document: Document | None = None  # the blocks read, for the upload check
    chars: int = 0  # characters of translatable text
    scanned_pages: int = 0  # PDF pages without a text layer: they are not translated


def inspect_upload(name: str, data: bytes) -> UploadInfo:
    """Read the file once to detect its language and surface read errors before the job."""
    try:
        if Path(name).suffix.lower() == ".pdf":
            doc, scanned = read_pdf_counted(data)
        else:
            doc, scanned = read_document(name, data), 0
    except (DocumentReadError, EmptyDocumentError) as exc:
        return UploadInfo(None, str(exc))
    text = " ".join(b.text for b in doc if b.text)
    chars = sum(len(u.text) for u in plan_units(doc, len(text) + 1))
    return UploadInfo(detect_language(text), "", doc, chars, scanned)


def request_count(doc: Document, segment_chars: int) -> int:
    """LLM requests a translation of ``doc`` needs, before retries (upload check).

    Text already in the target language is counted too, so this is an upper bound.
    """
    return len(pack(plan_units(doc, segment_chars), segment_chars))


def run_job(
    name: str,
    data: bytes,
    glossary: Glossary,
    llm: Llm,
    *,
    user: str,
    progress: Progress | None = None,
    cancel: Callable[[], bool] | None = None,
    segment_chars: int = 3000,
) -> JobResult:
    """Translate ``data``; a DOCX is translated in place, everything else is rebuilt."""
    stem = Path(name).stem
    target = glossary.target_lang
    if Path(name).suffix.lower() == ".docx":
        inplace = translate_docx(
            data, glossary, llm, progress=progress, cancel=cancel, segment_chars=segment_chars
        )
        document, docx = inplace.document, inplace.data
        translation, untouched = inplace.translation, inplace.untouched
        marked: tuple[int, ...] = ()  # DOCX failures index text groups, not document blocks
    else:
        translation = translate_document(
            read_document(name, data),
            glossary,
            llm,
            progress=progress,
            cancel=cancel,
            segment_chars=segment_chars,
        )
        document, untouched = translation.document, ()
        marked = tuple(sorted(translation.failed + translation.mixed))
        docx = write_docx(document, title=stem, language=target, author=user)
    pdf = write_pdf(document, title=stem, author=user)
    md = write_md(document)
    return JobResult(stem, target, document, md, docx, pdf, translation, untouched, marked)


def report_csv(result: JobResult) -> bytes:
    """Term misses, failed and mixed blocks, untouched features as CSV (UTF-8 BOM for Excel)."""
    buf = io.StringIO()
    out = csv.writer(buf)
    out.writerow(["kind", "detail", "source", "expected"])
    for miss in result.translation.misses:
        out.writerow(["term", miss.excerpt, miss.entry.source, miss.entry.target])
    for excerpt in failed_excerpts(result):
        out.writerow(["failed", excerpt, "", ""])
    for excerpt in mixed_excerpts(result):
        out.writerow(["language", excerpt, "", ""])
    for feature in result.untouched:
        out.writerow(["untouched", feature, "", ""])
    return b"\xef\xbb\xbf" + buf.getvalue().encode()


def failed_excerpts(result: JobResult) -> list[str]:
    """The start of each text that stayed in the source language."""
    return _excerpts(result, result.translation.failed)


def mixed_excerpts(result: JobResult) -> list[str]:
    """The start of each translated text that still has source-language sentences."""
    return _excerpts(result, result.translation.mixed)


def _excerpts(result: JobResult, indices: tuple[int, ...]) -> list[str]:
    blocks = [result.translation.document[i] for i in indices]
    texts = [b.text or " | ".join(c for row in b.rows for c in row) for b in blocks]
    return [strip_tags(t)[:_EXCERPT] for t in texts]


def preview_markdown(result: JobResult) -> str:
    """Markdown for the on-screen preview: failed blocks marked with ⚠️, ``$`` escaped (no LaTeX)."""
    marked = [
        replace(b, text=f"⚠️ {b.text}") if i in result.marked and b.text else b
        for i, b in enumerate(result.document)
    ]
    return write_markdown(marked).replace("$", r"\$")
