# Java 漏洞切片分析系统 —— 项目设计文档

## 1. 项目概述

本项目基于 Joern 静态分析框架，对 `input/data.json` 中记录的 Java 漏洞点进行**程序切片**（Program Slicing）分析，提取每个漏洞点的后向数据流切片（Backward Data-Flow Slice），为后续人工审查或机器学习模型提供上下文信息。

### 目标
- 对 `input/data.json` 中的每条漏洞记录，定位其目标 Java 源文件及行号
- 使用 Joern 构建代码属性图（CPG，Code Property Graph）
- 提取从漏洞行出发的后向数据流切片
- 将结果输出到 `output/` 目录

---

## 2. 输入数据

### 2.1 `input/data.json`

共 **1652 条**漏洞记录，字段含义：

| 字段 | 含义 |
|------|------|
| `project` | 项目名称（`systemds-2.1.0-rc3` 或 `systemds-3.1.0-rc1`） |
| `file` | 相对于项目根目录的 Java 文件路径 |
| `line` | 漏洞所在行号（字符串） |
| `code` | 该行的源代码片段 |
| `vulnerabilityID` | 唯一漏洞标识 UUID |
| `extracted_cwe` | CWE 漏洞类型 |
| `severity` / `confidence` | 严重程度与置信度 |
| `securityTool` / `rule_id` | 检测工具及规则 |

**统计：**
- `systemds-2.1.0-rc3`：726 条，276 个唯一文件
- `systemds-3.1.0-rc1`：926 条，335 个唯一文件

**CWE 类型分布：** CWE-89, CWE-78, CWE-798, CWE-676, CWE-330, CWE-327, CWE-532, CWE-209, CWE-276, CWE-611, CWE-704

### 2.2 `input/repositories/`

- `systemds-3.1.0-rc1/`: 包含完整 Java 源代码（`src/main/java/` 下 1383 个 `.java` 文件）
- `systemds-2.1.0-rc3/`: **仅含编译产物**（`target/*.jar`），无 Java 源代码

---

## 3. 环境与工具

| 工具 | 版本/路径 | 用途 |
|------|----------|------|
| Python | 3.11（conda env: `slice_java`） | 流程编排 |
| Joern | 4.0.455（`/opt/joern-cli/`） | CPG 构建与切片 |
| `javasrc2cpg` | `/opt/joern-cli/frontends/javasrc2cpg/bin/javasrc2cpg` | Java 源码 → CPG |
| `joern-slice` | `/opt/joern-cli/joern-slice` | 从 CPG 提取数据流切片 |
| Java | OpenJDK 21 | 运行 Joern |

> **限制**：`jimple2cpg`（字节码分析前端）二进制缺失，无法直接分析 `.class`/`.jar` 文件。

---

## 4. 架构设计

```
input/data.json
input/repositories/<project>/src/
          │
          ▼
┌─────────────────────────────────────────────────────────────┐
│  Stage 1: CPG 构建 (src/build_cpg.py)                      │
│  javasrc2cpg <filtered_src_dir> -o workspace/cpg_<proj>.bin │
└──────────────────────┬──────────────────────────────────────┘
                       │
                       ▼
┌─────────────────────────────────────────────────────────────┐
│  Stage 2: 数据流切片图生成 (src/run_slice.py)               │
│  joern-slice data-flow <cpg> -o workspace/slice_<proj>.json │
└──────────────────────┬──────────────────────────────────────┘
                       │
                       ▼
┌─────────────────────────────────────────────────────────────┐
│  Stage 3: 切片提取与匹配 (src/extract_slice.py)            │
│  对每条 data.json 记录，在图中找到目标行对应节点           │
│  沿 REACHING_DEF 边反向 BFS，得到后向切片子图              │
└──────────────────────┬──────────────────────────────────────┘
                       │
                       ▼
          output/results.json
          output/results_summary.json
```

### 4.1 Stage 1：CPG 构建

只为 data.json 中**实际引用的文件**构建 CPG（335 个文件），而非整个项目（1383 个文件），以节省时间。

```
workspace/
  src_systemds-3.1.0-rc1/  ← 过滤后的源文件（保留目录结构）
  cpg_systemds-3.1.0-rc1.bin  ← 生成的 CPG
```

### 4.2 Stage 2：数据流切片图生成

`joern-slice data-flow` 在 CPG 上生成全局数据流切片图，输出格式：

```json
{
  "$type": "DataFlowSlice",
  "nodes": [
    {
      "id": 12345,
      "code": "seed",
      "lineNumber": 33,
      "columnNumber": 29,
      "label": "METHOD_PARAMETER_IN",
      "parentFile": "UniformPRNGenerator.java",
      "parentMethod": "org.apache.sysds.runtime.util.UniformPRNGenerator.<init>:void(long)",
      "typeFullName": "long"
    }
  ],
  "edges": [
    { "src": 111, "dst": 222, "label": "REACHING_DEF" }
  ]
}
```

边语义：`src` 的定义**可达** `dst`（数据从 src 流向 dst）。

### 4.3 Stage 3：切片提取

对每条 data.json 记录：

1. **定位目标节点**：在切片图中找 `parentFile` 匹配且 `lineNumber == line` 的节点
2. **容忍策略**：若精确行无节点（如注释行、import 行），则在 ±5 行范围内搜索
3. **后向 BFS**：从目标节点沿 `REACHING_DEF` 边反向遍历（最大深度 20），收集所有可达前驱节点
4. **源码还原**：读取原始 `.java` 文件，将切片节点的行号映射回实际代码行
5. **输出**：写入 `output/results.json`

---

## 5. 输出格式

### `output/results.json`

每条记录保留原始 data.json 字段，并追加以下切片字段：

```json
{
  "vulnerabilityID": "ed7e7a41-...",
  "project": "systemds-3.1.0-rc1",
  "file": "src/main/java/.../UniformPRNGenerator.java",
  "line": 22,
  "code": "import java.util.Random;",
  "severity": "HIGH",
  "extracted_cwe": "CWE-330",
  
  "slice_status": "success",
  "target_nodes": [...],
  "backward_slice_nodes": [
    {
      "id": 111669149698,
      "code": "long seed",
      "lineNumber": 33,
      "label": "METHOD_PARAMETER_IN",
      "parentMethod": "UniformPRNGenerator.<init>:void(long)"
    }
  ],
  "slice_line_numbers": [22, 33, 34, 38, 39],
  "slice_source_code": "// actual source lines joined by \\n"
}
```

`slice_status` 取值：

| 值 | 含义 |
|----|------|
| `success` | 找到目标节点，切片成功 |
| `no_nodes` | 目标行无 CPG 节点（注释/import 等），仅返回 ±5 行节点 |
| `no_source` | 该项目无源码，无法构建 CPG（仅 2.1.0-rc3） |

### `output/results_summary.json`

```json
{
  "total": 1652,
  "success": 726,
  "no_nodes": 200,
  "no_source": 726,
  "by_project": {...},
  "by_cwe": {...}
}
```

---

## 6. 已知限制

### 6.1 systemds-2.1.0-rc3 无源码

`systemds-2.1.0-rc3` 的 `input/repositories/` 下仅有编译 JAR（`target/systemds-2.2.0.jar`），无 Java 源文件。Joern 的 `javasrc2cpg` 前端需要源代码，`jimple2cpg`（字节码前端）在当前 Joern 安装中二进制缺失。

**影响**：726 条 2.1.0-rc3 记录将被标记为 `slice_status: no_source`，不产生切片数据。

**解决方案**（需人工介入）：  
1. 将 `systemds-2.1.0-rc3` 的源码放置到 `input/repositories/systemds-2.1.0-rc3/src/main/java/` 下，重新运行流程  
2. 或安装完整版 Joern（含 `jimple2cpg`），对 JAR 直接进行字节码分析

### 6.2 切片图仅包含数据流节点

`joern-slice data-flow` 输出仅包含出现在数据流路径上的节点（变量定义、参数、调用），不含控制流节点（if/for 等）。纯注释行、import 语句等没有对应 CPG 节点。

### 6.3 跨项目数据流

每个项目的 CPG 独立构建，不包含外部依赖（如 Apache Commons 等库）的数据流。

---

## 7. 目录结构

```
slice_joern/
├── input/
│   ├── data.json                    # 漏洞数据集（1652 条）
│   └── repositories/
│       ├── systemds-2.1.0-rc3/      # 仅 JAR，无源码
│       └── systemds-3.1.0-rc1/      # 含完整源码
├── workspace/
│   ├── src_systemds-3.1.0-rc1/      # 过滤后的源文件副本
│   ├── cpg_systemds-3.1.0-rc1.bin   # 构建的 CPG
│   └── slice_systemds-3.1.0-rc1.json # 数据流切片图
├── output/
│   ├── results.json                 # 所有条目的切片结果
│   └── results_summary.json         # 汇总统计
├── src/
│   ├── main.py                      # 流程入口
│   ├── build_cpg.py                 # CPG 构建
│   ├── run_slice.py                 # joern-slice 执行
│   ├── extract_slice.py             # 切片提取
│   └── utils.py                     # 工具函数
└── docs/
    └── design.md                    # 本文件
```

---

## 8. 运行方式

```bash
conda activate slice_java

# 运行完整流程
python src/main.py

# 仅构建 CPG
python src/main.py --stage build

# 仅运行切片提取（CPG 已存在时）
python src/main.py --stage slice

# 仅提取结果（CPG 和切片图已存在时）
python src/main.py --stage extract

# 强制重建（忽略缓存）
python src/main.py --force
```
