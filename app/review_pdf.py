from __future__ import annotations

import hashlib
import html
import os
import re
import shutil
import subprocess
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from playwright.sync_api import sync_playwright


PROJECT_ROOT = Path(__file__).resolve().parents[1]
DEFAULT_ARTIFACT_ROOT = PROJECT_ROOT / "runtime" / "review-deliveries"
_KNOWN_POPPLER_ROOT = (
    Path.home()
    / ".cache"
    / "codex-runtimes"
    / "codex-primary-runtime"
    / "dependencies"
    / "native"
    / "poppler"
    / "poppler"
    / "bin"
)
_URL = re.compile(r"https?://[^\s<>()]+")
_HEADING = re.compile(r"^(#{1,6})\s+(.+)$")
_ORDERED = re.compile(r"^\d+[.)]\s+(.+)$")
_BULLET = re.compile(r"^[-*]\s+(.+)$")
_CHECKBOX = re.compile(r"^[-*]\s+\[([ xX])\]\s+(.+)$")


class ReviewPdfError(RuntimeError):
    """A frozen Personal candidate cannot be rendered safely."""


@dataclass(frozen=True)
class PdfValidation:
    sha256: str
    size_bytes: int
    page_count: int
    extracted_text: str


def file_sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _tool(name: str) -> Path | None:
    located = shutil.which(name)
    if located:
        return Path(located).resolve()
    candidate = _KNOWN_POPPLER_ROOT / name
    return candidate.resolve() if candidate.is_file() else None


def _inline(value: str) -> str:
    escaped = html.escape(value.strip(), quote=True)
    return _URL.sub(
        lambda match: (
            '<a href="'
            + match.group(0)
            + '">'
            + match.group(0)
            + "</a>"
        ),
        escaped,
    )


def _without_frontmatter(markdown: str) -> str:
    normalized = markdown.replace("\r\n", "\n").replace("\r", "\n")
    lines = normalized.splitlines()
    if lines and lines[0].strip() == "---":
        for index in range(1, len(lines)):
            if lines[index].strip() == "---":
                return "\n".join(lines[index + 1 :]).strip() + "\n"
        raise ReviewPdfError("Personal 候选 frontmatter 未闭合")
    return normalized.strip() + "\n"


def markdown_title(markdown: str) -> str:
    for line in _without_frontmatter(markdown).splitlines():
        match = _HEADING.match(line.strip())
        if match and len(match.group(1)) == 1:
            title = match.group(2).strip()
            if title:
                return title
    raise ReviewPdfError("Personal 候选缺少一级标题")


def _markdown_body(markdown: str) -> str:
    blocks: list[str] = []
    paragraph: list[str] = []
    list_kind: str | None = None

    def flush_paragraph() -> None:
        nonlocal paragraph
        if paragraph:
            blocks.append("<p>" + _inline(" ".join(paragraph)) + "</p>")
            paragraph = []

    def close_list() -> None:
        nonlocal list_kind
        if list_kind is not None:
            blocks.append(f"</{list_kind}>")
            list_kind = None

    for raw in _without_frontmatter(markdown).splitlines():
        line = raw.strip()
        if not line:
            flush_paragraph()
            close_list()
            continue
        heading = _HEADING.match(line)
        if heading:
            flush_paragraph()
            close_list()
            level = min(len(heading.group(1)) + 1, 6)
            blocks.append(
                f"<h{level}>" + _inline(heading.group(2)) + f"</h{level}>"
            )
            continue
        checkbox = _CHECKBOX.match(line)
        bullet = _BULLET.match(line)
        ordered = _ORDERED.match(line)
        if checkbox or bullet or ordered:
            flush_paragraph()
            next_kind = "ol" if ordered else "ul"
            if list_kind != next_kind:
                close_list()
                blocks.append(f"<{next_kind}>")
                list_kind = next_kind
            if checkbox:
                marker = "☑" if checkbox.group(1).lower() == "x" else "☐"
                value = marker + " " + checkbox.group(2)
            elif ordered:
                value = ordered.group(1)
            else:
                assert bullet is not None
                value = bullet.group(1)
            blocks.append("<li>" + _inline(value) + "</li>")
            continue
        if line.startswith(">"):
            flush_paragraph()
            close_list()
            blocks.append(
                "<blockquote>" + _inline(line[1:].strip()) + "</blockquote>"
            )
            continue
        paragraph.append(line)
    flush_paragraph()
    close_list()
    return "\n".join(blocks)


def build_html(
    markdown: str,
    *,
    document_title: str,
) -> str:
    body = _markdown_body(markdown)
    return f"""<!doctype html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<title>{html.escape(document_title)}</title>
<style>
@page {{ size: A4; margin: 18mm 16mm 20mm; }}
* {{ box-sizing: border-box; }}
body {{
  font-family: -apple-system, BlinkMacSystemFont, "PingFang SC",
    "Hiragino Sans GB", "Noto Sans CJK SC", "Microsoft YaHei", sans-serif;
  color: #1f2937;
  font-size: 12.5pt;
  line-height: 1.72;
  margin: 0;
}}
h2 {{ font-size: 23pt; line-height: 1.28; margin: 0 0 22px; color: #111827; }}
h3 {{ font-size: 16pt; margin: 25px 0 8px; color: #0f766e; }}
h4 {{ font-size: 13.5pt; margin: 19px 0 6px; color: #134e4a; }}
h5, h6 {{ font-size: 12.5pt; margin: 16px 0 5px; }}
p {{ margin: 6px 0 12px; }}
ul, ol {{ padding-left: 25px; margin: 7px 0 14px; }}
li {{ margin: 4px 0; break-inside: avoid; }}
blockquote {{
  margin: 12px 0;
  padding: 8px 12px;
  border-left: 3px solid #14b8a6;
  color: #475569;
  background: #f0fdfa;
}}
a {{ color: #0f766e; text-decoration: none; overflow-wrap: anywhere; }}
</style>
</head>
<body>
{body}
</body>
</html>
"""


def validate_pdf(
    path: Path,
    *,
    max_pdf_bytes: int,
    expected_title: str,
) -> PdfValidation:
    resolved = path.expanduser().resolve()
    if not resolved.is_file():
        raise ReviewPdfError("PDF 文件不存在")
    size = resolved.stat().st_size
    if size < 100 or size > max_pdf_bytes:
        raise ReviewPdfError(
            f"PDF 文件大小不安全：{size} bytes"
        )
    with resolved.open("rb") as handle:
        if handle.read(5) != b"%PDF-":
            raise ReviewPdfError("PDF 文件头无效")
    page_count = 1
    extracted = ""
    pdfinfo = _tool("pdfinfo")
    if pdfinfo is not None:
        info = subprocess.run(
            [str(pdfinfo), str(resolved)],
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )
        if info.returncode == 0:
            for line in info.stdout.splitlines():
                if line.startswith("Pages:"):
                    try:
                        page_count = max(
                            1,
                            int(line.split(":", 1)[1].strip()),
                        )
                    except ValueError:
                        page_count = 1
                    break
    pdftotext = _tool("pdftotext")
    if pdftotext is not None:
        text_result = subprocess.run(
            [str(pdftotext), str(resolved), "-"],
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )
        if text_result.returncode == 0:
            extracted = text_result.stdout.strip()
    return PdfValidation(
        sha256=file_sha256(resolved),
        size_bytes=size,
        page_count=page_count,
        extracted_text=extracted,
    )


def _atomic_replace(source: Path, target: Path) -> None:
    with source.open("rb") as handle:
        os.fsync(handle.fileno())
    os.replace(source, target)
    directory_fd = os.open(target.parent, os.O_RDONLY)
    try:
        os.fsync(directory_fd)
    finally:
        os.close(directory_fd)


def render_review_pdf(
    markdown_path: Path,
    output_path: Path,
    *,
    expected_candidate_sha256: str,
    footer_text: str,
    max_pdf_bytes: int,
    timeout_seconds: int,
) -> PdfValidation:
    source = markdown_path.expanduser().resolve()
    target = output_path.expanduser().resolve()
    if not source.is_file():
        raise ReviewPdfError("Personal 候选文件不存在")
    actual_candidate_hash = file_sha256(source)
    if actual_candidate_hash != expected_candidate_sha256.lower():
        raise ReviewPdfError("Personal 候选 SHA-256 已变化")
    markdown = source.read_text(encoding="utf-8")
    title = markdown_title(markdown)
    target.parent.mkdir(parents=True, exist_ok=True)
    if target.exists():
        return validate_pdf(
            target,
            max_pdf_bytes=max_pdf_bytes,
            expected_title=title,
        )
    html_payload = build_html(markdown, document_title=title)
    temporary: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            prefix=".review-",
            suffix=".pdf",
            dir=target.parent,
            delete=False,
        ) as handle:
            temporary = Path(handle.name)
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(
                headless=True,
                timeout=timeout_seconds * 1000,
            )
            try:
                page = browser.new_page()
                page.set_default_timeout(timeout_seconds * 1000)
                page.set_content(html_payload, wait_until="load")
                page.pdf(
                    path=str(temporary),
                    format="A4",
                    print_background=True,
                    display_header_footer=True,
                    header_template="<span></span>",
                    footer_template=(
                        '<div style="width:100%;padding:0 16mm;'
                        'font-size:8px;color:#64748b;display:flex;'
                        'justify-content:space-between;">'
                        "<span>"
                        + html.escape(footer_text)
                        + "</span>"
                        '<span><span class="pageNumber"></span> / '
                        '<span class="totalPages"></span></span></div>'
                    ),
                    margin={
                        "top": "18mm",
                        "right": "16mm",
                        "bottom": "20mm",
                        "left": "16mm",
                    },
                )
            finally:
                browser.close()
        validation = validate_pdf(
            temporary,
            max_pdf_bytes=max_pdf_bytes,
            expected_title=title,
        )
        _atomic_replace(temporary, target)
        temporary = None
        return validation
    except (OSError, UnicodeError, subprocess.SubprocessError) as exc:
        raise ReviewPdfError(f"PDF 渲染或验证失败：{type(exc).__name__}") from exc
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)
