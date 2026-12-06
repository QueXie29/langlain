"""Shared results and source locations for parsing, indexing and answering."""

from dataclasses import asdict, dataclass, field

from langchain_core.documents import Document as SourceDocument

'''假如没有 @dataclass需要自己编写
class ParseWarning:    
    def __init__(self, code, message, page_number=None):        
        self.code = code       
        self.message = message        
        self.page_number = page_number
使用 @dataclass 就可以省略这些重复代码。'''
@dataclass(frozen=True)  # frozen=True 表示数据类初始化后不允许通过普通属性赋值来修改字段。
class ParseWarning:
    code: str
    message: str
    page_number: int | None = None


@dataclass
class ParsedDocument:
    blocks: list[SourceDocument] = field(default_factory=list)
    warnings: list[ParseWarning] = field(default_factory=list)

    @property
    def text_length(self) -> int:
        return sum(len(block.page_content) for block in self.blocks)

    def warning_dicts(self) -> list[dict]:
        return [asdict(warning) for warning in self.warnings]


# Copy source fields deliberately; embedding configuration and storage paths are
# not part of a public citation. Old chunks without these fields remain usable.
SOURCE_METADATA_FIELDS = (
    "file_type", "parser", "parser_version", "encoding", "block_type", "block_index",
    "section_path", "heading_level", "code_language", "page_number", "page_count", "extraction_method", "image_index",
    "line_start", "line_end", "paragraph_index", "table_index", "table_rows",
    "table_columns", "part_index", "part_count", "block_count", "paragraph_end",
)


def source_metadata(metadata: dict) -> dict:
    return {key: metadata[key] for key in SOURCE_METADATA_FIELDS if key in metadata}


def source_location(metadata: dict) -> str:
    parts = []
    if metadata.get("page_number"):
        page = f"第 {metadata['page_number']} 页"
        parts.append(f"{page}（OCR）" if metadata.get("extraction_method") == "ocr" else page)
        if metadata.get("image_index"):
            parts.append(f"页内图片 {metadata['image_index']}")
    elif metadata.get("line_start"):
        start, end = metadata["line_start"], metadata.get("line_end", metadata["line_start"])
        parts.append(f"第 {start} 行" if start == end else f"第 {start}–{end} 行")
    elif metadata.get("table_index"):
        parts.append(f"表格 {metadata['table_index']}")
    elif metadata.get("paragraph_index"):
        start, end = metadata["paragraph_index"], metadata.get("paragraph_end", metadata["paragraph_index"])
        parts.append(f"段落 {start}" if start == end else f"段落 {start}–{end}")
    if metadata.get("section_path"):
        parts.append(" / ".join(metadata["section_path"]))
    return " · ".join(parts)
