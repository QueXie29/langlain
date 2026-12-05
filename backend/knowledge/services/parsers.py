import logging
import re
from contextlib import closing
from importlib.metadata import version
from pathlib import Path

from langchain_core.documents import Document as SourceDocument

from .pdf_ocr import PdfOcrText, PdfPageOcr
from .source_documents import ParsedDocument, ParseWarning


logger = logging.getLogger(__name__)


class DocumentParseError(Exception):
    def __init__(self, message: str, *, warnings: list[ParseWarning] | None = None):
        super().__init__(message)
        self.warnings = warnings or []


def parse_document(path: str, extension: str) -> ParsedDocument:
    """Load ordered source blocks before chunking and remote embedding."""
    readers = {".txt": _read_text, ".md": _read_markdown, ".pdf": _read_pdf, ".docx": _read_docx}
    reader = readers.get(extension.lower())
    if reader is None:
        raise DocumentParseError(f"不支持的文件格式：{extension}")
    try:
        return reader(Path(path))
    except DocumentParseError:
        raise
    except Exception as exc:
        raise DocumentParseError(f"解析文件失败：{exc}") from exc


def _newlines(text: str) -> str:
    return text.replace("\x00", "").replace("\r\n", "\n").replace("\r", "\n")


def _read_decoded(path: Path) -> tuple[str, str]:
    data = path.read_bytes()
    encodings = ("utf-16",) if data.startswith((b"\xff\xfe", b"\xfe\xff")) else ("utf-8-sig", "gb18030")
    for encoding in encodings:
        try:
            text = data.decode(encoding)
        except UnicodeDecodeError:
            continue
        actual_encoding = "utf-8" if encoding == "utf-8-sig" and not data.startswith(b"\xef\xbb\xbf") else encoding
        return _newlines(text), actual_encoding
    raise DocumentParseError("无法识别文本文件编码，请转换为 UTF-8 后重试。")


def _append_block(result: ParsedDocument, text: str, common: dict, **metadata) -> None:
    if text.strip():
        result.blocks.append(SourceDocument(
            page_content=text.rstrip("\n"),
            metadata={**common, "block_index": len(result.blocks), **metadata},
        ))


def _read_text(path: Path) -> ParsedDocument:
    text, encoding = _read_decoded(path)
    result = ParsedDocument()
    common = {"file_type": "txt", "parser": "text", "parser_version": "1", "encoding": encoding}
    lines = text.splitlines(keepends=True)
    start = 0
    for index in range(len(lines) + 1):
        if index == len(lines) or not lines[index].strip():
            if start < index:
                _append_block(
                    result, "".join(lines[start:index]), common,
                    block_type="paragraph", line_start=start + 1, line_end=index,
                )
            start = index + 1
    return result


def _read_markdown(path: Path) -> ParsedDocument:
    from markdown_it import MarkdownIt

    text, encoding = _read_decoded(path)
    environment = {}
    tokens = MarkdownIt("commonmark").enable("table").parse(text, environment)
    lines = text.splitlines(keepends=True)
    result = ParsedDocument()
    common = {
        "file_type": "md", "parser": "markdown-it-py",
        "parser_version": version("markdown-it-py"), "encoding": encoding,
    }
    kinds = {
        "heading_open": "heading", "paragraph_open": "paragraph",
        "bullet_list_open": "list", "ordered_list_open": "list",
        "fence": "code", "code_block": "code", "table_open": "table",
        "blockquote_open": "blockquote", "hr": "thematic_break", "html_block": "html",
    }
    headings: dict[int, str] = {}
    index = 0
    while index < len(tokens):
        token = tokens[index]
        if token.level != 0 or token.map is None:
            index += 1
            continue
        start, end = token.map
        metadata = {
            "block_type": kinds.get(token.type, "paragraph"),
            "line_start": start + 1, "line_end": end,
        }
        if token.type == "heading_open":
            level = int(token.tag[1:])    #h1 h2 h3 -> 1 2 3
            heading = tokens[index + 1].content
            headings = {key: value for key, value in headings.items() if key < level}
            headings[level] = heading
            metadata["heading_level"] = level
        if token.type in {"fence", "code_block"}:
            metadata["code_language"] = token.info.strip().split()[0] if token.info.strip() else ""
        metadata["section_path"] = list(headings.values())
        # Keep original source: code indentation, list numbering, links and
        # table syntax survive, rather than becoming rendered HTML.
        _append_block(result, "".join(lines[start:end]), common, **metadata)
        if token.nesting == 1:
            depth = 1
            while depth and index + 1 < len(tokens):
                index += 1
                depth += tokens[index].nesting
        index += 1
    # Reference definitions are stored in the parser environment, not emitted
    # as block tokens. Preserve their URLs as source blocks as well.
    for reference in environment.get("references", {}).values():
        if reference.get("map"):
            start, end = reference["map"]
            _append_block(
                result, "".join(lines[start:end]), common,
                block_type="link_reference", line_start=start + 1, line_end=end,
            )
    result.blocks.sort(key=lambda block: block.metadata["line_start"])
    for block_index, block in enumerate(result.blocks):
        block.metadata["block_index"] = block_index
    return result


def _pdf_text_key(text: str) -> str:
    return "".join(text.split()).casefold()


def _is_pdf_page_label(text_key: str, number: int) -> bool:
    label = text_key.strip("-–—")
    return re.fullmatch(
        rf"{number}(?:[/／]\d+)?|第\d+页(?:[/／,，]?共?\d+页)?|page\d+(?:(?:of|[/／])\d+)?", label,
    ) is not None


def _ocr_adds_body(text: str, native_key: str, number: int) -> bool:
    for line in text.splitlines():
        key = _pdf_text_key(line)
        if any(char.isalnum() for char in key) and key not in native_key and not _is_pdf_page_label(key, number):
            return True
    return False


def _read_pdf_page(reader, index: int, ocr: PdfPageOcr, result: ParsedDocument, common: dict) -> None:
    number = index + 1
    native_failed = False
    try:
        native = _newlines(reader.pages[index].extract_text() or "")
    except Exception:
        native = ""
        native_failed = True
    native_key = _pdf_text_key(native)
    native_has_body = any(char.isalnum() for char in native_key) and not _is_pdf_page_label(native_key, number)
    try:
        regions = ocr.read_page(index, whole_page=not native_has_body)
    except Exception as exc:
        regions = [PdfOcrText(error=exc)]

    if native_key and (native_has_body or not regions):
        _append_block(result, native, common, block_type="page", page_number=number, extraction_method="native")
    elif not regions:
        code = "pdf_page_parse_failed" if native_failed else "pdf_empty_page"
        message = "文字层读取失败" if native_failed else "未提取到文字"
        result.warnings.append(ParseWarning(code, f"第 {number} 页{message}，且未检测到可识别的图片。", number))

    for region in regions:
        text = _newlines(region.text).strip()
        if region.error is None and _ocr_adds_body(text, native_key, number):
            metadata = {}
            if region.image_index is not None:
                metadata["image_index"] = region.image_index
            if region.caption and _pdf_text_key(region.caption) not in _pdf_text_key(text):
                first, separator, rest = text.partition("\n")
                if _pdf_text_key(region.caption).endswith(_pdf_text_key(first)):
                    text = region.caption + separator + rest
                else:
                    text = f"{region.caption}\n{text}"
            _append_block(
                result, text, common, block_type="image" if region.image_index is not None else "page",
                page_number=number, extraction_method="ocr", parser="rapidocr",
                parser_version=version("rapidocr"), **metadata,
            )
            continue
        if region.error is None and native_has_body and text and _pdf_text_key(text) in native_key:
            continue  # The native block already contains the complete figure text.
        location = f"第 {number} 页"
        if region.image_index is not None:
            location += f"的页内图片 {region.image_index}"
        if region.error is not None:
            logger.warning("PDF OCR failed at %s", location, exc_info=region.error)
            if isinstance(region.error, ImportError):
                code, message = "pdf_ocr_unavailable", "本地 OCR 不可用，请检查后端 OCR 依赖"
            else:
                code, message = "pdf_ocr_failed", "图片检查或 OCR 识别失败"
        else:
            code, message = "pdf_ocr_no_text", "OCR 未识别出可补充的正文"
        action = "已保留该页的原生文字" if native_has_body else "该页未入库"
        result.warnings.append(ParseWarning(code, f"{location}{message}，{action}。", number))


def _read_pdf(path: Path) -> ParsedDocument:
    from pypdf import PdfReader

    reader = PdfReader(str(path))
    if reader.is_encrypted:
        try:
            decrypted = reader.decrypt("")
        except Exception as exc:
            raise DocumentParseError("暂不支持有密码的 PDF。") from exc
        if not decrypted:
            raise DocumentParseError("暂不支持有密码的 PDF。")
    result = ParsedDocument()
    page_count = len(reader.pages)
    common = {
        "file_type": "pdf", "parser": "pypdf", "parser_version": version("pypdf"),
        "page_count": page_count,
    }
    with closing(PdfPageOcr(path)) as ocr:
        for index in range(page_count):
            _read_pdf_page(reader, index, ocr, result, common)
    if not result.blocks:
        detail = " ".join(warning.message for warning in result.warnings)
        raise DocumentParseError(
            f"PDF 未提取到可用文字。{detail or '文件不包含页面。'}", warnings=result.warnings,
        )
    return result


def _read_docx(path: Path) -> ParsedDocument:
    from docx import Document as DocxDocument
    from docx.table import Table
    from docx.text.paragraph import Paragraph

    document = DocxDocument(str(path))
    result = ParsedDocument()
    common = {"file_type": "docx", "parser": "python-docx", "parser_version": version("python-docx")}
    headings: dict[int, str] = {}
    paragraph_index = table_index = 0
    for item in document.iter_inner_content():
        if isinstance(item, Paragraph):
            paragraph_index += 1
            text = _newlines(item.text)
            if not text.strip():
                continue
            style_id = item.style.style_id if item.style else ""
            match = re.fullmatch(r"Heading\s*([1-9])", style_id, re.IGNORECASE)
            metadata = {"block_type": "paragraph", "paragraph_index": paragraph_index}
            if match:
                level = int(match.group(1))
                headings = {key: value for key, value in headings.items() if key < level}
                headings[level] = text.strip()
                metadata.update(block_type="heading", heading_level=level)
            _append_block(result, text, common, section_path=list(headings.values()), **metadata)
        elif isinstance(item, Table):
            table_index += 1
            rows = []
            nested = False
            has_content = False
            for row in item.rows:
                values = []
                for cell in row.cells:
                    nested = nested or bool(cell.tables)
                    has_content = has_content or bool(cell.text.strip())
                    values.append(_newlines(cell.text).replace("|", "\\|").replace("\n", "<br>"))
                rows.append("| " + " | ".join(values) + " |")
            if nested:
                result.warnings.append(ParseWarning(
                    "docx_nested_table", f"表格 {table_index} 含嵌套表格，当前仅提取外层单元格文字，请核对。",
                ))
            if not has_content:
                continue
            _append_block(
                result, "\n".join(rows), common,
                block_type="table", table_index=table_index, table_rows=len(rows),
                table_columns=len(item.columns), section_path=list(headings.values()),
            )
    return result

