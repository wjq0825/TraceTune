# TraceTune 参赛演示视频分镜脚本（3 分 45 秒 · 对齐官方评审要点）

> **发布标题建议**：`【开源工具】TraceTune：基于嘉立创EDA .eprj3 与 CLI 的高速 PCB 约束检查与 45° 避障自动等长引擎（含 MCP）`  
> **必填话题（简介 & 评论区置顶）**：`#嘉立创EDA AI生态热身赛`  
> **录制规范**：1080P 60fps 录屏即可，不要求露脸；终端字体调大至 14–16pt；可配合 `scripts/demo_walkthrough.ps1` 一键按顺序演示，确保零敲错命令。

---

## 视频结构总览（精准命中官方 4 大视频核验项）

| 幕次 | 时间段 | 对应官方核验项 | 核心画面 |
| :---: | :---: | :--- | :--- |
| **Scene 1** | 0:00 – 0:30 | 使用场景 & 目标用户 | 项目封面 + 高速 PCB 调等长痛点对比 |
| **Scene 2** | 0:30 – 1:20 | 真实输入 & 核心操作（Case 1 DDR 字节组） | 终端运行 `analyze` → `tune` → 打开 HTML 双栏前后对比看板 |
| **Scene 3** | 1:20 – 2:00 | 官方原生校验 & 无损性证明 | 运行 `tracetune diff` + `tracetune verify-live`（`lceda-pro format validate` 0 Error） |
| **Scene 4** | 2:00 – 2:45 | **条件变化与异常处理**（Case 2 & Case 3） | 跨参考平面分割检出 + BGA 8 过孔避障 + `locked: true` 优雅降级 |
| **Scene 5** | 2:45 – 3:20 | MCP 生态接入 & 多模型兼容矩阵 | 展示 `serve-mcp` 工具列表 + `run_model_compat_matrix.py` 13 厂商适配架构 |
| **Scene 6** | 3:20 – 3:45 | 完成情况、现有限制 & 一键复现 | 展示目标验收表 + `python scripts/verify_all.py` 一键全绿复现 |

---

## 逐幕详细分镜与口播词

### Scene 1（0:00 – 0:30）开场：痛点与定位
* **画面**：
  - 展示 GitHub 仓库首页 / `README.md` 标题与架构图。
  - 快速切过一张 DDR 字节组调优前后的 HTML 对比图（左侧参差不齐，右侧整齐的 45° 蛇形等长线）。
* **口播 / 字幕**：
  > 大家好，这是我参加 `#嘉立创EDA AI生态热身赛` 工具生态赛道的开源作品——**TraceTune**。  
  > 它面向使用嘉立创 EDA 专业版画高速 PCB（比如 DDR、MIPI、HDMI、高速 QSPI）的硬件工程师和 AI Agent 开发者。  
  > 传统手工拉蛇形等长、排查 3W 串扰和参考平面跨分割非常耗时，而且很容易撞到过孔触发 DRC。TraceTune 直接基于 `.eprj3`/`.epcb2` 工程文件与官方 `lceda-pro` CLI，用**确定性计算几何 + 多子窗口避障启发式求解器**实现全自动约束检查与 45° 蛇形等长调优。

---

### Scene 2（0:30 – 1:20）核心实操：Case 1 DDR 字节组自动调优
* **画面**：
  - 终端运行：
    ```powershell
    $env:PYTHONPATH = "src"
    python -m tracetune.cli analyze examples/case1_ddr_byte_lane/ddr_byte0.epcb2
    ```
  - 高亮终端输出：`DDR_BYTE0` 6 条线初始 Skew 高达 **297.00 mil**，`DDR_DQS0` 差分对偏斜 **35.00 mil**。
  - 终端运行调优并生成可视化 HTML 看板：
    ```powershell
    python -m tracetune.cli tune examples/case1_ddr_byte_lane/ddr_byte0.epcb2 --group DDR_BYTE0 -o outputs/demo_case1_tuned.epcb2
    python -m tracetune.cli report examples/case1_ddr_byte_lane/ddr_byte0.epcb2 --group DDR_BYTE0 --html -o outputs/demo_case1.html
    ```
  - 浏览器打开 `outputs/demo_case1.html`，鼠标滚动展示左右双栏 SVG 对比（清晰可见 45° 倒角蛇形线自动绕开了中间两颗 GND 过孔）。
* **口播 / 字幕**：
  > 先看第一个基准案例：一个包含 6 条走线、带 `DDR_DQS0` 差分对和两颗 GND 过孔障碍的 DDR 字节组。  
  > 运行 `tracetune analyze`，引擎立刻识别出组内 Skew 达到 297 mil。  
  > 执行 `tracetune tune`，不到 1 秒，所有 5 条短线全部精确补长到基准线 1035 mil，组内 Skew 从 **297 mil 直接降到 0.00 mil**，违例从 2 项降为 0。  
  > 打开自动生成的 HTML 看板，可以看到左右调优前后对比：生成的全部是 45 度倒角蛇形线，并且完美避开了板上的 GND 过孔，零碰撞、零锐角。

---

### Scene 3（1:20 – 2:00）可核验性：语义 Diff + 官方 `lceda-pro format validate` 零错误
* **画面**：
  - 终端运行：
    ```powershell
    python -m tracetune.cli diff examples/case1_ddr_byte_lane/ddr_byte0.epcb2 outputs/demo_case1_tuned.epcb2
    python -m tracetune.cli verify-live outputs/demo_case1_tuned.epcb2
    ```
  - 停顿 3 秒放大高亮两处关键输出：
    1. `Non-LINE lossless: True`（证明非走线图元字节级 100% 未被篡改）
    2. `"connected": true`, `"bridgeVersion": "4.1.140..."`, `"all_format_valid": true`, `"error": 0, "warning": 0`。
* **口播 / 字幕**：
  > 工程工具最怕改坏文件。通过 `tracetune diff` 可以看到，引擎只精确修改了目标 5 条网络，其余所有 `META`、`NET`、`VIA`、`POLY` 记录 100% 字节级无损保留。  
  > 再通过 `tracetune verify-live` 直接调用本地嘉立创 EDA 专业版 4.1.140 的官方 `format validate` 校验器——结果 `ok: true`，**0 Error、0 Warning**，确保调优后的工程文件可以直接被嘉立创 EDA 无缝加载。

---

### Scene 4（2:00 – 2:45）条件变化与异常处理：跨分割检出 + BGA 过孔阵避障 + 锁定降级
* **画面**：
  - 展示 Case 2（`mipi_diff.epcb2`）运行 `analyze` 与 HTML 看板：高亮红圈标注的 **L2 地平面跨分割（`SPLIT_PLANE_CROSSING`）**、**3W 串扰（`3W_CROSSTALK`）** 和 **90° 拐角（`SHARP_CORNER`）**。
  - 切到 Case 3（`bga_stress.epcb2`）运行 `tune --group QSPI_BUS` 并打开 `outputs/benchmarks/case3_bga_dense_obstacle/dashboard.html`。
  - 放大画面展示两点：
    1. `QSPI_D0` 穿过 8 颗密集 GND 过孔阵，引擎自动扫描出过孔阵右侧的无障碍子窗口，精确补长到 **849.999 mil**（误差仅 0.001 mil）；
    2. `QSPI_D1_LOCKED` 设为 `locked: true`，引擎拒绝篡改锁定走线，返回 `LOCKED_OR_NO_RUN` 安全降级状态。
* **口播 / 字幕**：
  > 真实板卡经常有复杂约束和异常工况。  
  > 在 Case 2 的 MIPI 差分对工程里，TraceTune 不仅把时钟差分对内偏斜从 40 mil 调到 0，还自动扫描 Layer 2 参考铜皮，精准定位了高速线跨地平面分割缝隙、相邻 PWM 线的 3W 串扰和 90 度直角。  
  > 在 Case 3 的极端压力测试里，`QSPI_D0` 被 8 颗密集 BGA 过孔夹住，我们的多子窗口求解器自动绕开过孔阵，在右侧空隙把长度精确补到 849.999 mil；而对于用户锁定的 `QSPI_D1_LOCKED`，引擎严格遵守锁定约束、优雅降级并给出诊断，绝不强行撞线或制造短路。

---

### Scene 5（2:45 – 3:20）MCP 生态与多模型兼容框架
* **画面**：
  - 展示 `src/tracetune/mcp_server.py` 暴露的 5 个标准 MCP 工具（`tracetune_analyze_pcb` / `tracetune_tune_length` / `tracetune_validate_format` / `tracetune_render_svg` / `tracetune_semantic_diff`）。
  - 展示 `scripts/run_model_compat_matrix.py` 与 `llm_advisor.py` 中内置的 13 家主流大模型厂商列表（OpenAI / Anthropic / Gemini / DeepSeek / Qwen / 智谱 / Kimi 等）。
* **口播 / 字幕**：
  > 除了命令行和 Python SDK，TraceTune 内置零依赖的标准 MCP Server，运行 `tracetune serve-mcp` 就能直接接入 Claude Code、Cursor、Trae、Google Antigravity 或嘉立创专用 Agent。  
  > 同时我们提供了可选的多模型诊断与策略适配层，统一支持国内外 13 家主流模型厂商，由大模型给出调优策略、由确定性几何内核执行与官方校验闭环，彻底杜绝纯大模型画板产生幻觉。

---

### Scene 6（3:20 – 3:45）验收总结、现有限制与一键复现
* **画面**：
  - 终端运行一键验收脚本：`python scripts/verify_all.py`，展示 **11/11 测试通过 + 3 大案例全绿 + 官方校验全通过**。
  - 画面停留在 `README.md` 的目标验收表和仓库地址，底部打上 `#嘉立创EDA AI生态热身赛`。
* **口播 / 字幕**：
  > 对照立项目标，核心 6 项指标已全部达成，所有测试和 3 个基准案例均可通过一条 `python scripts/verify_all.py` 命令零依赖一键复现。  
  > 目前版本的局限在于暂未集成全波 3D 电磁场 S 参数仿真，且极端多层盲埋孔换层布线仍在迭代中，后续会结合社区反馈持续完善。  
  > 欢迎大家克隆仓库、拿自己的 `.eprj3` 工程实测并提 Issue，感谢评委和各位工程师观看！
