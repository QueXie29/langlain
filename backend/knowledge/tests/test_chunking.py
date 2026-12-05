from django.test import SimpleTestCase

from knowledge.services.chunking import chunk_text, normalize_text
from knowledge.services.chunking import chunk_document
from knowledge.services.source_documents import ParsedDocument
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
