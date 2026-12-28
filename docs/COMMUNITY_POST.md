# 立创开源社区 / 论坛宣传与公开征集试用帖

> **适用平台**：立创开源硬件平台（OSHWHub）论坛 / 嘉立创 EDA 社区 / CSDN / 掘金 / 知乎  
> **必填话题**：`#嘉立创EDA AI生态热身赛`

---

## 帖子标题（任选其一）

1. **【开源工具征集试用】TraceTune：嘉立创EDA `.eprj3` 高速 PCB 约束检查 + 45° 避障自动等长引擎（零依赖 / 含 MCP）**
2. **还在手工拉 DDR/MIPI 蛇形线撞过孔？我用计算几何给嘉立创EDA 写了款开源自动等长与 SI 体检工具（求实板试用反馈）**

---

## 正文模板（直接复制发布，补上你的 GitHub 仓库链接与 HTML 看板截图即可）

各位画板大佬、硬件工程师和 AI 工具开发者好！

最近在参加 **#嘉立创EDA AI生态热身赛（工具生态赛道）**，结合嘉立创 EDA 专业版全新的纯文本 `.eprj3`/`.epcb2` 格式与 `lceda-pro` CLI，开源了一款**高速 PCB 约束检查与确定性自动等长调优引擎 —— TraceTune**。

* **GitHub 开源仓库**：`https://github.com/wjq0825/TraceTune`（欢迎 Star / Fork / 提 Issue！）
* **核心理念**：不靠纯 Prompt 玄学画板，而是用**确定性计算几何 + 多子窗口避障启发式求解**做底层内核，再用官方 `lceda-pro format validate` 闭环验证，同时通过标准 **MCP Server** 赋能 Claude Code / Cursor / Trae / Antigravity 等 AI Agent。

---

### 一、它能帮你解决什么实际画板痛点？

1. **一键高速 SI/几何体检（`tracetune analyze`）**
   - 自动解析 `.epcb2` 中的 `NET`（等长组 / 差分对）、`LINE`、`ARC`、`VIA`（含 `propagationDelay`）和 `PAD_NET`（含封装 `padLen`），输出长度、飞行时间（ToF）与 Skew；
   - 自动检出 **3W 并行串扰耦合**、**90°/锐角拐角**、**差分对耦合度不足**，以及 **L2/内层参考平面跨分割（Split-Plane Crossing）**，精准定位到 `(x, y)` 坐标。
2. **多子窗口 45° 避障自动蛇形等长（`tracetune tune`）**
   - 自动建立 2D 空间障碍索引（避开其他网络走线、过孔阵、板框），在无障碍走廊内生成 45° 倒角蛇形线；
   - 遇到 `locked: true` 锁定走线或物理空间不足时**优雅降级并输出瓶颈诊断**，绝不强行撞线或引入短路。
3. **100% 无损写回 + 官方校验零错误（`tracetune diff` / `verify-live`）**
   - 未调优图元字节级 100% 保持不变；调优后的 `.epcb2` 实测通过嘉立创 EDA 专业版 V4.1.140 官方 `lceda-pro format validate`（**0 Error / 0 Warning**）。
4. **单文件交互式 HTML 前后对比看板 & 零依赖 MCP Server**
   - 一条命令导出左右双栏 SVG 前后对比看板，肉眼直观核查每一段蛇形绕线；
   - `tracetune serve-mcp` 直接作为 MCP 工具接入你的 AI 编程助手。

---

### 二、实测战绩（3 个开箱即用基准案例）

* **Case 1（DDR 字节组 6 线 + GND 过孔避障）**：组内 Skew **`297.00 mil` → `0.00 mil`**，违例 `2 -> 0`，官方 `format validate` 0 Error。
* **Case 2（MIPI 差分对 + 3W 串扰 + 参考面跨分割）**：时钟差分对内 Skew **`40.00 mil` → `0.00 mil`**，精准标出跨地平面分割缝隙与 PWM 串扰段。
* **Case 3（BGA 8 过孔密集走廊 + 锁定网络压力测试）**：`QSPI_D0` 自动避开 8 颗过孔补长至 **`849.999 mil`**（目标 `850.0`），锁定线安全降级。

> *（此处插入 `outputs/benchmarks/case1_ddr_byte_lane/dashboard.html` 与 `case3` 的浏览器截图！）*

---

### 三、30 秒零依赖本地体验（纯 Python >= 3.11，无需 pip 装任何重型依赖）

```bash
git clone https://github.com/wjq0825/TraceTune.git
cd TraceTune

# 一键跑完 11 项测试 + 3 个基准案例 + 生成交互式 HTML 前后对比看板
python scripts/verify_all.py
```

跑完直接用浏览器打开 `outputs/benchmarks/case1_ddr_byte_lane/dashboard.html` 就能看到完整对比效果！  
如果你手头有自己的嘉立创专业版 `.eprj3` 工程，也可以直接跑体检（纯只读，不会修改原文件）：

```bash
PYTHONPATH=src python -m tracetune.cli analyze /path/to/your_project_dir
```

---

### 四、诚邀各位工程师试用并反馈（你的真实反馈将直接进入下一版迭代！）

为了把工具真正打磨到日常画板好用，特别征集以下 **3 类真实试用反馈**（在帖子下方留言或去 GitHub 提 Issue 均可）：

1. **拿自己的真实 `.eprj3` 板子跑 `tracetune analyze`**：欢迎反馈解析兼容性、是否存在未覆盖的图元/层叠写法；
2. **规则许愿**：你在高速画板时最希望增加哪类自动检查或绕线约束？（例如：盲埋孔 Stub 检查、差分对同步双线蛇形、特定阻抗叠层速度表等）
3. **MCP / Agent 集成体验**：如果你在 Claude Code / Cursor / Trae / Antigravity 里接入了 `tracetune serve-mcp`，欢迎分享你的实操截图或改进建议！

所有采纳的 Issue 与贡献者都会写入仓库致谢名单，感谢大家支持国产 EDA 工具生态！

`#嘉立创EDA AI生态热身赛`

---

## 附：视频平台（B 站 / 抖音 / 视频号）精简版简介

```text
基于嘉立创 EDA 专业版 .eprj3 工程文件与 lceda-pro CLI 开发的开源高速 PCB 约束检查与自动等长调优引擎 TraceTune！
✅ 确定性计算几何 + 45° 多子窗口避障蛇形等长（DDR 字节组 Skew 297 -> 0 mil）
✅ 3W 串扰 / 90° 拐角 / L2 参考平面跨分割 / 差分对耦合度自动体检
✅ 调优后通过官方 lceda-pro format validate 0 Error 校验，非走线图元 100% 无损
✅ 内置零依赖 MCP Server + 13 家主流大模型兼容测试框架 + HTML 前后对比看板

开源仓库：https://github.com/wjq0825/TraceTune
欢迎大家拿自己的 .eprj3 工程实测并提 Issue！
#嘉立创EDA AI生态热身赛
```
