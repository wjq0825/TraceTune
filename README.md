# TraceTune — 基于 `.eprj3` 与 CLI 的高速 PCB 约束检查与自动等长/布线调优引擎

> **参赛赛道**：工具生态赛道（CLI / SDK / MCP）  
> **官方话题**：`#嘉立创EDA AI生态热身赛`

**TraceTune** 是面向 **嘉立创 EDA 专业版（`.eprj3` / `.epcb2` 与 `lceda-pro` CLI）** 的开源高速 PCB 约束检查与确定性自动等长调优引擎。  
它采用 **「确定性计算几何 + 多子窗口避障启发式求解 + 双模官方校验闭环 + 标准 MCP Server + 可选多模型诊断层」** 架构，既可在离线/CI 环境中毫秒级处理 `.epcb2` 工程，也能无缝桥接 `lceda-pro` CLI 执行官方 `format validate` 与原生 DRC 复验。

---

## 核心特性

1. **无损 `.eprj3` / `.epcb2` 编解码器（[codec.py](src/tracetune/codec.py)）**
   - 严格遵循官方 `header||{payload}|` + `LF` 多文档记录流协议，原样保留未改动图元字节、单调递增 `ticket` 与 16 位 hex `id`。
   - 所有调优前/后的基准 `.epcb2` 文件均通过官方 `lceda-pro format validate`（`error: 0, warning: 0`）。
2. **高速 PCB 物理与 SI 约束分析器（[analyzer.py](src/tracetune/analyzer.py)、[constraints.py](src/tracetune/constraints.py)）**
   - 精确提取 `NET`（`equalLengthGroupName` / `differentialName`）、`LINE`、`ARC`、`VIA`（`propagationDelay`）与 `PAD_NET`（`padLen` / `propagationDelay`），计算物理长度、分层长度、飞行时间（ToF）与组内/对内 Skew。
   - 内置 5 大高速 SI/几何规则核查：**等长组偏斜**、**差分对内偏斜**、**差分对耦合度（Uncoupled Ratio）**、**3W 并行串扰耦合**、**90°/锐角拐角**、**参考平面跨分割（Split-Plane Crossing）**。
3. **多子窗口避障 45° 蛇形等长求解器（[meander.py](src/tracetune/meander.py)、[geometry.py](src/tracetune/geometry.py)）**
   - 基于 2D 网格空间索引（`SpatialObstacleIndex`）扫描每条走线的无障碍法向走廊，自动绕开过孔阵、相邻走线和板框，在最宽可用子窗口内生成精确 45° 倒角蛇形线。
   - 面对 `locked: true` 走线或物理不可达走廊时自动安全降级，绝不引入非法碰撞或短路。
4. **CLI + MCP Server + SVG/Markdown 报告 + 多模型兼容层**
   - 零第三方依赖即可运行全部核心功能与 **JSON-RPC 2.0 `stdio` MCP Server**（[mcp_server.py](src/tracetune/mcp_server.py)），支持 Claude Code / Cursor / Trae / QoderWork / Google Antigravity / 嘉立创专用 Agent 直接调用。
   - 内置 13 家国内外主流大模型厂商统一适配层（[llm_advisor.py](src/tracetune/llm_advisor.py)）及一键兼容性矩阵脚本（[run_model_compat_matrix.py](scripts/run_model_compat_matrix.py)）。

---

## 安装与环境要求

- **Python**：`>= 3.11`（核心引擎、CLI、MCP Server、SVG/Markdown 报告均为纯标准库零依赖）
- **嘉立创 EDA 专业版（可选，用于 `validate` 与原生 DRC 复验）**：`>= V4.1.70`（支持通过 `LCEDA_PRO_BIN` 环境变量或自动探测）

```bash
# 克隆仓库后以开发模式安装（或直接设置 PYTHONPATH=src）
pip install -e .
```

---

## 3 个可运行基准测试案例与预期输出

一键运行全部 3 个内置基准案例（自动生成调优后 `.epcb2`、前后对比 SVG 图和汇总 JSON）：

```bash
PYTHONPATH=src python examples/run_benchmarks.py
```

| 案例 | 场景说明 | 运行命令 | 实测预期结果 |
| :--- | :--- | :--- | :--- |
| **Case 1** | DDR 字节组（`DDR_BYTE0`，6 线含 `DDR_DQS0` 差分对 + GND 过孔避障） | `PYTHONPATH=src python -m tracetune.cli tune examples/case1_ddr_byte_lane/ddr_byte0.epcb2 --group DDR_BYTE0 -o outputs/case1_tuned.epcb2` | Skew **`297.00 -> 0.00 mil`**，违例 `2 -> 0`，官方 `format validate` 0 Error |
| **Case 2** | MIPI 高速差分对 + PWM 3W 串扰 + 90° 拐角 + **L2 地平面跨分割** | `PYTHONPATH=src python -m tracetune.cli analyze examples/case2_diff_pair_si/mipi_diff.epcb2` 及 `--group MIPI_CLK` 调优 | `MIPI_CLK` 对内 Skew **`40.00 -> 0.00 mil`**，精准检出跨分割、3W 串扰与直角 |
| **Case 3** | 高密度 BGA 8 过孔走廊避障 + `locked: true` 异常工况降级 | `PYTHONPATH=src python -m tracetune.cli tune examples/case3_bga_dense_obstacle/bga_stress.epcb2 --group QSPI_BUS -o outputs/case3_tuned.epcb2` | `QSPI_D0` 自动避开 8 颗过孔补长至 **`849.999 mil`**（目标 `850.0`），锁定线安全降级 |

### 一键全量评审验证（单元测试 + 3 大案例 + 语义 Diff + HTML 可视化报告 + 官方格式校验）

```bash
python scripts/verify_all.py
```

### 生成 Markdown / 交互式 HTML 前后对比报告、语义 Diff 与在线校验

```bash
# 生成调优前后对比 Markdown 报告
PYTHONPATH=src python -m tracetune.cli report examples/case1_ddr_byte_lane/ddr_byte0.epcb2 --group DDR_BYTE0 -o outputs/case1_report.md

# 生成单文件交互式前后对比 HTML 可视化看板（内嵌调优前后 SVG 与违例表）
PYTHONPATH=src python -m tracetune.cli report examples/case1_ddr_byte_lane/ddr_byte0.epcb2 --group DDR_BYTE0 --html -o outputs/case1_dashboard.html

# 语义级 PCB Diff（验证未改动图元 100% 字节无损）
PYTHONPATH=src python -m tracetune.cli diff examples/case1_ddr_byte_lane/ddr_byte0.epcb2 outputs/benchmarks/case1_ddr_byte_lane/tuned_ddr_byte0.epcb2

# 调用官方 lceda-pro CLI 验证 .epcb2 格式合规性（支持 --native-drc 开启无头原生 DRC）
PYTHONPATH=src python -m tracetune.cli verify-live outputs/benchmarks/case1_ddr_byte_lane/tuned_ddr_byte0.epcb2
```

### 启动 MCP Server（供 AI Agent 调用）

```bash
PYTHONPATH=src python -m tracetune.cli serve-mcp
```

暴露工具：`tracetune_analyze_pcb`、`tracetune_tune_length`、`tracetune_validate_format`、`tracetune_render_svg`。

### 多模型兼容性矩阵测试（13 家内置厂商）

```bash
# 配置对应厂商 API Key 环境变量（如 OPENAI_API_KEY / DEEPSEEK_API_KEY / DASHSCOPE_API_KEY 等）后运行：
python scripts/run_model_compat_matrix.py --board examples/case1_ddr_byte_lane/ddr_byte0.epcb2
```

---

## 目标验收表

| 序号 | 验收项 | 验收标准 | 当前状态 |
| :---: | :--- | :--- | :---: |
| 1 | `.epcb2` 无损读写 | 未调优图元字节级一致；调优后通过 `lceda-pro format validate` 0 Error / 0 Warning | **已达成** |
| 2 | 高速约束分析 | 支持长度/ToF/Skew、3W 串扰、90°/锐角、参考面跨分割、差分对耦合度 | **已达成** |
| 3 | 避障等长调优 | 密集过孔/走线障碍下自动生成无碰撞 45° 蛇形线，Skew `< 5 mil` | **已达成** |
| 4 | 异常工况处理 | `locked` 走线或空间不足时优雅降级并输出瓶颈诊断，不破坏既有连通性 | **已达成** |
| 5 | 生态与复现交付 | 统一 CLI + 零依赖 MCP Server + SVG/Markdown 报告 + ≥3 可运行基准案例 | **已达成** |
| 6 | 多模型兼容框架 | 统一 OpenAI/Anthropic/Gemini 协议，内置 13 家主流模型厂商一键验证矩阵 | **已达成** |

更多设计细节见 [立项方案与架构文档](docs/PROJECT_PLAN.md)。
