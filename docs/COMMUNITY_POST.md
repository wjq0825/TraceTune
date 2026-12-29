# 立创开源社区 / 论坛宣传与公开征集试用帖

> **适用平台**：立创开源硬件平台（OSHWHub）论坛 / 嘉立创 EDA 社区 / CSDN / 掘金 / 知乎  
> **必填话题**：`#嘉立创EDA AI生态热身赛`

---

## 帖子标题（任选其一）

1. **【开源工具征集试用】TraceTune：嘉立创EDA `.eprj3` 高速 PCB 约束检查 + 真 IPC-2141 阻抗 + 45° 避障自动等长与硬件 CI（零依赖 / 8 工具 MCP）**
2. **还在手工拉 DDR/MIPI 蛇形线撞过孔？我给嘉立创EDA 写了款开源自动等长、阻抗与硬件 CI 引擎（实测 `.eprj3` 原生 DRC FAIL → PASS！）**

---

## 正文模板（直接复制发布，补上你的 GitHub 仓库链接与渲染/看板截图即可）

各位画板大佬、硬件工程师和 AI 工具开发者好！

最近在参加 **#嘉立创EDA AI生态热身赛（工具生态赛道）**，结合嘉立创 EDA 专业版全新的纯文本 `.eprj3`/`.epcb2` 格式与 `lceda-pro` CLI，开源了一款 **MIT 协议、零第三方依赖** 的高速 PCB 约束检查、叠层阻抗/时序分析、确定性自动等长调优与硬件 CI 引擎 —— **TraceTune**。

* **GitHub 开源仓库**：`https://github.com/wjq0825/TraceTune`（欢迎 Star / Fork / 提 Issue！）
* **核心理念**：不靠纯 Prompt 玄学画板，而是用**确定性计算几何 + 多子窗口避障启发式求解 + 真实嘉立创 Pro 原生 DRC 闭环**做底层内核，再通过 **8 工具标准 MCP Server** 与 **SARIF 2.1.0 硬件 CI 门禁** 融入现代 AI 编程与 GitHub PR 工作流。

---

### 一、它能帮你解决什么实际画板痛点？

1. **一键高速 SI 体检 + 真 IPC-2141 阻抗/时序核查（`tracetune analyze` / `impedance`）**
   - 原生解析嘉立创 V4.1 真实多文档 `.epcb2`（含 `SYMBOL`/`FOOTPRINT`/`DEVICE`/`COMPONENT`/`PAD_NET`/`LAYER_PHYS`/`VIA`/`POUR`/`POURED`/`RULE`），精准计算长度、叠层飞行时间（ToF）与 Skew（与嘉立创原生 `eda.pcb_Net.getNetLength()` 误差 `< 0.0002 mil`）。
   - 自动检出 **等长组/差分对偏斜**、**差分对耦合度与最大非耦合长度**、**3W 并行串扰**、**90°/锐角/T 型酸陷阱**、**多层参考平面跨分割与挖孔**、**T-Branch/Fly-by Stub 反射**。
   - 基于真实 `LAYER_PHYS` + `SUBSTRATE` 计算 **IPC-2141 单端 `Z0`**、**差分 `Zdiff`**、介质损耗（dB/in）与 **DDR UI 时序裕量**。
2. **多子窗口 45° 避障自动蛇形等长 & 耦合差分对同步调优（`tracetune tune`）**
   - 精确避开过孔阵、焊盘（含底面镜像与定向矩形/椭圆焊盘）、相邻走线、禁布区、板框挖槽与地平面挖孔；
   - 支持 **同心等距耦合差分对同步双线蛇形**（不拆散 P/N 耦合）、**`--mode delay` 跨层等时** 与 `--all` 一键批量调优；面对 `locked: true` 走线优雅降级绝不撞线。
3. **真实 `.eprj3` 实机原生 DRC 闭环（`tracetune diff` / `verify-live`）**
   - 未改动图元 100% 字节级无损保留；在真实 4 层嘉立创 Pro V4.1.140 `.eprj3` 工程上实测通过 `format validate` 并将**实机无头 `eda.pcb_Drc.check()` 从 FAIL 翻转为 PASS（8 大类 0 错误）**！
4. **硬件 CI 门禁（`tracetune ci-gate`）+ 8 工具 MCP Server + 13 厂商多模型（`tracetune advise`）**
   - `ci-gate` 直接输出 **SARIF 2.1.0**（GitHub Code Scanning 高亮 `.epcb2` 精确行号）与 **GitHub PR Summary Markdown**，内置 `.github/workflows/tracetune-ci.yml`；
   - `configs/mcp/` 提供 **Claude Code / Cursor / Trae / Antigravity / QoderWork** 5 套即拷即用 MCP JSON 配置（暴露全部 8 个标准工具）。

---

### 二、实测战绩（5 个开箱即用基准案例）

* **Case 1（DDR 字节组 6 线 + `DDR_DQS0` 差分对 + GND 过孔）**：组内与差分对 Skew 均 **`297.00 / 35.00 → 0.00 mil`**，差分对保持 12 mil 耦合，违例 **`2 → 0`**，官方严格校验 0 Error。
* **Case 2（MIPI 差分对 + 3W 串扰 + 90° 拐角 + L2 地平面跨分割）**：时钟差分对内 Skew **`40.00 → 0.00 mil`**，精准标出跨地平面分割缝隙与 PWM 串扰段。
* **Case 3（BGA 8 过孔密集走廊 + `locked` 锁定网络压力测试）**：`QSPI_D0` 自动避开 8 颗过孔精准补长至 **`850.000 mil`**（目标 `850.0`），锁定线安全降级。
* **Case 4（4 层 DDR4 叠层 + L15 挖孔地平面 + 禁布区）**：真 IPC-2141 L16 带状线 `Z0 = 53.44 Ω`，`--mode delay` 将跨层飞行时间 Skew **`22.84 → 0.00 ps`**（DDR4-3200 时序 FAIL → PASS，违例 `2 → 1`）。
* **Case 5（真实嘉立创 Pro V4.1.140 4 层 `.eprj3` 完整工程，11 颗 LCSC 器件、572 行 `PCB1.epcb2`）**：`HS_DATA_BUS` **`231.96 → 0.00 mil`**（原生 `getNetLength()` Skew `0.00016 mil`），`HS_DIFF_PAIR` **`41.42 → 0.00 mil`**（原生 Skew `0.00003 mil`），**实机无头 `eda.pcb_Drc.check()` 由 `FAIL` → `PASS`（0 错误）**！

> *（此处插入 `outputs/real_eprj3/before_jlc_render.png` / `after_jlc_render.png` 嘉立创实机渲染对比图与 `outputs/benchmarks/case1_ddr_byte_lane/dashboard.html` 看板截图！）*

---

### 三、30 秒零依赖本地体验（纯 Python `>= 3.11`，无需 pip 安装任何重型依赖）

**Windows PowerShell：**
```powershell
git clone https://github.com/wjq0825/TraceTune.git
cd TraceTune

# 一键跑完 46 项自动发现测试 + 5 大基准案例 + 生成交互式 HTML 前后对比看板
py scripts/verify_all.py

# 对你自己的真实 .eprj3 工程做只读高速体检
$env:PYTHONPATH = "src"; py -m tracetune.cli analyze C:\path\to\your_project_dir
```

**Linux / macOS Bash：**
```bash
git clone https://github.com/wjq0825/TraceTune.git
cd TraceTune

python3 scripts/verify_all.py
PYTHONPATH=src python3 -m tracetune.cli analyze /path/to/your_project_dir
```

跑完直接用浏览器打开 `outputs/benchmarks/case1_ddr_byte_lane/dashboard.html` 或 `case4_multilayer_ddr4_stackup/dashboard.html` 就能看到双栏 SVG 对比效果！

---

### 四、诚邀各位工程师试用并反馈（你的真实反馈将直接进入下一版迭代！）

为了把工具真正打磨到日常画板好用，特别征集以下 **3 类真实试用反馈**（在帖子下方留言或去 GitHub 提 Issue 均可）：

1. **拿自己的真实 `.eprj3` 板子跑 `tracetune analyze` / `impedance`**：欢迎反馈解析兼容性、是否存在未覆盖的图元/层叠写法；
2. **规则许愿**：你在高速画板时最希望增加哪类自动检查或绕线约束？（例如：盲埋孔背钻 Stub 检查、更多嘉立创标准阻抗叠层预设、X-Net 串阻等长等）
3. **MCP / Hardware CI 集成体验**：欢迎直接复制 `configs/mcp/` 接入 Claude Code / Cursor / Trae / Antigravity / QoderWork，或在 GitHub PR 里试用 `tracetune ci-gate` 的 SARIF 标注，分享你的实操截图与建议！

所有采纳的 Issue 与贡献者都会写入仓库致谢名单，感谢大家支持国产 EDA 工具生态！

`#嘉立创EDA AI生态热身赛`

---

## 附：视频平台（B 站 / 抖音 / 视频号）精简版简介

```text
基于嘉立创 EDA 专业版 .eprj3 与 lceda-pro CLI 开发的开源高速 PCB 约束检查、阻抗分析、45° 避障自动等长与硬件 CI 引擎 TraceTune（MIT 开源 · 零依赖）！
✅ 真实 4 层 .eprj3 工程实测：实机无头 eda.pcb_Drc 从 FAIL 翻转为 PASS（0 错误），原生测长误差 < 0.0002 mil
✅ 真 IPC-2141 单端 Z0 / 差分 Zdiff + DDR UI 时序预算 + 跨层等时（22.84 -> 0.00 ps）+ 同心耦合差分对蛇形
✅ 内置 8 工具标准 MCP Server（附 Claude Code/Cursor/Trae/Antigravity/QoderWork 5 套配置）+ SARIF 2.1.0 硬件 CI + 13 厂商多模型框架
✅ 一条 python scripts/verify_all.py 一键复现 46 项测试 + 5 大基准案例

开源仓库：https://github.com/wjq0825/TraceTune
欢迎拿自己的 .eprj3 工程实测并提 Issue！
#嘉立创EDA AI生态热身赛
```
