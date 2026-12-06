import re

from langchain_text_splitters import RecursiveCharacterTextSplitter
from langchain_core.documents import Document as SourceDocument

from .source_documents import ParsedDocument


# Structured blocks stay whole so their block_type / code_language / table
# metadata remain exact; everything else is prose that may share a chunk.
STANDALONE_BLOCK_TYPES = frozenset({"code", "table", "html"})
# Pure layout markers carry no retrievable content.
SKIPPED_BLOCK_TYPES = frozenset({"thematic_break"})
BLOCK_SEPARATOR = "\n\n"


def normalize_text(text: str, *, preserve_layout: bool = False) -> str:
    text = text.replace("\x00", "").replace("\r\n", "\n").replace("\r", "\n")
    if preserve_layout:
        return text.strip("\n")
    text = re.sub(r"[ \t]+", " ", text)    # 一个或多个空格/Tab
    text = re.sub(r"\n{3,}", "\n\n", text)
    return text.strip()


def _validate(chunk_size: int, overlap: int) -> None:
    if overlap < 0 or chunk_size <= overlap:
        raise ValueError("chunk_size 必须大于 overlap，且 overlap 不能为负数。")


def chunk_text(
    text: str, chunk_size: int = 800, overlap: int = 120, *, preserve_layout: bool = False,
) -> list[str]:
    """Split recursively at paragraph/sentence boundaries, then characters."""
    _validate(chunk_size, overlap)
    text = normalize_text(text, preserve_layout=preserve_layout)
    if not text.strip():
        return []
    splitter = RecursiveCharacterTextSplitter(
        chunk_size=chunk_size,
        chunk_overlap=overlap,
        separators=["\n\n", "\n", "。", "！", "？", "!", "?", "；", ";", "，", ",", " ", ""],
        keep_separator="end",
        length_function=len,
        is_separator_regex=False,
        strip_whitespace=not preserve_layout,
    )
    return splitter.split_text(text)


def contextual_text(content: str, metadata: dict) -> str:
    """Text sent to the embedding and rerank models.

    A chunk such as "运行以下命令即可" says nothing about what it installs; the
    heading path does. Stored content stays verbatim for citations.
    """
    path = [str(title).strip() for title in metadata.get("section_path") or [] if str(title).strip()]
    if not path:
        return content
    return f"章节：{' > '.join(path)}{BLOCK_SEPARATOR}{content}"


def _section_path(block: SourceDocument) -> tuple:
    return tuple(block.metadata.get("section_path") or ())


def _group_key(block: SourceDocument) -> tuple:
    """Blocks may share a chunk only when every citation field agrees."""
    metadata = block.metadata
    return (
        _section_path(block), metadata.get("page_number"), metadata.get("extraction_method"),
        metadata.get("image_index"), metadata.get("parser"),
    )


def _is_heading(block: SourceDocument) -> bool:
    return block.metadata.get("block_type") == "heading"


def _redundant_headings(buffer: list[SourceDocument], following: SourceDocument | None) -> bool:
    """A heading-only chunk adds nothing when the next block lives in that section.

    Its title already reaches the models through ``contextual_text`` of the
    section's body chunks, and its location is shown via ``section_path``.
    """
    if following is None or not all(_is_heading(block) for block in buffer):
        return False
    path = _section_path(buffer[-1])
    return _section_path(following)[: len(path)] == path


def _merged_metadata(blocks: list[SourceDocument]) -> dict:
    first, last = blocks[0].metadata, blocks[-1].metadata
    metadata = {**first}
    metadata.pop("heading_level", None)  # Describes one block, not the merged chunk.
    body_types = list(dict.fromkeys(
        block.metadata.get("block_type") for block in blocks if not _is_heading(block)
    ))
    if body_types:
        metadata["block_type"] = body_types[0] if len(body_types) == 1 else "mixed"
    if len(blocks) > 1:
        metadata["block_count"] = len(blocks)
        if "line_end" in last:
            metadata["line_end"] = last["line_end"]
        if "paragraph_index" in last and last["paragraph_index"] != first.get("paragraph_index"):
            metadata["paragraph_end"] = last["paragraph_index"]
    metadata.update(part_index=0, part_count=1)
    return metadata


def _split_block(block: SourceDocument, chunk_size: int, overlap: int) -> list[SourceDocument]:
    parts = [part for part in chunk_text(block.page_content, chunk_size, overlap, preserve_layout=True) if part.strip()]
    return [
        SourceDocument(
            page_content=text,
            metadata={**block.metadata, "part_index": index, "part_count": len(parts)},
        )
        for index, text in enumerate(parts)
    ]

def chunk_document(parsed: ParsedDocument, chunk_size: int = 800, overlap: int = 120) -> list[SourceDocument]:
    """Pack consecutive prose blocks of one section/page into chunks of up to ``chunk_size``.

    Packing happens at block boundaries, so every chunk keeps an exact line /
    paragraph range and never crosses a section, page or OCR region. Blocks
    larger than ``chunk_size`` and structured blocks are split on their own.
    """
    _validate(chunk_size, overlap)
    blocks = [
        block for block in parsed.blocks
        if block.page_content.strip() and block.metadata.get("block_type") not in SKIPPED_BLOCK_TYPES
    ]
    chunks: list[SourceDocument] = []
    buffer: list[SourceDocument] = []
    size = 0

    def flush(following: SourceDocument | None) -> None:
        nonlocal buffer, size
        if buffer and not _redundant_headings(buffer, following):
            chunks.append(SourceDocument(
                page_content=BLOCK_SEPARATOR.join(block.page_content for block in buffer),
                metadata=_merged_metadata(buffer),
            ))
        buffer, size = [], 0

    for block in blocks:
        length = len(block.page_content)
        packable = block.metadata.get("block_type") not in STANDALONE_BLOCK_TYPES and length <= chunk_size
        if buffer and not (
            packable
            and _group_key(block) == _group_key(buffer[-1])
            and size + len(BLOCK_SEPARATOR) + length <= chunk_size
        ):
            flush(block)
        if packable:
            size = length if not buffer else size + len(BLOCK_SEPARATOR) + length
            buffer.append(block)
        else:
            chunks.extend(_split_block(block, chunk_size, overlap))
    flush(None)
    return chunks
