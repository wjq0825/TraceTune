# TraceTune — 基于 `.eprj3` 与 CLI 的高速 PCB 约束检查与自动等长/布线调优引擎

> **参赛赛道**：工具生态赛道（CLI / SDK / MCP / Hardware CI）  
> **官方话题**：`#嘉立创EDA AI生态热身赛`  
> **开源协议**：[MIT License](LICENSE) · **零第三方运行依赖（纯 Python `>= 3.11` 标准库）**

**TraceTune** 是面向 **嘉立创 EDA 专业版（`.eprj3` / `.epcb2` 与 `lceda-pro` CLI）** 的开源高速 PCB 约束检查、叠层阻抗/时序分析、确定性 45° 避障自动等长调优与硬件 CI 质量门禁引擎。  
它采用 **「确定性计算几何 + 多子窗口避障启发式求解 + 真实嘉立创 Pro 原生 DRC 闭环 + 完整 MCP JSON-RPC 2.0 Server（8 工具）+ 硬件 CI（SARIF 2.1.0）+ 可选多模型诊断层」** 架构，既可在无头 CI 环境中毫秒级处理真实 `.eprj3` 工程，也能无缝驱动本地 `lceda-pro` 执行官方 `format validate`、原生 `eda.pcb_Drc` 核验与实板渲染截图。

---

## 实板效果一览：嘉立创 EDA 专业版 V4.1.140 原生 PCB DRC `FAIL → PASS`

以下为 **Case 5 真实 4 层 `.eprj3` 工程**（11 颗真实 LCSC 器件、原理图 + 572 行 `PCB1.epcb2`、L1+L16 跨层 4-bit 等长总线 `HS_DATA_BUS` + L1 耦合差分对 `HS_DIFF_PAIR`）在 **嘉立创 EDA 专业版 V4.1.140** 中直接渲染的调优前后实拍图：

| 调优前（Native `eda.pcb_Drc` ❌ **FAIL** · 1 项差分对错误） | 调优后（Native `eda.pcb_Drc` ✅ **PASS** · 8 大类 0 错误） |
| :---: | :---: |
| ![TraceTune Before — JLCEDA Pro V4.1.140 Native Render](docs/assets/case5_before_jlc_render.png) | ![TraceTune After — JLCEDA Pro V4.1.140 Native Render](docs/assets/case5_after_jlc_render.png) |
| `HS_DATA_BUS` Skew **`231.96 mil`** · `HS_DIFF_PAIR` Skew **`41.42 mil`** | 嘉立创原生 `getNetLength()` Skew **`0.00016 mil`** / **`0.00003 mil`** · 非走线图元 100% 无损 |

---

## 核心特性

1. **无损 `.eprj3` / `.epcb2` 编解码器（[codec.py](src/tracetune/codec.py)）**
   - 完整兼容嘉立创 EDA 专业版 V4.1 真实多文档 `.epcb2` 记录流（嵌入 `SYMBOL` / `FOOTPRINT` / `DEVICE` / `COMPONENT` / `PAD_NET` / `LAYER` / `LAYER_PHYS` / `VIA` / `POUR` / `POURED` / `RULE`、无 `id` 的 `DOCHEAD`、空负载 tombstone 及 UTF-8 BOM 安全解析）。
   - 未改动图元 100% 字节级原样保留（LF 换行、单调递增 `ticket` 与 16 位 hex `id`）；全部 5 大基准案例调优前后均通过官方 `lceda-pro format validate` 校验。
2. **高速 PCB 物理、SI 约束与真 IPC-2141 阻抗/时序引擎（[analyzer.py](src/tracetune/analyzer.py)、[constraints.py](src/tracetune/constraints.py)、[impedance.py](src/tracetune/impedance.py)、[topology.py](src/tracetune/topology.py)）**
   - 精确提取 `NET`、`LINE`、`ARC`、`VIA`（独立 `via_delay`）、`PAD_NET` / `PAD`（封装 `padLen` / `propagationDelay`），计算物理长度、分层长度、Hammerstad-Jensen 叠层校准飞行时间（ToF）与组内/对内 Skew（与嘉立创原生 `eda.pcb_Net.getNetLength()` 误差 `< 0.0002 mil`）。
   - 内置 7 大高速 SI/几何规则核查：**等长组偏斜（支持 `length` / `delay` / `auto`）**、**差分对内偏斜**、**差分对耦合度（含最大非耦合长度）**、**3W 并行串扰（空间网格加速 + 跳过 GND 保护线）**、**90°/锐角/T 型酸陷阱拐角**、**多层参考平面跨分割与挖孔（`POUR`/`POURED`/`LAYER_FILL`/`FILL`/`POLY`）**、**T-Branch/Fly-by Stub 反射**。
   - 基于真实 `LAYER_PHYS` + `SUBSTRATE` 叠层计算 **IPC-2141 单端微带/带状线 `Z0`**、**边耦合差分阻抗 `Zdiff`**（微带 `S/h` 与带状线 `S/b`）、介质插入损耗（dB/in）与 **DDR/高速总线 UI 时序裕量**。
3. **多子窗口避障 45° 蛇形等长求解器（[meander.py](src/tracetune/meander.py)、[geometry.py](src/tracetune/geometry.py)）**
   - 支持完整状态机 `TPcbSinglePolygon`（`L`/`ARC`/`CARC`/`C`/`R`/`CIRCLE`）、`BOARD` 外框、`FILL` 挖槽、`REGION` 禁布区、过孔盲埋层跨度、元件底面焊盘镜像与定向矩形/椭圆焊盘精确避障，以及参考平面挖孔避让。
   - **耦合差分对感知调优**：自动对等长组内差分对执行紧凑局部对内等长 + **同心等距同步双线蛇形（`tune_coupled_diff_pair`）**，保持恒定 P/N 间距不拆散；支持 `--mode delay` 跨层等时与 `--all` 一键批量调优无重复；遇到 `locked: true` 或空间受限时优雅降级并给出诊断。
4. **硬件 CI 质量门禁（[ci_gate.py](src/tracetune/ci_gate.py)、[.github/workflows/tracetune-ci.yml](.github/workflows/tracetune-ci.yml)）**
   - 一条 `tracetune ci-gate` 命令运行完整分析 + SI 约束 + 阻抗/时序预算 + 可选官方 `lceda-pro format validate`，输出 **SARIF 2.1.0**（GitHub Code Scanning 精确标注 `.epcb2` 行号）与 **GitHub PR Summary Markdown**（Pass/Fail 徽章、Skew/UI 表、阻抗超差与 Top 违例），超限返回严格非零退出码。
5. **标准 MCP Server（8 工具）+ 即拷即用客户端配置 + 多模型诊断层（[mcp_server.py](src/tracetune/mcp_server.py)、[configs/mcp/](configs/mcp/README.md)、[llm_advisor.py](src/tracetune/llm_advisor.py)）**
   - 完整 JSON-RPC 2.0 `stdio` 协议（UTF-8 Windows 原生安全、协议版本协商、`ping -> {}`、`-32700/-32600/-32601/-32602` 标准错误码与 MCP `isError: true`），内置 **Claude Code / Cursor / Trae / Antigravity / QoderWork** 5 套即拷即用配置模板（[configs/mcp/](configs/mcp/)）。
   - `tracetune advise` 统一支持国内外 13 家主流模型厂商（OpenAI / Anthropic / Gemini / DeepSeek / 通义千问 / 智谱 / Kimi / MiniMax / 豆包 / SiliconFlow / xAI / OpenRouter / Ollama），由 LLM 给出经校验的调优策略、由确定性几何内核执行与官方校验闭环。

---

## 安装与环境要求

- **Python**：`>= 3.11`（全部核心引擎、CLI、MCP Server、CI Gate、SVG/HTML/MD 报告均为 **0 第三方依赖**）
- **嘉立创 EDA 专业版（可选，用于 `validate` 与 `verify-live --native-drc` 实板原生 DRC 复验）**：`>= V4.1.70`（实测 V4.1.140，支持 `LCEDA_PRO_BIN` 环境变量或自动探测）

**Windows PowerShell：**
```powershell
$env:PYTHONPATH = "src"
py -m tracetune.cli --help
# 或开发模式安装（安装后可直接使用 `tracetune` 命令）
py -m pip install -e . --no-build-isolation --no-deps
```

**Linux / macOS Bash：**
```bash
export PYTHONPATH=src
python3 -m tracetune.cli --help
# 或开发模式安装
pip install -e .
```

---

## 5 个开箱即用基准测试案例与实测结果

一键运行全部 5 个基准案例（自动输出调优后 `.epcb2`、前后对比 SVG 与汇总 JSON）：

```powershell
# Windows PowerShell
$env:PYTHONPATH = "src"; py examples/run_benchmarks.py
```
```bash
# Linux / macOS Bash
PYTHONPATH=src python3 examples/run_benchmarks.py
```

| 案例 | 场景说明 | 调优模式 & 目标组 | 实测预期结果 | 官方校验 |
| :--- | :--- | :--- | :--- | :---: |
| **Case 1** | DDR 字节组（6 线含 `DDR_DQS0` 差分对 + GND 过孔避障） | `length` · `DDR_BYTE0`（或 `--all`） | 组内与差分对 Skew 均 **`297.00 / 35.00 → 0.00 mil`**，差分对保持 12 mil 耦合，违例 **`2 → 0`** | `format validate` 0 Error |
| **Case 2** | MIPI 差分对 + PWM 3W 串扰 + 90° 拐角 + L2 地平面跨分割 | `length` · `MIPI_CLK` | `MIPI_CLK` 对内 Skew **`40.00 → 0.00 mil`**，精准检出跨分割、3W 串扰与直角，违例 `10 → 9` | `format validate` 0 Error |
| **Case 3** | 高密度 BGA 8 过孔走廊避障 + `locked: true` 异常工况降级 | `length` · `QSPI_BUS` | `QSPI_D0` 避开 8 颗过孔精准补长至 **`850.000 mil`**（目标 `850.0`），锁定线安全降级 `LOCKED_OR_NO_RUN` | `format validate` 0 Error |
| **Case 4** | **4 层 DDR4 叠层**（`LAYER_PHYS` + L15 挖孔地平面 + `REGION` 禁布区 + 跨层等时） | `delay` · `DDR4_BYTE0` | 跨层飞行时间 Skew **`22.84 → 0.00 ps`**（DDR4-3200 时序 **FAIL → PASS**），避让禁布区与地平面挖孔（违例 **`2 → 1`**），L16 带状线真 IPC-2141 **`Z0 = 53.44 Ω`** | `format validate` 0 Error |
| **Case 5 (Real `.eprj3`)** | **真实嘉立创 Pro V4.1.140 4 层 `.eprj3` 完整工程**（11 颗真实 LCSC 器件、原理图 + 572 行 `PCB1.epcb2`、L1+L16 `HS_DATA_BUS` + `HS_DIFF_PAIR` + `POUR`/`POURED`/`RULE`） | `length` · `HS_DATA_BUS` + `HS_DIFF_PAIR` | `HS_DATA_BUS` **`231.96 → 0.00 mil`**（原生 `getNetLength()` Skew **`0.00016 mil`**）、`HS_DIFF_PAIR` **`41.42 → 0.00 mil`**（原生 Skew **`0.00003 mil`**）；**实机无头 `eda.pcb_Drc.check()` 从 `FAIL`（1 项差分对错误）→ `PASS`（8 大类 0 错误）** | `--lenient` 0 Error + **原生 PCB DRC PASS** |

> **Case 5 实机嘉立创 EDA Pro 渲染截图**：已随仓库归档于 [`docs/assets/case5_before_jlc_render.png`](docs/assets/case5_before_jlc_render.png) 与 [`docs/assets/case5_after_jlc_render.png`](docs/assets/case5_after_jlc_render.png)（由 `scripts/build_real_eprj3_demo.py` 复现生成，完整实机检验报告位于 `outputs/real_eprj3/live_e2e_report.json`）。

---

## 一键全量评审验证（46 项自动发现测试 + 5 大案例 + 官方校验）

`scripts/verify_all.py` 自动发现 `tests/test_*.py` 全部 10 个测试模块（支持 `unittest.TestCase` 与 pytest 风格用例，零第三方依赖，包含 P0 回归、MCP 真实子进程 E2E、硬件 CI Gate 及 Case 5 真实 `.eprj3` 实机原生 DRC 测试）：

```powershell
# Windows PowerShell（全量运行，含真实嘉立创 Pro 无头 DRC 测试）
py scripts/verify_all.py
# 若仅运行离线测试（跳过耗时实机无头 DRC 会话）
py scripts/verify_all.py --skip-live-eda
```
```bash
# Linux / macOS Bash（无本地 lceda-pro 时自动跳过实机 DRC，跑完 45 项离线测试 + 5 大案例）
python3 scripts/verify_all.py
```

---

## CLI 常用命令速览（Windows PowerShell & Bash）

### 1. 分析、等长/等时调优与叠层阻抗（`Z0` + `Zdiff`）

```powershell
# Windows PowerShell
$env:PYTHONPATH = "src"
py -m tracetune.cli analyze examples/case1_ddr_byte_lane/ddr_byte0.epcb2
py -m tracetune.cli tune examples/case1_ddr_byte_lane/ddr_byte0.epcb2 --all -o outputs/case1_tuned.epcb2
py -m tracetune.cli tune examples/case4_multilayer_ddr4_stackup/ddr4_4layer.epcb2 --group DDR4_BYTE0 --mode delay -o outputs/case4_tuned.epcb2
py -m tracetune.cli impedance examples/case4_multilayer_ddr4_stackup/ddr4_4layer.epcb2 --data-rate 3200 --freq-ghz 1.6
```
```bash
# Linux / macOS Bash
PYTHONPATH=src python3 -m tracetune.cli analyze examples/case1_ddr_byte_lane/ddr_byte0.epcb2
PYTHONPATH=src python3 -m tracetune.cli tune examples/case1_ddr_byte_lane/ddr_byte0.epcb2 --all -o outputs/case1_tuned.epcb2
PYTHONPATH=src python3 -m tracetune.cli tune examples/case4_multilayer_ddr4_stackup/ddr4_4layer.epcb2 --group DDR4_BYTE0 --mode delay -o outputs/case4_tuned.epcb2
PYTHONPATH=src python3 -m tracetune.cli impedance examples/case4_multilayer_ddr4_stackup/ddr4_4layer.epcb2 --data-rate 3200 --freq-ghz 1.6
```

### 2. 硬件 CI 质量门禁（`tracetune ci-gate` — SARIF 2.1.0 + PR Summary）

```powershell
# Windows PowerShell
$env:PYTHONPATH = "src"
py -m tracetune.cli ci-gate outputs/case1_tuned.epcb2 --target-z0 55 --sarif outputs/ci/tracetune.sarif --summary outputs/ci/pr_summary.md
```
```bash
# Linux / macOS Bash（GitHub Actions 见 .github/workflows/tracetune-ci.yml）
PYTHONPATH=src python3 -m tracetune.cli ci-gate outputs/case1_tuned.epcb2 --target-z0 55 --sarif outputs/ci/tracetune.sarif --summary outputs/ci/pr_summary.md --github-step-summary
```

### 3. 可视化 HTML/Markdown 报告、语义 Diff、官方实机校验与多模型建议

```powershell
# Windows PowerShell
$env:PYTHONPATH = "src"
# 生成双栏交互式 HTML 看板（同时展示 Length Skew (mil) 与 ToF Skew (ps)）
py -m tracetune.cli report examples/case4_multilayer_ddr4_stackup/ddr4_4layer.epcb2 --group DDR4_BYTE0 --mode delay --html -o outputs/case4_dashboard.html

# 语义级 PCB Diff（验证非 LINE 图元 100% 字节无损）
py -m tracetune.cli diff examples/case1_ddr_byte_lane/ddr_byte0.epcb2 outputs/case1_tuned.epcb2

# 调用官方 lceda-pro CLI 验证格式合规与无头原生 DRC + 渲染截图
py -m tracetune.cli verify-live examples/case5_real_eprj3 --lenient --native-drc --screenshot outputs/case5_check.png

# 多模型诊断与调优策略建议（内置 13 厂商；--dry-run 离线查看 Prompt）
py -m tracetune.cli advise --list-providers
py -m tracetune.cli advise examples/case1_ddr_byte_lane/ddr_byte0.epcb2 --provider deepseek --dry-run
```

---

## MCP Server（8 大标准工具 + 5 款主流 AI 客户端配置）

启动零依赖 MCP JSON-RPC 2.0 `stdio` 服务：

```powershell
# Windows PowerShell
$env:PYTHONPATH = "src"; py -m tracetune.cli serve-mcp
```
```bash
# Linux / macOS Bash
PYTHONPATH=src python3 -m tracetune.cli serve-mcp
```

**全部 8 个暴露工具：**
1. `tracetune_analyze_pcb` — 网表长度、ToF、组/差分 Skew、3W 串扰、拐角、跨分割与 Stub 体检
2. `tracetune_tune_length` — 单组或全板（`all: true`）45° 避障等长/等时调优（含耦合差分对保护）
3. `tracetune_tune_coupled_diff_pair` — 差分对同心等距同步双线蛇形调优
4. `tracetune_validate_format` — 官方 `lceda-pro format validate` 校验
5. `tracetune_verify_live` — 官方格式校验 + 无头原生 `eda.pcb_Drc` + 实板 PNG 渲染导出
6. `tracetune_render_svg` — 渲染走线、圆弧、焊盘、铜皮挖孔、板框与违例标记为 SVG
7. `tracetune_semantic_diff` — 语义级前后 Diff 与非走线图元无损性校验
8. `tracetune_check_impedance` — IPC-2141 单端 `Z0` / 差分 `Zdiff`、介质损耗与 DDR UI 时序裕量核查

**即拷即用客户端配置文件（详见 [configs/mcp/README.md](configs/mcp/README.md)）：**
- **Claude Code**：[`configs/mcp/claude-code.mcp.json`](configs/mcp/claude-code.mcp.json)
- **Cursor**：[`configs/mcp/cursor.mcp.json`](configs/mcp/cursor.mcp.json)
- **Trae**：[`configs/mcp/trae.mcp.json`](configs/mcp/trae.mcp.json)
- **Google Antigravity**：[`configs/mcp/antigravity.mcp.json`](configs/mcp/antigravity.mcp.json)
- **QoderWork**：[`configs/mcp/qoderwork.mcp.json`](configs/mcp/qoderwork.mcp.json)

---

## 多模型兼容性矩阵测试（13 家内置厂商）

```powershell
# 配置任意厂商 API Key（如 OPENAI_API_KEY / DEEPSEEK_API_KEY / DASHSCOPE_API_KEY 等）后运行：
py scripts/run_model_compat_matrix.py --board examples/case1_ddr_byte_lane/ddr_byte0.epcb2
```

---

## 目标验收表

| 序号 | 验收项 | 验收标准 | 当前状态 |
| :---: | :--- | :--- | :---: |
| 1 | 真实 `.eprj3` / `.epcb2` 无损读写 | 完整支持 V4.1 多文档真实 `.epcb2`，未调优图元字节级一致，通过官方 `lceda-pro format validate` | **已达成** |
| 2 | 实机原生 PCB DRC 闭环 | Case 5 真实 4 层 `.eprj3` 经调优后，无头 `eda.pcb_Drc.check()` 由 `FAIL` 转为 `PASS`（0 错误）并导出真实渲染图 | **已达成** |
| 3 | 高速 SI 约束 + 真 IPC-2141 阻抗 | 支持 7 类 SI 约束、真 IPC-2141 微带/带状线 `Z0` + `Zdiff` 与 DDR UI 时序预算 | **已达成** |
| 4 | 避障等长 / 跨层等时 / 耦合差分对 | 过孔/焊盘/禁布区/地平面挖孔避障，45° 蛇形、同心耦合差分对、`--mode delay` 及 `locked` 安全降级 | **已达成** |
| 5 | MCP + 硬件 CI + 复现交付 | 完整 JSON-RPC 2.0 8 工具 MCP Server + 5 客户端配置 + SARIF 2.1.0 CI Gate + 46 项自动发现测试 + 5 案例 | **已达成** |
| 6 | 多模型兼容框架 & 开源规范 | 统一 OpenAI/Anthropic/Gemini 协议（13 厂商 `tracetune advise` + 兼容矩阵）+ MIT `LICENSE` | **已达成** |

更多设计细节见 [立项方案与架构文档](docs/PROJECT_PLAN.md)。
