# slice_joern — Java 漏洞程序切片分析工具

基于 [Joern](https://joern.io/) 静态分析框架，对 `input/data.json` 中记录的 Java 漏洞点提取**双向数据流切片（Backward & Forward Data-Flow Slice）**，为漏洞人工审查或机器学习模型提供完整的上下文代码片段。

---

## 目录

- [快速开始](#快速开始)
- [环境要求](#环境要求)
- [目录结构](#目录结构)
- [输入格式](#输入格式)
- [运行方式](#运行方式)
- [流水线架构](#流水线架构)
- [输出格式](#输出格式)
- [切片状态说明](#切片状态说明)
- [性能说明](#性能说明)
- [已知限制](#已知限制)

---

## 快速开始

```bash
# 激活 Conda 环境
conda activate slice_java

# 从项目根目录运行完整流水线
cd slice_joern
python src/main.py
```

结果写入 `output/` 目录，完成后打印汇总统计。

---

## 环境要求

| 依赖 | 版本 / 路径 |
|------|------------|
| Python | 3.11，Conda 环境 `slice_java` |
| Joern CLI | `/opt/joern-cli/`（含 `javasrc2cpg`、`joern-slice`） |
| Java | OpenJDK 21（运行 Joern） |

Joern 所需二进制：

```
/opt/joern-cli/frontends/javasrc2cpg/bin/javasrc2cpg
/opt/joern-cli/joern-slice
```

---

## 目录结构

```
slice_joern/
├── input/
│   ├── data.json                      # 漏洞记录数据集
│   └── repositories/
│       ├── systemds-2.1.0-rc3/        # Java 源码
│       └── systemds-3.1.0-rc1/        # Java 源码
├── workspace/                         # 运行时中间产物（可安全删除后重建）
│   ├── file_cpgs/                     # 每个源文件对应的 CPG（.bin）
│   ├── file_slices/                   # 每个源文件对应的切片图（.json / .failed）
│   └── _combined_*/                   # 联合切片临时文件
├── output/
│   ├── results.json                   # 完整切片结果（含 CPG 节点/边数据）
│   ├── results_simple.json            # 精简结果（原始字段 + 切片源码 + 备注）
│   ├── results_summary.json           # 汇总统计
│   └── chunks/                        # 分块中间文件
├── src/
│   ├── main.py                        # 流水线入口与编排
│   ├── build_cpg.py                   # Stage 1：构建单文件 CPG
│   ├── run_slice.py                   # Stage 2：运行 joern-slice
│   ├── extract_slice.py               # Stage 3：提取切片结果
│   └── utils.py                       # 共享路径常量与工具函数
└── docs/
    └── design.md                      # 详细设计文档
```

---

## 输入格式

`input/data.json` 为 JSON 数组，每条记录代表一个漏洞点，主要字段：

| 字段 | 说明 |
|------|------|
| `project` | 项目名（须与 `input/repositories/` 下子目录名一致） |
| `file` | 相对于项目根目录的 Java 文件路径 |
| `line` | 漏洞所在行号（字符串） |
| `code` | 该行源代码片段 |
| `extracted_cwe` | CWE 漏洞类型 |
| `severity` / `confidence` | 严重程度与置信度 |
| `vulnerabilityID` | 唯一漏洞标识 UUID |
| `securityTool` / `rule_id` | 检测工具及规则 |

对应源码须位于 `input/repositories/<project>/<file>`。

---

## 运行方式

所有命令在 `slice_joern/` 目录下执行：

```bash
# 完整流水线（Stage 1+2+3，默认）
python src/main.py

# 分阶段运行
python src/main.py --stage build     # 仅构建每文件 CPG
python src/main.py --stage slice     # 仅运行 joern-slice（需已有 CPG）
python src/main.py --stage extract   # 仅提取结果（需已有切片图）

# 常用选项
python src/main.py --force                        # 忽略缓存，重新构建所有产物
python src/main.py --project systemds-3.1.0-rc1   # 只处理指定项目
python src/main.py --workers 1                    # 并发数（默认 1，建议不超过 1）
python src/main.py --joern-timeout 150            # 每文件 joern-slice 超时秒数（默认 150）
```

---

## 流水线架构

```
input/data.json  +  input/repositories/<project>/
        │
        ▼ Stage 1  src/build_cpg.py
  workspace/file_cpgs/<project>/<rel_path>.bin     ← 单文件 CPG
        │
        ▼ Stage 2a  src/run_slice.py（逐文件，串行）
  workspace/file_slices/<project>/<rel_path>.json  ← 数据流切片图
        │  超时/失败 → .failed 哨兵，下次跳过
        ▼ Stage 2b  src/run_slice.py（联合切片兜底）
  对未能生成切片且行数 ≤ 500 的文件：合并为一个临时 CPG，
  运行一次 joern-slice，将结果拆分回各文件
        │
        ▼ Stage 3  src/extract_slice.py
  output/results.json + results_simple.json + results_summary.json
```

### Stage 1 — 单文件 CPG 构建

只为 `data.json` 实际引用的文件构建 CPG，避免分析整个项目。
产物按文件路径缓存于 `workspace/file_cpgs/`，已存在则跳过。

### Stage 2a — 逐文件数据流切片

对每个已有 CPG 的文件调用：

```
joern-slice -J-Xmx4g data-flow --slice-depth 5 <file.bin> -o <stem>
```

- 超时或失败写入 `.failed` 哨兵文件，后续运行直接跳过
- `--force` 可清除 `.failed` 并重试

### Stage 2b — 联合切片兜底

Stage 2a 失败且源文件 ≤ 500 行时，将同一项目的多个候选文件合并到临时目录，
一次性构建 CPG 并运行 joern-slice，只付出一次 JVM 启动开销（约 2–5 s）。

### Stage 3 — 切片提取

对每条 `data.json` 记录：

1. **定位目标节点**：在切片图中按 `(basename, lineNumber)` 查找 CPG 节点
2. **容错扩展**：若目标行无节点（注释/import/声明等），扩展到 ±10 行范围
3. **后向 BFS**：沿 `REACHING_DEF` 边反向遍历（最大深度 20），收集数据流前驱
4. **源码还原**：按节点行号读取原始 `.java` 文件，拼接为带行号的源码字符串
5. **文本兜底**：若 joern-slice 不可用，改用基于标识符频率的文本匹配；目标行为注释/常量时提取所在方法体（最多 50 行）

---

## 输出格式

### `output/results_simple.json`（推荐）

精简版：原始 data.json 全部字段 + 三个切片字段。

```json
{
  "project":          "systemds-2.1.0-rc3",
  "file":             "src/main/java/.../DataExpression.java",
  "line":             "84",
  "code":             "public static final String SQL_PASS = \"password\";",
  "extracted_cwe":    "CWE-798",
  "severity":         "CRITICAL",
  "vulnerabilityID":  "ed7e7a41-...",

  "slice_status":     "success",
  "slice_source_code": "  58: \tprivate static final Log LOG = ...\n  84: \t...\n",
  "slice_note":       ""
}
```

### `output/results.json`（完整版）

在精简版基础上额外包含：

- `target_nodes`：目标行对应的 CPG 节点列表
- `backward_slice_nodes`：后向 BFS 节点（什么定义流入目标行）
- `forward_slice_nodes`：前向 BFS 节点（目标行的定义流向何处）
- `slice_line_numbers`：切片涉及的所有源文件行号列表

### `output/results_summary.json`

```json
{
  "total": 7,
  "by_status": { "success": 2, "no_nodes_fallback": 3, "text_fallback": 2 },
  "by_project": { "systemds-2.1.0-rc3": 5, "systemds-3.1.0-rc1": 2 },
  "by_cwe": { "CWE-327": 2, "CWE-532": 2, "CWE-798": 1, "CWE-676": 1, "CWE-330": 1 }
}
```

---

## 切片状态说明

| `slice_status` | 含义 |
|----------------|------|
| `success` | 目标行有 CPG 节点，后向数据流切片成功 |
| `no_nodes_fallback` | 目标行无 CPG 节点（注释/import 等），改用 ±10 行范围内节点作起点，切片仍基于真实数据流图 |
| `text_fallback` | joern-slice 不可用（超时），改用文本标识符匹配；目标行为注释/常量时提取所在方法体 |
| `no_nodes` | 目标行及 ±10 行内均无 CPG 节点，且无文本兜底数据 |
| `no_source` | 项目无 Java 源码，无法构建 CPG |

---

## 性能说明

| 参数 | 默认值 | 说明 |
|------|--------|------|
| `--workers` | `1` | Joern JVM 启动开销大，并发 >1 会加剧资源争用 |
| `JVM_MAX_HEAP`（`utils.py`）| `4g` | joern-slice / javasrc2cpg JVM 堆上限；机器内存充足时可调大 |
| `--slice-depth` | `5` | 数据流图后向遍历深度；默认 20 会导致路径数 O(N²) 爆炸 |
| `--joern-timeout` | `150` | 单文件 joern-slice 超时（秒）；超时后自动降级 |

典型耗时（单文件，`--slice-depth 5`，`-Xmx4g`）：

| 文件大小 | CPG 大小 | 耗时 |
|----------|----------|------|
| ～50 行  | ～70 KB  | 3–5 s |
| ～250 行 | ～70 KB  | 5–30 s |
| ～2400 行 | ～490 KB | 60–120 s |
| ～4500 行 | ～380 KB | >150 s（超时） |

---

## 已知限制

1. **注释/import 行无数据流节点**
   目标行若为注释、import 语句或类声明，CPG 中没有对应数据流节点，切片从 ±10 行内的邻近节点出发，精确度受限。

2. **大文件超时降级为 text_fallback**
   CPG ≥ 380 KB（约 4000+ 行）的文件在 150 s 内可能无法完成 joern-slice，自动使用文本兜底。
   可适当增大 `--joern-timeout`，或降低 `--slice-depth`。

3. **合成节点污染 backward_slice_nodes**
   joern 为类型解析生成的合成节点可能引用超出源文件行数的行号，这些节点会出现在 `backward_slice_nodes` 中，但 `slice_source_code` 仅展示文件内有效行，不影响实际使用。

4. **跨文件数据流不可见**
   每个 CPG 仅包含单一源文件，跨文件（如外部库调用）的数据流链路不在切片范围内。
