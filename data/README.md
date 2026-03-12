# xlsx_to_json

将安全漏洞扫描结果（`.xlsx`）批量转换为 JSON 格式，并合并为统一数据集。

## 目录结构

```
data/
├── input/                        # 原始 xlsx 数据文件
│   ├── systemds-2.1.0-rc3.xlsx
│   └── systemds-3.1.0-rc1.xlsx
├── output/                       # 转换输出目录
│   ├── systemds-2.1.0-rc3.json  # 单项目 JSON（726 条）
│   ├── systemds-3.1.0-rc1.json  # 单项目 JSON（926 条）
│   └── data.json                 # 合并后的全量数据（1652 条）
├── xlsx_to_json.py               # 转换脚本
└── README.md
```

## 数据说明

每个 `.xlsx` 文件包含一个项目版本的安全漏洞扫描记录，字段如下：

| 字段 | 说明 |
|------|------|
| `project` | 所属项目版本（如 `systemds-2.1.0-rc3`） |
| `file` | 漏洞所在源文件路径（统一使用 `/` 分隔符） |
| `line` | 漏洞所在行号 |
| `column` | 漏洞所在列号 |
| `severity` | 严重程度（如 `CRITICAL`、`HIGH`） |
| `confidence` | 置信度 |
| `extracted_cwe` | CWE 编号（如 `CWE-676`） |
| `details` | 漏洞详情描述 |
| `type` | 漏洞类型 |
| `securityTool` | 扫描工具名称 |
| `language` | 编程语言 |
| `rule_id` | 规则 ID |
| `code` | 触发漏洞的代码片段 |
| `vulnerabilityID` | 漏洞唯一 ID |
| `commitAuthor` | 提交作者 |
| `commitEmail` | 提交邮箱 |
| `commitHash` | 提交哈希 |
| `commitMessage` | 提交信息 |
| `commitDate` | 提交时间 |
| `vulnHash` | 漏洞哈希 |
| `deprecatedHashes` | 已废弃的历史哈希 |
| `securityToolVersion` | 扫描工具版本 |
| `securityToolInfoUri` | 扫描工具信息链接 |
| `outer_vulnerabilityID` | 外部漏洞 ID |
| `outer_analysisID` | 外部分析 ID |
| `outer_createdAt` | 外部创建时间 |

## 环境依赖

- Python 3.8+
- [openpyxl](https://openpyxl.readthedocs.io/)

```bash
pip install openpyxl
```

## 使用方法

1. 将 `.xlsx` 文件放入 `input/` 目录
2. 运行脚本：

```bash
python xlsx_to_json.py
```

3. 转换结果输出到 `output/` 目录：
   - 每个 `.xlsx` 文件生成一个同名 `.json` 文件
   - 所有文件合并为 `output/data.json`

## 脚本处理逻辑

- 以 xlsx 第一行作为字段名（表头）
- `file` 字段中的 `\` 路径分隔符统一替换为 `/`
- 每条记录自动添加 `project` 字段（取自文件名），并置于首位
- 仅保留 `file` 字段以 `.java` 结尾的记录（不区分大小写）
- 脚本运行结束时会自动将所有单文件 JSON 合并为 `output/data.json`
- `datetime` 类型自动转换为 ISO 8601 字符串
- `None` 值保持为 JSON `null`
- 多 Sheet 的文件，输出文件名格式为 `<文件名>_<Sheet名>.json`
