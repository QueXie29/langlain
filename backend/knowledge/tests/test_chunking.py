from pathlib import Path
from tempfile import TemporaryDirectory

from django.test import SimpleTestCase

from knowledge.services.chunking import chunk_text, normalize_text
from knowledge.services.chunking import chunk_document, contextual_text
from knowledge.services.parsers import parse_document
from knowledge.services.source_documents import ParsedDocument, source_location
from langchain_core.documents import Document as SourceDocument


class ChunkingTests(SimpleTestCase):
    def test_normalize_text(self):
        self.assertEqual(normalize_text("第一行  \r\n\r\n\r\n第二行"), "第一行 \n\n第二行")

    def test_short_text_is_one_chunk(self):
        self.assertEqual(chunk_text("这是一个短文档。", chunk_size=20, overlap=5), ["这是一个短文档。"])

    def test_chunks_overlap_and_do_not_loop(self):
        chunks = chunk_text("第一句。第二句。第三句。第四句。", chunk_size=10, overlap=2)
        self.assertGreater(len(chunks), 1)
        self.assertTrue(all(chunks))
        self.assertLess(len(chunks), 10)

    def test_rejects_invalid_configuration(self):
        with self.assertRaises(ValueError):
            chunk_text("text", chunk_size=10, overlap=10)

    def test_long_unbroken_text_preserves_overlap(self):
        text = "abcdefghijklmnopqrstuvwxyz"
        chunks = chunk_text(text, chunk_size=10, overlap=3)
        self.assertTrue(all(len(chunk) <= 10 for chunk in chunks))
        for previous, following in zip(chunks, chunks[1:]):
            self.assertEqual(previous[-3:], following[:3])
        self.assertEqual(chunks[0] + "".join(chunk[3:] for chunk in chunks[1:]), text)

    def test_chinese_punctuation_is_preserved(self):
        text = "第一句话。第二句话！第三句话？第四句话；"
        chunks = chunk_text(text, chunk_size=10, overlap=0)
        self.assertEqual("".join(chunks), text)
        self.assertTrue(all(len(chunk) <= 10 for chunk in chunks))

    def test_structured_chunks_keep_code_indentation_and_list_levels(self):
        code = "```python\ndef run():\n    if True:\n        return 1\n```"
        listing = "- parent\n  - child\n    - nested"
        parsed = ParsedDocument(blocks=[
            SourceDocument(page_content=code, metadata={"block_type": "code", "section_path": ["安装"]}),
            SourceDocument(page_content=listing, metadata={"block_type": "list"}),
        ])
        chunks = chunk_document(parsed)
        self.assertEqual([chunk.page_content for chunk in chunks], [code, listing])
        self.assertEqual(chunks[0].metadata["section_path"], ["安装"])

    def test_splitting_never_merges_pages_or_drops_location(self):
        text = "第一行\n    第二行\n第三行\n" * 10
        parsed = ParsedDocument(blocks=[
            SourceDocument(page_content=text, metadata={"block_type": "page", "page_number": 2}),
            SourceDocument(page_content="下一页", metadata={"block_type": "page", "page_number": 5}),
        ])
        chunks = chunk_document(parsed, chunk_size=40, overlap=0)
        self.assertGreater(len(chunks), 2)
        self.assertEqual("".join(chunk.page_content for chunk in chunks[:-1]), text.rstrip("\n"))
        self.assertTrue(all(chunk.metadata["page_number"] == 2 for chunk in chunks[:-1]))
        self.assertEqual(chunks[-1].metadata["page_number"], 5)

    def test_long_code_keeps_all_indentation_when_split(self):
        code = "```python\n" + "    value = 1\n        nested(value)\n" * 20 + "```"
        parsed = ParsedDocument(blocks=[SourceDocument(
            page_content=code,
            metadata={"block_type": "code", "code_language": "python", "line_start": 3, "line_end": 44},
        )])
        chunks = chunk_document(parsed, chunk_size=80, overlap=0)
        self.assertEqual("".join(chunk.page_content for chunk in chunks), code)
        self.assertTrue(all(chunk.metadata["code_language"] == "python" for chunk in chunks))
        self.assertTrue(all(len(chunk.page_content) <= 80 for chunk in chunks))


def _parse(name: str, content: str) -> ParsedDocument:
    with TemporaryDirectory() as directory:
        path = Path(directory) / name
        path.write_text(content, encoding="utf-8")
        return parse_document(str(path), path.suffix)


class BlockPackingTests(SimpleTestCase):
    def test_short_text_paragraphs_share_a_chunk_with_exact_line_range(self):
        parsed = _parse("note.txt", "第一段。\n\n第二段\n续行。\n\n第三段。")
        chunks = chunk_document(parsed, chunk_size=800, overlap=0)
        self.assertEqual(len(chunks), 1)
        self.assertEqual(chunks[0].page_content, "第一段。\n\n第二段\n续行。\n\n第三段。")
        self.assertEqual((chunks[0].metadata["line_start"], chunks[0].metadata["line_end"]), (1, 6))
        self.assertEqual(chunks[0].metadata["block_count"], 3)
        self.assertEqual(source_location(chunks[0].metadata), "第 1–6 行")

    def test_packing_respects_chunk_size_at_block_boundaries(self):
        paragraphs = [f"第{i}段" + "字" * 20 + "。" for i in range(6)]
        parsed = _parse("note.txt", "\n\n".join(paragraphs))
        chunks = chunk_document(parsed, chunk_size=60, overlap=0)
        self.assertTrue(all(len(chunk.page_content) <= 60 for chunk in chunks))
        self.assertEqual([chunk.page_content for chunk in chunks], [
            "\n\n".join(paragraphs[i:i + 2]) for i in range(0, 6, 2)
        ])
        self.assertEqual([chunk.metadata["line_start"] for chunk in chunks], [1, 5, 9])

    def test_heading_joins_its_body_and_sections_never_merge(self):
        parsed = _parse("guide.md", "# 手册\n\n## 安装\n\n先安装依赖。\n\n- 一\n- 二\n\n## 维护\n\n定期备份。")
        chunks = chunk_document(parsed)
        self.assertEqual([chunk.page_content for chunk in chunks], [
            "## 安装\n\n先安装依赖。\n\n- 一\n- 二", "## 维护\n\n定期备份。",
        ])
        self.assertEqual(chunks[0].metadata["section_path"], ["手册", "安装"])
        self.assertEqual(chunks[0].metadata["block_type"], "mixed")
        self.assertNotIn("heading_level", chunks[0].metadata)
        self.assertEqual(chunks[1].metadata["block_type"], "paragraph")

    def test_heading_before_code_is_carried_by_section_path_not_a_tiny_chunk(self):
        code = "```bash\npip install app\n```"
        parsed = _parse("guide.md", f"## 安装\n\n{code}\n\n## 空章节\n\n## 结尾\n\n完。")
        chunks = chunk_document(parsed)
        self.assertEqual([chunk.page_content for chunk in chunks], [code, "## 空章节", "## 结尾\n\n完。"])
        self.assertEqual(chunks[0].metadata["block_type"], "code")

    def test_heading_only_document_is_still_indexed(self):
        chunks = chunk_document(_parse("title.md", "# 只有标题"))
        self.assertEqual([chunk.page_content for chunk in chunks], ["# 只有标题"])

    def test_ocr_region_and_native_page_text_stay_separate(self):
        parsed = ParsedDocument(blocks=[
            SourceDocument(page_content="正文", metadata={"block_type": "page", "page_number": 1, "extraction_method": "native"}),
            SourceDocument(page_content="图中文字", metadata={
                "block_type": "image", "page_number": 1, "extraction_method": "ocr", "image_index": 1,
            }),
        ])
        self.assertEqual([chunk.page_content for chunk in chunk_document(parsed)], ["正文", "图中文字"])

    def test_merged_docx_paragraphs_report_a_paragraph_range(self):
        parsed = ParsedDocument(blocks=[
            SourceDocument(page_content=text, metadata={"block_type": "paragraph", "paragraph_index": index, "section_path": []})
            for index, text in ((2, "甲。"), (3, "乙。"), (5, "丙。"))
        ])
        chunks = chunk_document(parsed)
        self.assertEqual(len(chunks), 1)
        self.assertEqual(source_location(chunks[0].metadata), "段落 2–5")

    def test_invalid_configuration_is_rejected_even_without_splitting(self):
        with self.assertRaises(ValueError):
            chunk_document(ParsedDocument(), chunk_size=10, overlap=10)


class ContextualTextTests(SimpleTestCase):
    def test_section_path_prefixes_model_text(self):
        self.assertEqual(
            contextual_text("运行以下命令即可。", {"section_path": ["手册", "安装", " "]}),
            "章节：手册 > 安装\n\n运行以下命令即可。",
        )

    def test_text_without_sections_is_unchanged(self):
        for metadata in ({}, {"section_path": []}, {"page_number": 2}):
            self.assertEqual(contextual_text("正文", metadata), "正文")
