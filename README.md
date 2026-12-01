# AI Agent 电路板设计

输入一句自然语言（例如「帮我设计一块 Arduino 最小系统板」），由 Agent 产出 **BOM 元器件清单 → 引脚级连接关系（JSON）→ KiCad 可打开的原理图**。

> 课程大作业项目仓库。五步走已全部打通，支持**网页界面 / 双击全自动 / 无密钥人工中转**三种入口。

---

## 四种使用方式

| 入口 | 适用 | 操作 |
|---|---|---|
| **网页界面** | 演示、录视频、答辩 | 双击 `一键网页版.bat`，浏览器里输入需求 |
| 交互修正 | 改参数（网页版暂未包含） | 双击 `一键改参数.bat` |
| 提交代码 | 每周留提交记录 | 双击 `一键上传.bat` |

网页界面只用 Python 标准库，**不需要额外装包**：启动后自动打开 `http://localhost:8765`，
输入需求点「开始生成」，页面上能看五阶段实时日志、对账结果、产物下载和内嵌 PDF 预览；
再加一个 **「运行电气检查 (ERC)」** 按钮，点一下就把 KiCad 的电气规则检查结果按类型列出来。

---

## 环境要求

| 组件 | 版本 | 说明 |
|---|---|---|
| Python | >= 3.10 | 已用 3.13 验证，3.10 / 3.11 / 3.12 亦可 |
| KiCad | 8.x | 原理图 / PCB 生成载体；自带独立 Python（含 `pcbnew`） |
| LLM API | OpenAI 兼容接口 | 课程统一密钥，或用学校算力平台 |
| Git | 任意较新版本 | 过程分依据，每周必须有 commit |

## 5 分钟跑起来

> 第一次接触 GitHub / KiCad / 电路？先看 **[docs/zero-to-week1.md](docs/zero-to-week1.md)**，那里是从零开始的手把手版本。

```bash
# 1. 建虚拟环境（别用系统 Python）
python -m venv .venv
# Windows PowerShell
.venv\Scripts\Activate.ps1
# Windows CMD / Git Bash
.venv\Scripts\activate

# 2. 装依赖
pip install -r requirements.txt

# 3. 配置
cp .env.example .env
#   然后用编辑器打开 .env，填 LLM_API_KEY 和 TEMPLATE_DIR

# 4. 自检（这一步会告诉你还差什么）
python scripts/env_check.py

# 5. 验证 KiCad 脚本接口
python scripts/hello_kicad.py
```

`env_check.py` 全部显示 `[ OK ]`、`hello_kicad.py` 在 `out/` 下生成 `_smoke.kicad_pcb`，就说明**第一周里程碑「脚手架跑通」达成**。

## 完整链路（已跑通）

```bash
# 1. 一句话需求 -> BOM + 连接关系 JSON + 报告
python scripts/mvp.py --mock                          # 无密钥时先用 mock 跑通
python scripts/mvp.py "帮我设计一块 Arduino 最小系统板"   # 有密钥时真实调用

# 2. 连接关系 JSON -> KiCad 原理图
python scripts/netlist_to_sch.py out/arduino_min_system_netlist.json

# 3. 对账：让 KiCad 自己反导网表，逐网络比对
python scripts/verify_sch.py out/arduino_min_system_netlist.json out/arduino_min_system.kicad_sch

# 4. 看一眼成品
kicad-cli sch export pdf --output out/board.pdf out/arduino_min_system.kicad_sch

# 5. 一句话改设计，重新生成（双击 一键改参数.bat 也可以）
python scripts/revise.py "把 C1 和 C2 换成 18pF"
python scripts/revise.py "把 R2 换成 470"
python scripts/revise.py "删除 C5"
```

第 3 步通过（`全部一致`）就等于证明了：**KiCad 认定的连接关系和你给的 JSON 完全相同**。

原理图用**正交导线**连接：元件排成一行，引脚经"逃逸车道"走到上下布线通道，
再按网络用横平竖直的导线连通（每个网络另挂一个名字标签，方便阅读与对账）。
布线器会主动避开三类会真短路的几何关系（共线重叠、端点落在别的线上、端点重合），
十字交叉则允许——KiCad 里交叉不算连接。

## 三个双击入口

| 入口 | 什么时候用 | 需要什么 |
|---|---|---|
| **`一键网页版.bat`** | 日常使用、演示、录视频 | 模型接口（`.env`） |
| **`一键改参数.bat`** | 改一个参数重出图（第 5 步） | 不需要模型 |
| **`一键上传.bat`** | 提交到 GitHub | 装过 Git |

模型接口的配置方法见 **[docs/auto-mode.md](docs/auto-mode.md)**（含本机 Ollama 完全离线方案）。

> 不想用黑窗口就直接走网页版，它是同一套后端的图形界面。
> 命令行等价入口：`python scripts/auto_run.py "需求"`。

## 没有 API 密钥怎么办

三条路，按推荐程度排：

**路线 A：人工中转（推荐，模型真实参与）**

在命令行执行 `python scripts/offline_run.py`。

脚本会分两步生成 Prompt 文件，你复制到任意网页版大模型（山大 AI 助手 / DeepSeek / 通义 / Kimi），
把回复存成 `out/offline/step1_reply.json`、`step2_reply.json`，脚本接着校验、出图、自动对账。
**模型是真的在干活，只是传输靠人手复制**——报告里如实写明即可。

**路线 B：内置模板（纯程序，作为离线兜底）**

```bash
python scripts/mvp.py --mock
```

不调用任何模型，直接用 `data/sample_netlist.json`。用于证明下游链路可用。
**报告里必须注明这是模板数据，不是模型输出。**

**路线 C：本地小模型**

装 Ollama 跑 Qwen 1.5B 之类。理论上完整，但 7B 以下的模型输出稳定 JSON 的能力很差，
配合 `src/llm.py` 的重试闭环才勉强能用。赶时间不推荐。

## 目录结构

```
pcb-agent/
├── 一键网页版.bat           # 双击打开本地网页界面（推荐）
├── 一键改参数.bat           # 双击做第 5 步：一句话改设计
├── 一键上传.bat             # 双击提交到 GitHub（无需命令行）
├── web/
│   ├── app.py               # 本地网页服务（仅标准库）
│   └── index.html           # 单页界面
├── deliverables/            # 交付物：设计报告（md+docx）、原理图 PDF/KiCad、BOM
├── src/
│   ├── settings.py          # 读取 .env 配置
│   └── kicad_env.py         # 探测 KiCad 安装路径、自带 Python、pcbnew
├── scripts/
│   ├── env_check.py         # 环境自检（W1 核心工具）
│   ├── hello_kicad.py       # KiCad 接口连通性测试
│   ├── mvp.py               # 一句话需求 -> BOM -> 连接关系 JSON
│   ├── check_netlist.py     # 连接关系 JSON 结构校验
│   ├── netlist_to_sch.py    # 连接关系 JSON -> KiCad 原理图
│   ├── verify_sch.py        # 原理图对账（反导网表逐网络比对）
│   ├── netlist_to_pcb.py    # 连接关系 JSON -> PCB（需 KiCad 自带 python）
│   ├── erc_report.py        # ERC 电气规则检查（结果翻译成人话）
│   ├── revise.py            # 第 5 步：一句话改设计并重新生成
│   ├── erc_report.py        # ERC 电气规则检查（结果翻译成人话）
│   └── md_to_docx.py        # 设计报告 Markdown -> Word
├── docs/
│   ├── zero-to-week1.md     # 零基础完全手册（GitHub / 电路常识 / KiCad 手把手）
│   ├── week1-checklist.md   # 第一周任务清单与验收标准
│   └── kicad-crash-course.md# KiCad 概念速成 + 五个坑
├── data/
│   ├── arduino_min_system_bom.csv    # 参考 BOM（认知用，非标准答案）
│   └── sample_netlist.json           # W3 目标输出格式样例
├── out/                     # 运行产物，已 gitignore
└── .env                     # 本地密钥配置，已 gitignore
```

## 8 周路线（来自课程宣讲）

| 周次 | 内容 | 里程碑 |
|---|---|---|
| W1 | 背景学习 + 环境搭建 | 脚手架跑通 |
| W2 | Agent 原理入门（Prompt + 工具调用） | 会写工具调用 |
| W3–W4 | 最小原型 MVP：自然语言 → BOM + 连接表 → JSON | MVP 演示 |
| W5–W6 | KiCad 集成：JSON → 真实原理图 + 改需求 | 原理图生成 |
| W7 | 迭代优化 + DRC 闭环 | 闭环通过 |
| W8 | 报告与答辩 | 正式交付 |

## 常见问题

**Q：`env_check.py` 报 KiCad 未找到，但我装了。**
装在非默认路径时，把 `KICAD_HOME` 指到带版本号的那一层，例如 `D:\KiCad\8.0`（该目录下应有 `bin\kicad-cli.exe`）。

**Q：`hello_kicad.py` 说当前解释器没有 `pcbnew`。**
正常现象。KiCad 自带独立 Python，脚本会自动改用 `KiCad\8.0\bin\python.exe` 重新执行，不需要你手动切换。

**Q：原理图能用 Python 直接生成吗？**
KiCad 8 **没有**官方 eeschema Python API（`pcbnew` 只管 PCB）。可行路线是直接生成 `.kicad_sch`（S-expression 文本），或使用 `kicad-skip` 这类第三方库。这一点务必先和课程模板的实现方式对齐。

**Q：控制台中文乱码。**
用 Windows Terminal 或 VS Code 内置终端；CMD 里先执行 `chcp 65001`。

## PCB 生成

原理图 OK 之后可以继续出 PCB（封装 + 板框 + 两层走线）。**必须用 KiCad 自带的 Python**（要 `pcbnew`）：

```bash
"D:\apps\KiCad\bin\python.exe" scripts/netlist_to_pcb.py out/auto/Board_netlist.json
kicad-cli pcb drc --output out/auto/drc.rpt out/auto/Board.kicad_pcb
```

布线方式：每个焊盘在 F.Cu 上横向逃出封装 → 竖直落到自己的通道高度 → 过孔切到 B.Cu，
同网络的过孔在 B.Cu 上用水平干线串起来。两层分工，交叉不算短路。

实测两块板都是 **DRC 0 违规、0 未连接**，但布局是"一行排开"，属于工程雏形，不是可投产的板子。

## 生成之后怎么检查

完整方法见 **[docs/how-to-check.md](docs/how-to-check.md)**，四层从省事到严格：

```bash
# 第 3 层：反导对账（最硬的证据，逐引脚比对）
python scripts/verify_sch.py out/auto/Board_netlist.json out/auto/Board.kicad_sch

# 第 4 层：ERC 电气规则检查（查"合理不合理"，结果分组成人话）
python scripts/erc_report.py out/auto/Board.kicad_sch
```

> 对账通过只说明"图忠实于 JSON"，**不说明电路本身合理**。ERC 才能发现空脚、
> 电源未驱动这类问题——两者都要看。

## 界面预览

![网页界面](docs/ui-preview.png)

左侧输入需求、中间看五阶段实时日志、下方直接下载产物与预览 PDF。
