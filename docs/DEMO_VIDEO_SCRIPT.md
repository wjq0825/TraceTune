# TraceTune 参赛演示视频分镜脚本（4 分 00 秒 · 对齐官方评审要点）

> **发布标题建议**：`【开源工具】TraceTune：嘉立创EDA .eprj3 高速PCB约束检查、真IPC-2141阻抗、45°避障等长与硬件CI引擎（含8工具MCP）`  
> **必填话题（简介 & 评论区置顶）**：`#嘉立创EDA AI生态热身赛`  
> **录制规范**：1080P 60fps 录屏即可，不要求露脸；终端字体调大至 14–16pt；可配合 `scripts/demo_walkthrough.ps1` 按顺序演示，确保零敲错命令。

---

## 视频结构总览（精准命中官方 4 大视频核验项）

| 幕次 | 时间段 | 对应官方核验项 | 核心画面 |
| :---: | :---: | :--- | :--- |
| **Scene 1** | 0:00 – 0:25 | 使用场景 & 目标用户 | 项目封面 + 高速 PCB 调等长痛点 + 架构总览 |
| **Scene 2** | 0:25 – 1:15 | 真实输入 & 核心操作（Case 1 DDR + Case 4 4 层等时/阻抗） | 终端运行 `analyze` → `tune --all` → `impedance`（真 IPC-2141 Z0/Zdiff）→ HTML 双栏对比看板 |
| **Scene 3** | 1:15 – 2:10 | **真实 `.eprj3` 实机原生 DRC 闭环（Case 5）** | 572 行 11 颗真实 LCSC 器件 `.eprj3` 工程：`tracetune diff` 无损 + `verify-live --native-drc` 实机 `eda.pcb_Drc` **FAIL → PASS** + 嘉立创真实渲染前后 PNG |
| **Scene 4** | 2:10 – 2:50 | **条件变化与异常处理**（Case 2 & Case 3 & Case 4） | 跨参考平面分割检出 + BGA 8 过孔避障（`850.000 mil`）+ `locked: true` 安全降级 + 跨层等时 `22.84 → 0.00 ps` |
| **Scene 5** | 2:50 – 3:30 | 8 工具 MCP 生态 + 硬件 CI（SARIF 2.1.0）+ 13 厂商多模型 | `tracetune ci-gate` 输出 SARIF/PR Summary + `configs/mcp/` 5 客户端即拷即用 + `tracetune advise --list-providers` |
| **Scene 6** | 3:30 – 4:00 | 完成情况、现有限制 & 一键复现 | 运行 `py scripts/verify_all.py` 展示 **46 项测试全绿 + 5 大基准案例 + MIT 开源** |

---

## 逐幕详细分镜与口播词

### Scene 1（0:00 – 0:25）开场：痛点与定位
* **画面**：
  - 展示 GitHub 仓库首页 / `README.md` 标题、MIT `LICENSE` 与架构要点。
  - 快速展示 Case 5 真实嘉立创 Pro 渲染前后对比图（`outputs/real_eprj3/before_jlc_render.png` → `after_jlc_render.png`）。
* **口播 / 字幕**：
  > 大家好，这是我参加 `#嘉立创EDA AI生态热身赛` 工具生态赛道的开源作品——**TraceTune**。  
  > 它面向使用嘉立创 EDA 专业版设计高速 PCB（DDR、MIPI、高速 QSPI、高速总线）的硬件工程师与 AI Agent 开发者。  
  > TraceTune 直接基于嘉立创 Pro 的纯文本 `.eprj3`/`.epcb2` 与官方 `lceda-pro` CLI，用**确定性计算几何 + 多子窗口避障求解 + 实机原生 DRC 闭环**，一站式实现高速 SI 体检、IPC-2141 阻抗/时序核查、45° 避障自动等长、硬件 CI 门禁与 8 工具 MCP 接入。

---

### Scene 2（0:25 – 1:15）核心实操：Case 1 耦合差分对字节组 & Case 4 跨层等时/阻抗
* **画面**：
  - PowerShell 终端运行：
    ```powershell
    $env:PYTHONPATH = "src"
    py -m tracetune.cli analyze examples/case1_ddr_byte_lane/ddr_byte0.epcb2
    py -m tracetune.cli tune examples/case1_ddr_byte_lane/ddr_byte0.epcb2 --all -o outputs/demo_case1_tuned.epcb2
    py -m tracetune.cli impedance examples/case4_multilayer_ddr4_stackup/ddr4_4layer.epcb2 --data-rate 3200 --freq-ghz 1.6
    py -m tracetune.cli report examples/case4_multilayer_ddr4_stackup/ddr4_4layer.epcb2 --group DDR4_BYTE0 --mode delay --html -o outputs/demo_case4.html
    ```
  - 浏览器打开 `outputs/demo_case4.html`（及 Case 1 看板），高亮展示：
    1. Case 1 组内 Skew **`297.00 → 0.00 mil`**，`DDR_DQS0` 差分对以 12 mil 同心等距耦合同步蛇形，违例 **`2 → 0`**；
    2. Case 4 四层 DDR4 真 IPC-2141 阻抗（L16 带状线 `53.44 Ω`）与跨层飞行时间 Skew **`22.84 → 0.00 ps`**（避开禁布区与 L15 地平面挖孔，通过 DDR4-3200 UI 时序预算）。
* **口播 / 字幕**：
  > 先看 Case 1 的 DDR 字节组：一条 `tune --all` 命令，组内 Skew 从 **297 mil 降到 0.00 mil**，而且组内的 `DDR_DQS0` 差分对自动执行同心等距同步蛇形，完整保持 12 mil 耦合间距。  
  > 再看 Case 4 四层 DDR4 叠层：`tracetune impedance` 直接读取 `LAYER_PHYS` 核算真 IPC-2141 单端微带/带状线 `Z0` 和差分 `Zdiff`；启用 `--mode delay` 跨层等时后，飞行时间 Skew 从 **22.84 ps 降到 0.00 ps**，同时绕开顶层禁布区与内层地平面挖孔。

---

### Scene 3（1:15 – 2:10）杀手级证明：Case 5 真实 `.eprj3` 工程实机原生 DRC `FAIL → PASS`
* **画面**：
  - 展示 `examples/case5_real_eprj3/` 真实工程结构（`.eprj3` 清单 + 原理图 + 572 行 `pcb/PCB1.epcb2`，11 颗真实 LCSC 器件、真实焊盘/过孔/铜皮/规则）。
  - 终端运行语义 Diff 与实机无头 DRC 校验：
    ```powershell
    py -m tracetune.cli diff examples/case5_real_eprj3/pcb/PCB1.epcb2 outputs/real_eprj3/tuned_PCB1.epcb2
    py -m tracetune.cli verify-live examples/case5_real_eprj3 --lenient --native-drc
    ```
  - 并排展示真实嘉立创 Pro V4.1.140 无头渲染的前后 PNG 截图（`outputs/real_eprj3/before_jlc_render.png` vs `after_jlc_render.png`）及 `live_e2e_report.json` 关键字段：
    - `Non-LINE lossless: True`
    - 嘉立创原生 `eda.pcb_Net.getNetLength()`：`HS_DATA_BUS` Skew **`231.96 → 0.00016 mil`**，`HS_DIFF_PAIR` Skew **`41.42 → 0.00003 mil`**
    - 嘉立创原生 `eda.pcb_Drc.check(true, false, false)`：**`FAIL`（1 项 Differential Pair Error）→ `PASS`（8 大类 DRC 全部 0 错误）**。
* **口播 / 字幕**：
  > 只有玩具测试板还不够。我们用嘉立创 EDA 专业版 V4.1.140 构建了一块完整的 4 层真实 `.eprj3` 工程（Case 5），包含 11 颗真实 LCSC 器件、原理图、内层地平面铺铜与完整 `RULE`。  
  > 调优前，实机无头调用嘉立创原生 `eda.pcb_Drc` 报错 `FAIL`；经过 TraceTune 无损调优后，所有非走线图元 100% 字节无损，嘉立创原生测长误差小于万分之二 mil，**实机原生 PCB DRC 一次性从 FAIL 翻转为 PASS（0 错误）**！画面上看到的就是嘉立创引擎真实渲染出的调优前后板图。

---

### Scene 4（2:10 – 2:50）条件变化与异常处理：跨分割检出 + BGA 过孔阵避障 + 锁定降级
* **画面**：
  - 展示 Case 2（`mipi_diff.epcb2`）HTML 看板：高亮红圈标注的 **L2 地平面跨分割（`SPLIT_PLANE_CROSSING`）**、**3W 串扰** 和 **90° 拐角**。
  - 切到 Case 3（`bga_stress.epcb2`）的 `outputs/benchmarks/case3_bga_dense_obstacle/dashboard.html`：
    1. `QSPI_D0` 穿过 8 颗密集 GND 过孔阵，在右侧无障碍子窗口精准补长至 **`850.000 mil`**（误差 `0.000 mil`）；
    2. `QSPI_D1_LOCKED` 设为 `locked: true`，引擎拒绝篡改，输出 `LOCKED_OR_NO_RUN` 安全降级状态。
* **口播 / 字幕**：
  > 在复杂异常工况下，TraceTune 同样稳健可靠。  
  > Case 2 自动检出参考平面跨分割、3W 串扰和直角拐角；Case 3 面对 8 颗密集 BGA 过孔，多子窗口求解器精准绕开障碍把 `QSPI_D0` 补到 850.000 mil，同时严格尊重 `locked: true` 锁定约束安全降级，绝不制造短路或撞孔。

---

### Scene 5（2:50 – 3:30）硬件 CI 质量门禁（SARIF 2.1.0）+ 8 工具 MCP + 13 厂商多模型
* **画面**：
  - 终端运行硬件 CI 门禁并展示生成的 PR Summary 与 SARIF 2.1.0：
    ```powershell
    py -m tracetune.cli ci-gate examples/case1_ddr_byte_lane/ddr_byte0.epcb2 --validate-format off --sarif outputs/demo.sarif --summary outputs/demo_pr.md
    py -m tracetune.cli advise --list-providers
    ```
  - 快速切过 `.github/workflows/tracetune-ci.yml` 与 `configs/mcp/` 目录（Claude Code / Cursor / Trae / Antigravity / QoderWork 5 套即拷即用 MCP JSON 配置，暴露全部 **8 个标准 MCP 工具**）。
* **口播 / 字幕**：
  > 在工具生态上，TraceTune 提供 `tracetune ci-gate` 硬件 CI 门禁，直接输出 GitHub Code Scanning 原生支持的 **SARIF 2.1.0**（精确标注 `.epcb2` 行号）与 PR Summary 报告，并附带开箱即用的 GitHub Actions 工作流。  
  > 同时内置零依赖、完整符合 JSON-RPC 2.0 规范的 **8 工具 MCP Server**，仓库里准备好了 Claude Code、Cursor、Trae、Antigravity 和 QoderWork 的 5 套即拷即用配置，以及支持 13 家主流大模型的 `tracetune advise` 策略层。

---

### Scene 6（3:30 – 4:00）一键全量复现与总结
* **画面**：
  - 终端运行一键验收脚本：`py scripts/verify_all.py`，展示 **10 个测试模块 46 项自动发现测试全绿 + 5 大基准案例（含真实 `.eprj3`）+ 官方校验全通过**。
  - 画面停留在 `README.md` 验收表与仓库地址，底部打上 `#嘉立创EDA AI生态热身赛`。
* **口播 / 字幕**：
  > 全项目零第三方依赖、MIT 协议开源，一条 `py scripts/verify_all.py` 就能自动跑完 46 项测试（涵盖 P0 几何数学回归、真实子进程 MCP E2E、硬件 CI 门禁和真实 `.eprj3` 实机 DRC）以及全部 5 个基准案例。  
  > 当前版本暂未集成全波 3D 电磁场 S 参数仿真，极端多层盲埋孔换层布线也在持续完善中。欢迎大家克隆仓库拿自己的 `.eprj3` 实测并提 Issue，感谢评委和各位工程师观看！
