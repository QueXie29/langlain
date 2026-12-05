# 文档加载与来源元数据

四种格式使用不同的读取器，统一返回 `ParsedDocument`。`blocks` 保存有序的 LangChain `Document`，`warnings` 保存解析提示。PDF 扫描页在本机识别。读取结果通过检查后才进行切分和向量化。

## 各格式行为

| 格式 | 内容单元 | 来源位置与结构 |
| --- | --- | --- |
| TXT | 自然段 | 严格解码 UTF-8／UTF-8 BOM／GB18030；带 BOM 的 UTF-16 也支持；保存编码与原文行号范围 |
| Markdown | 顶层标题、段落、列表、代码、表格、引用等 | `markdown-it-py` CommonMark + 表格扩展；保留原始 Markdown、缩进、围栏、列表编号、链接定义及标题路径 |
| PDF | 页面正文及混排页内的插图 | `pypdf` 提取原生文字，PDFium 和 RapidOCR 识别扫描页或可见插图。每个来源块保留原始页码 |
| DOCX | 按正文顺序出现的段落或表格 | `iter_inner_content()` 保留顺序；内置 Heading 样式识别章节；保存段落／表格序号和表格行列数 |

DOCX 表格按原始行序保留单元格，单元格中的换行转为 `<br>`；没有假设每张表的第一行一定是表头。嵌套表格暂不完整解析，会产生可见提示。DOCX 图片、文本框、复杂修订和自定义标题样式不属于本轮解析范围，不生成推算页码。PDF OCR 输出阅读文本，多栏顺序和表格行列关系需要对照原页核实。

## 元数据传递

```text
parse_document
  → ParsedDocument.blocks（原文与位置）
  → chunk_document（块内切分、继承元数据）
  → DocumentChunk.content / metadata
  → UserDocumentRetriever（明确选择可返回的来源字段）
  → RAG 上下文与 sources
  → 前端引用来源与保留缩进的原文
```

元数据包含 `file_type`、`parser`、`parser_version`、`block_type` 和从 0 开始的 `block_index`。按格式补充：

- TXT / Markdown：从 1 开始且两端包含的 `line_start`、`line_end`。
- PDF 保存原始 `page_number`、`page_count` 和 `extraction_method`。原生文字标记为 `native`，OCR 正文标记为 `ocr` 并记录 RapidOCR 版本。整页扫描引用显示为“第 3 页（OCR）”。混排插图使用 `block_type=image`，并通过从 1 开始的 `image_index` 显示页内图片序号。
- Markdown / DOCX：`section_path`，标题块还包含 `heading_level`。
- Markdown 代码：`code_language`，未指定时为空字符串。
- DOCX：从 1 开始的 `paragraph_index` 或 `table_index`，表格另含 `table_rows`、`table_columns`。
- 切分结果：从 0 开始的 `part_index` 与 `part_count`。

后续切分保留空格、Tab、代码缩进、列表层级及块内空行。每个来源块单独切分，不跨页合并；超长块仍按配置切分，元数据定位的是原始块的范围，不声称精确到片段内的每一个字符。当前不保证超长 Markdown 片段中的代码围栏各自闭合，代码语言和块类型仍会保留。

入库时合并原始文件名、向量模型及维度，保留现有模型隔离条件。检索返回来源字段、文档身份与排序分，不回传内部存储路径和向量配置。旧片段缺少来源字段时仍使用原有引用形式。

## PDF 扫描识别与逐页提示

上传和重新索引都会读取每页的原生文字，并检查实际绘制的图片。纯图片页和只有页码的扫描页使用整页 OCR。有原生正文的页面则保留正文，并分别对可见插图运行 OCR。图片区域的长边至少为 36 个 PDF 单位、短边至少为 6 个单位，较小的装饰图标会跳过。正文长度与插图占整页面积的比例均不影响识别。

整页渲染目标为 200 DPI，插图按页面中的可见区域裁切，并参考原图分辨率保留小字。两种方式的渲染长边均限制为 2000 像素。图中文字带有新增内容时会生成独立来源块，邻近的“图 1”或“Figure 1”等图题随正文进入检索与引用。图片识别失败时保留同页原生文字和其他成功的图片。RapidOCR 使用随依赖安装的本地 CPU 模型。[RapidOCR 使用说明](https://rapidai.github.io/RapidOCRDocs/main/install_usage/rapidocr/usage/)

| `code` | 判断及行为 |
| --- | --- |
| `pdf_empty_page` | 未检测到文字或可见图片，可能为空白页或仅含矢量图形 |
| `pdf_ocr_no_text` | 候选扫描页未识别出可补充的正文。保留已有的原生正文，否则跳过该页 |
| `pdf_ocr_unavailable` | 后端缺少 OCR 或渲染依赖。安装后端依赖后可重新索引 |
| `pdf_ocr_failed` | 页面检查、渲染或识别失败。提示中说明保留了原生文字还是跳过该页 |
| `pdf_page_parse_failed` | 原生文字层读取失败，且未找到可用于 OCR 的图片 |

存在可用正文时，系统索引成功的页面，并按原始页码列出其余页面的提示。全篇均无可用正文时，文档标记为处理失败。

诊断保存在 `Document.parse_warnings`，上传、列表和重新索引命令都能查看。即使随后向量化失败，也保留本次已经获得的诊断。

## 升级与验证

从仓库根目录执行：

```powershell
.\backend\.venv\Scripts\python.exe -m pip install -r backend/requirements.txt
.\backend\.venv\Scripts\python.exe backend/manage.py migrate
```

已有扫描件和曾经遗漏的扫描页需要从已保存的源文件重新索引，才能检索新识别的正文。重新索引会调用向量 API 并产生用量，可按用户选择范围。

```powershell
.\backend\.venv\Scripts\python.exe backend/manage.py reindex_documents --user-id 1
```

测试包含纯图片扫描件、带原生页码的扫描件，以及在正文旁嵌入小幅插图的混排页。测试实际执行本地识别，并验证旋转与裁切、同页插图部分失败，以及图片内的数值进入上传索引和回答引用。测试中的远程向量和问答调用使用模拟结果。SQLite 模式会跳过真实 PostgreSQL 向量距离测试。
