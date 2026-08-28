# MinerU Contract Extractor

基于 MinerU OCR 结果提取中文合同字段，并对缺失字段和 BOQ 明细进行复核。支持单个 PDF、合同目录和 ZIP 订单包，输出包含原文证据的 JSON，便于后续人工检查或规则处理。

## 功能

- 提取合同名称、编号、日期、交付信息、金额、币种、付款方式、发票类型和税率。
- 按合同主体提取公司名称、联系人、地址、银行账户等信息。
- 解析商业报价表和无单价的技术配置表。
- 对缺失的必填字段执行定向 OCR 复核。
- 通过独立 OCR 结果校验 BOQ 行数、行键和连续序号。
- 汇总同一订单包中的多份合同，同时保持合同级字段相互隔离。

无法从原文确认的值保持为 `null`。模板占位符、错位文本和非数值单价不会作为有效结果写入。

## 环境要求

- Python 3.10 或更高版本
- 可访问的 MinerU 兼容 `/file_parse` 接口

安装依赖：

```bash
python -m pip install -r requirements.txt
```

`pypdf` 用于 PDF 规范化、分页处理和 BOQ 扩展页复核。其余功能只依赖 Python 标准库。

## 配置

MinerU 的连接信息通过环境变量提供：

| 变量 | 默认值 | 说明 |
| --- | --- | --- |
| `MINERU_BASE_URL` | `http://127.0.0.1:8000` | MinerU 网关地址 |
| `MINERU_SERVER_URL` | 空 | 远端模型服务地址，可选 |
| `MINERU_API_TOKEN` | 空 | 接口令牌，可选 |
| `MINERU_BACKEND` | `vlm-http-client` | MinerU 后端 |
| `MINERU_LANGUAGE` | `ch` | OCR 语言 |

PowerShell 示例：

```powershell
$env:MINERU_BASE_URL = 'https://mineru.example.com'
$env:MINERU_API_TOKEN = 'replace-with-your-token'
$env:MINERU_BACKEND = 'vlm-http-client'
$env:MINERU_LANGUAGE = 'ch'
```

令牌只从环境变量读取，不会写入结果文件。不要将真实服务地址、令牌或合同数据提交到仓库。

## 使用方法

### 解析单份合同

```powershell
python scripts/extract_contracts.py C:\contracts\sample.pdf `
  --output C:\contract-results\sample `
  --normalize-pdf `
  --chunk-pages 5 `
  --chunk-retries 2 `
  --retry-missing `
  --verify-boq `
  --timeout 240
```

### 解析目录或 ZIP 订单包

```powershell
python scripts/extract_contracts.py C:\contracts `
  --output C:\contract-results\batch `
  --normalize-pdf --chunk-pages 5 --chunk-retries 2 `
  --retry-missing --verify-boq --timeout 240

python scripts/extract_contracts.py C:\orders\order-package.zip `
  --output C:\contract-results\order-package `
  --normalize-pdf --chunk-pages 5 --chunk-retries 2 `
  --retry-missing --verify-boq --timeout 240
```

常用参数：

| 参数 | 说明 |
| --- | --- |
| `--normalize-pdf` | 生成规范化上传副本，不修改原 PDF |
| `--chunk-pages N` | 将 PDF 按连续 N 页分块解析 |
| `--chunk-retries N` | 每个分块或定向页的重试次数，默认 `2` |
| `--retry-missing` | 对缺失的必填字段执行定向 OCR |
| `--verify-boq` | 独立复核 BOQ；需要可靠 BOQ 结果时应启用 |
| `--field-config PATH` | 指定字段注册表 |
| `--timeout SECONDS` | 单次 MinerU 请求超时，默认 `180` 秒 |

完整参数可通过以下命令查看：

```bash
python scripts/extract_contracts.py --help
```

## 字段配置

字段定义保存在 [`references/field_config.json`](references/field_config.json)。`contract` 用于合同级字段，`distributor` 用于主体字段；标记为 `required` 的合同字段缺失时会进入 `review.missing_fields`。

新增或合并字段：

```powershell
python scripts/manage_fields.py add `
  --name 'dealer_level' `
  --aliases 'dealer level,authorization level' `
  --scope distributor `
  --optional

python scripts/manage_fields.py list
```

字段结构和输出语义见 [`references/field_schema.md`](references/field_schema.md)。

## BOQ 校验

启用 `--verify-boq` 后，程序会比较首轮提取结果和独立 OCR 结果。只有行库存、归一化行键和连续序号均一致时，状态才会设为 `verified`：

```text
review.boq_completeness.status
├── verified              可进入后续规则处理
├── pending_verification  未执行独立复核
└── blocked               两轮结果不一致或明细不完整
```

`blocked` 和 `pending_verification` 都不应作为自动风险判断的输入。

需要比较多次独立提取结果时，可生成保守共识：

```bash
python scripts/boq_consensus.py run-1.extracted.json run-2.extracted.json --output consensus.json
```

只有在每次结果中都出现的 BOQ 行才会进入共识文件。

## 输出

程序在 `--output` 指定的目录中写入：

| 文件 | 内容 |
| --- | --- |
| `<stem>.mineru.json` | 首轮 MinerU 响应 |
| `<stem>.retry.mineru.json` | 缺失字段复核响应 |
| `<stem>.boq-review.mineru.json` | BOQ 独立复核响应 |
| `<stem>.boq-expanded-review.mineru.json` | BOQ 扩展页复核响应 |
| `<stem>.extracted.json` | 合同级提取和审计结果 |
| `<stem>.diagnostic.json` | 请求失败时的诊断信息 |
| `order.extracted.json` | 订单级汇总 |
| `summary.json` | 文件处理状态摘要 |

这些文件可能包含完整合同内容，应存放在受控目录中，不要提交到 Git。

## 项目结构

```text
mineru-contract-extractor/
├── .github/workflows/tests.yml     # GitHub Actions
├── agents/openai.yaml              # Codex UI 元数据
├── references/
│   ├── field_config.json           # 字段注册表
│   └── field_schema.md              # 输出字段说明
├── scripts/
│   ├── extract_contracts.py         # 合同提取入口
│   ├── manage_fields.py             # 字段配置工具
│   ├── boq_consensus.py             # BOQ 共识工具
│   └── package_open_source.py       # 源码归档工具
├── tests/
│   ├── test_extract_contracts.py
│   └── test_manage_fields.py
├── .gitignore
├── README.md
├── requirements.txt
├── SECURITY.md
└── SKILL.md                         # Codex Skill 指令
```

## 开发与测试

```bash
python -m unittest discover -s tests -v
```

生成源码归档：

```bash
python scripts/package_open_source.py --output mineru-contract-extractor.zip
```

归档脚本使用固定允许列表，不会包含运行结果、缓存、部署配置或合同数据。
