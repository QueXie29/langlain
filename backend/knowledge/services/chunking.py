import re

from langchain_text_splitters import RecursiveCharacterTextSplitter
from langchain_core.documents import Document as SourceDocument

from .source_documents import ParsedDocument


def normalize_text(text: str, *, preserve_layout: bool = False) -> str:
    text = text.replace("\x00", "").replace("\r\n", "\n").replace("\r", "\n")
    if preserve_layout:
        return text.strip("\n")
    text = re.sub(r"[ \t]+", " ", text)    # 一个或多个空格/Tab
    text = re.sub(r"\n{3,}", "\n\n", text)
    return text.strip()


def chunk_text(
    text: str, chunk_size: int = 800, overlap: int = 120, *, preserve_layout: bool = False,
) -> list[str]:
    """Split recursively at paragraph/sentence boundaries, then characters."""
    if overlap < 0 or chunk_size <= overlap:
        raise ValueError("chunk_size 必须大于 overlap，且 overlap 不能为负数。")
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


def chunk_document(parsed: ParsedDocument, chunk_size: int = 800, overlap: int = 120) -> list[SourceDocument]:
    """Split inside source blocks so page/section boundaries cannot disappear."""
    chunks = []
    for block in parsed.blocks:
        parts = chunk_text(block.page_content, chunk_size, overlap, preserve_layout=True)
        for index, text in enumerate(parts):
            if text.strip():
                chunks.append(SourceDocument(
                    page_content=text,
                    metadata={**block.metadata, "part_index": index, "part_count": len(parts)},
                ))
    return chunks
