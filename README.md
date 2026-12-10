# AI Agent 电路板设计

输入一句自然语言（例如「帮我设计一块 Arduino 最小系统板」），由 Agent 产出 **BOM 元器件清单 → 引脚级连接关系（JSON）→ KiCad 可打开的原理图**。

> 课程大作业项目仓库。五步走已全部打通，支持**网页界面 / 双击全自动 / 无密钥人工中转**三种入口。

---

## 四种使用方式

| 入口 | 适用 | 操作 |
|---|---|---|
| **桌面图标（推荐）** | 日常生成、录视频 | 双击桌面上的 **PCB Agent**，全程不出现命令行窗口，浏览器自己打开 |
| 网页界面（要看得见日志） | 排查问题 | 双击 `一键网页版.bat`（有黑窗口，能实时看输出，日志也写进 `out/web.log`） |
| 命令行改参数 | 不想开浏览器 | 双击 `一键改参数.bat`（网页里的「微调参数」区功能相同，二选一） |
| 提交代码 | 每周留提交记录 | 双击 `一键上传.bat`，输入一句话说明本周做了什么 |

桌面图标是用 `scripts/make_shortcut.py` 生成的，**直接指向 `pythonw.exe`**，
不经过任何 `.vbs`（原因见文末"关于每改两次要重启一下"）。

> 为什么还会闪窗：`pythonw` 只是"自己没有窗口"，它启动的 `python.exe`、`kicad-cli.exe`
> 都是控制台程序，父进程没控制台时 Windows 会给它们各分配一个。项目里所有子进程调用都加了
> `CREATE_NO_WINDOW`（`src/winproc.py`），这才是彻底不弹窗的关键。

网页界面只用 Python 标准库，**不需要额外装包**：启动后自动打开 `http://localhost:8765`，
输入需求点「开始生成」，页面上能看五阶段实时日志、对账结果、产物下载、**PCB 版图**和**原理图**预览；
再加一个 **「运行电气检查 (ERC)」** 按钮，点一下就把 KiCad 的电气规则检查结果按类型列出来。

PCB 预览是 `kicad-cli pcb export svg` 现场导的（约 0.8 秒），卡片右上角可切**顶层 / 底层**
（底层加 `--mirror`，看到的是从板子背面看过去的样子）。只导单层是有原因的：两层一起导，
底层 GND 铺铜会整块盖在顶层上面，什么都看不见。导出的 SVG 按 mtime 缓存，PCB 重建过才会重导。

两张预览图都自带查看器：**滚轮以鼠标为中心缩放、按住拖动平移、双击复位**，右下角还有
`− / + / 适应` 三个按钮。缩放时 ERC 标记会按 `1/scale` 反向缩放，所以点永远是 11px，
不会跟着图一起放大成一片色块。

图纸是 `fetch` 回 SVG 后**内联进页面**的，不是 `<img>` 套 `transform`：后者浏览器会先按
固定尺寸把图栅格化，放大就是把位图拉大，字会糊；内联之后缩放走矢量重绘，放到 3 倍、10 倍
丝印文字和网络标签边缘都是干净的。KiCad 导出时本来就把文字转成了描边路径，天生是矢量。

**ERC 的问题点会标在版图上，也会标在原理图上。** 点「运行电气检查」之后，页面下方是
**PCB 版图 → 原理图 · ERC 标点** 两张卡，两边标的是同一批问题（原理图 PDF 仍在文件列表里，
点一下就能看）：

| 颜色 | 含义 |
|---|---|
| 红点 | 必改——这样接电路功能会出错 |
| 橙点 | 待确认——多数情况要连，但存在合理不连的场景 |
| 灰点 | 可悬空——空闲 GPIO、排针空脚这类，属正常设计 |

原理图卡片默认只画红点和橙点（图纸密集，几十个灰点会糊成一片），右上角可切「全部」和「放大」。
鼠标停在点上立刻弹出「位号.引脚 + 为什么判成这样」——用的是自绘提示框，不是浏览器自带的
`title`（那个要等一秒才出现，长文本还会被截断），并且可点范围放大到 24px，不用瞄准。

两边的坐标来源不同，值得区分：

- **PCB**：ERC 报告给的是原理图坐标，和 PCB 不是一套，中间用「位号 + 引脚号」做桥，
  由 `scripts/pcb_marks.py`（需要 `pcbnew`）换算成板内相对位置。
- **原理图**：报告里的 `@(386.08 mm, 118.11 mm)` 就是图纸坐标，`kicad-cli sch export svg`
  导出的 viewBox 也是同一套，**除以画布宽高即可**，不需要任何换算桥。

前端都按百分比定位，不依赖 SVG 自己的坐标系，所以换导图参数、换板子尺寸都不会飘。

## 问 AI：让模型读着产物回答问题

页面底部有一张「问 AI」卡片。它不是通用聊天窗口——发问题之前，后端会先把这次生成的
**事实**拼成一段上下文：用户需求、器件清单（位号/值/封装/引脚数）、完整网络表、
ERC 每条判定、DRC 报告、最近三个版本。模型只依据这些回答，事实里没有的引脚不许编。

三个入口：

- **建议问题**：按当前状态生成，跑过 ERC 就会多出「必改的几条怎么修」「待确认的要不要管」。
- **ERC 卡片上的「让 AI 分析这份结果」**：一次把必改、待确认全过一遍，给后果和改法。
- **每条 ERC 后面的「问 AI」**：只问这一条，回答更聚焦。

回答是流式的（`text/event-stream`，首字约 1–2 秒），可以随时点「停止」；
换板子、改参数、恢复旧版都会自动清空对话——不然上一块板的引脚会污染这一块。

实现上就三块：`src/llm.py` 的 `chat_stream()`（OpenAI 兼容接口，逐段 yield）、
`web/app.py` 的 `_chat_facts()`（从磁盘产物里攒事实）和 `_chat_sse()`（推流），
前端 `mdLite()` 只认粗体、行内代码和列表三种标记，先转义再渲染。
没有配密钥时不会假装回答，直接回一条「去 .env 填 LLM_API_KEY」。

## ERC 规则库：判「该不该连」

ERC 只会说「这个脚没连」，不会说该不该连。一块 17 器件的 Arduino 板 ERC 原始 49 条，
其中 45 条是库表提示、没用到的 GPIO、以及本来就该悬空的脚——全报出来等于没报。

`data/pin_rules.json` 把每条判成 **必改 / 待确认 / 可悬空**，判据按优先级取：

1. 虚拟符号（PWR_FLAG 这类 PCB 上没有的）
2. 与引脚无关的检查项（库表未登记、栅格没对齐）
3. 器件级规则里的具体引脚（如 CH340G 的 `UD+` 必接、`~{CTS}` 可悬空）
4. 器件级默认判定
5. 引脚电气类型（电源输入必接、双向可悬空、无源要按器件看）
6. 检查项默认

规则放在 JSON 里，**改规则不用改代码**，改完刷新页面就生效（按 mtime 重载）。

实测同一块板：49 条 → **必改 3 条**（CH340G 的 D+/D- 悬空、LED 阳极悬空），
待确认 1 条（V3 退耦脚），其余 45 条判为可悬空。

```bash
python scripts/erc_report.py out/auto/Board.kicad_sch          # 人读版
python scripts/erc_report.py out/auto/Board.kicad_sch --json   # 给程序读
```

## ERC 反馈闭环：查出来之后能修

只报问题不给修法，链路是断的。ERC 卡片上有一个 **「按 AI 建议修复 N 条必改」**：

1. 模型读网表和必改项，输出**网表级**补丁（`{"op":"connect","ref":"U2","pin":"5","net":"USB_D_PLUS"}`）；
2. 服务端逐条校验——引脚必须真实存在、不能把电源接到地、`connect` 会自动把该脚从原网络摘下来；
3. 页面先给**补丁预览**（改哪几处、每处修的是哪条），点「应用并重建」才动手；
4. 重建原理图与 PCB，**再跑一次 ERC**，用必改数的变化验收：`必改 3 → 0，修好了`；
5. 改坏了（必改数反而变多）自动回滚到动手前那一档。

只修「必改」不修「待确认」——后者是设计取舍，模型判断不了。实测它会把 CH340G 的
`V3`（内部 3.3V 输出）直接接到 GND 来消掉提示，那是短路，所以这一类强制留给人。

模型只能改连接，加不了器件。遇到「必须串限流电阻」这种，它会在 summary 里写明妥协
（例如「D2 阳极直接接 VCC 会常亮，正确做法是串电阻，但需要新增器件」）。

### 补丁没通过校验时

这一层是整套流程最容易断的地方，所以做了三道处理：

**1. 引脚名自动换引脚号。** 模型最常犯的错是把引脚名当引脚号写（`pin:"V3"` 而实际编号是 `5`）。
校验时按「引脚名 → 引脚号」做唯一映射，换过去继续执行，不因为一个书写习惯整条作废。
同名多引脚（NC 常见）不映射——猜错一个 NC 脚比拒绝更糟。

**2. 自动重试一次。** 有「可纠正」的拒绝（位号写错、引脚号不存在、格式不对、漏 net）时，
把被拒原因原样喂回模型，让它按合法引脚号重写，取通过条数多的那版。
prompt 里直接列「`U2` 共 16 脚：1=GND, 2=TXD, …, 5=UD+」，把「猜」变成「选」。

**电源接地这类危险操作不重试**——模型只会换一种方式犯错。

**3. 改网表解决不了的，直接不交给模型。** `power_pin_not_driven`、`lib_symbol_issues`
这几类问题，正解是加 PWR_FLAG 符号或改库，不是改连接。实测让模型硬修，它会把 7805 的
输入脚从「经防反接二极管之后」改接到「二极管之前」——ERC 绿了，防反接没了。
这类直接返回「这个问题改网表解决不了」，页面列出每条必改项和一句能照着做的话
（「在 KiCad 里给该网络加一个 PWR_FLAG 符号」），并给一个「去问 AI 怎么改」的入口。

补丁彻底不可用时，页面不会只丢一句「失败」，而是把被拒原因逐条列出来、附上手动改法。

```bash
python scripts/erc_fix.py out/auto/Board_netlist.json --plan    # 只看补丁，不落盘
python scripts/erc_fix.py out/auto/Board_netlist.json --apply   # 写回网表（留 .bak）
python scripts/erc_apply.py out/auto/Board_netlist.json         # 应用+重建+复查（网页用这个）
```

「写网表 + 重建 + 复查」合成一个脚本，是为了少一次子进程：这台机器上服务进程能
spawn 的次数有限（见 `src/winproc.py`），拆成两步会在连续操作几次后报「退出码 5」。

## 生成完之后改参数

页面最下面的「微调参数」区，两种改法可以混用：

- **直接改表**：元件表里改「值」，改过的格子会变黄，点「应用修改」；
- **说一句话**：`把 C1 和 C2 换成 18pF` / `把电容换成 100nF` / `删除 C5`。

改完**不重新调用模型**（省 20 秒和一次 API），但原理图、PDF、PCB、DRC 会一起重建 ——
只改原理图会让板和图对不上，这是最难发现的一类错误。原网表会自动备份到
`out/auto/.backup/`，改坏了能退回去。实测改三颗电容约 8 秒。

## 历史版本

每次生成、每次改参数都会自动留一档（只存网表，产物能用它重新生成），
页面下方「历史版本」里可以一键恢复到任意一版。恢复前当前状态也会先存一档，
不会丢。保留最近 20 份，超出自动清理。

## 关于"改几次要重启一下"

**这个问题已经修好了。** 之前网页服务跑过几次 PCB 生成后，就再也创建不了任何子进程
（连 `python -c pass` 都返回 5，且没有任何错误输出），只能靠"跑满 5 次就提示重启"绕过去。

排查下来是**继承 stdin** 的问题：`pythonw` 拉起的服务进程没有有效的标准输入，子进程默认
继承它；第一次跑完 `kicad-cli`（Qt 程序，退出时会关掉继承来的句柄）之后，父进程的 stdin
就废了，此后每次 `CreateProcess` 都拿到 `ERROR_ACCESS_DENIED(5)`。

修法只有一行：给所有子进程显式 `stdin=subprocess.DEVNULL`（统一写在 `src/winproc.py`
的 `hidden()` 里，所有调用点自动生效）。实测同一个服务进程连跑 **8 次 ERC 全部正常**，
修之前第 2 次必失败。上限也因此从 5 提到 30，只作为保险丝。

早前还修过另一半：子进程原来用 `CREATE_NO_WINDOW` 启动（"完全没有控制台"），换成
`STARTUPINFO + SW_HIDE`（照常建控制台、只把窗口藏起来，依然不闪黑框）。

顺带修掉了一个更危险的问题：以前 ERC 在子进程起不来时会**悄悄拿上一次的报告冒充
这次的结果**（因为报告文件还在，只是没被刷新）。现在会比对报告的修改时间，没刷新
就明确报错——静默失败比报错更难查。

> 桌面快捷方式直接指向 `pythonw.exe`，**不要**经过 `.vbs`/`wscript` ——
> 经 wscript 启动的进程会被放进它的 job 里，在 job 里连子进程都创建不了，
> 第一次生成就会失败（`kicad-cli` 和 `pcbnew` 全部返回 5）。

「按 ERC 建议修复」算一次任务（它内部要跑 rebuild + ERC，但只 spawn 一个脚本），
和生成、改参数共享同一个 30 次上限。

服务在后台常驻，关掉浏览器不会停它。**要重启就点页面底部的「重启服务」**——
直接双击桌面图标是重启不了的：旧进程还占着 8765，新进程一看「已经有服务在跑」
就直接退出，页面还是原来那个（这也是「重启也没用」的原因）。

「重启服务」会先由 shell 拉起一个新进程，再让旧进程退出让出端口；拉不起来就不退出，
免得服务彻底消失。要彻底停掉，重启电脑或在任务管理器里结束 `pythonw.exe` 即可。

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
│   └── index.html           # 单页界面：生成 / 微调 / 历史版本 / PCB / 原理图标点
├── deliverables/            # 交付物
│   ├── 设计报告.md / .docx
│   ├── 答辩PPT.pptx
│   ├── 录屏脚本.md          # 演示视频的分镜与旁白
│   ├── 原理图.kicad_sch / 原理图.pdf
│   ├── PCB.kicad_pcb / PCB预览.svg / PCB_DRC报告.rpt
│   └── 元器件清单.csv
├── src/
│   ├── settings.py          # 读取 .env 配置
│   ├── kicad_env.py         # 探测 KiCad 路径、自带 Python、pcbnew
│   ├── llm.py               # 模型调用与 JSON 重试闭环
│   ├── netlist_check.py     # 网表结构校验
│   ├── sch_writer.py        # 写 .kicad_sch（含符号/导线/标签）
│   ├── sch_router.py        # 正交导线布线器
│   ├── sch_wired.py         # 导线与引脚对齐
│   ├── fp_fix.py            # 封装名纠正
│   ├── pcb_layout.py        # 聚类摆放
│   ├── pcb_router.py        # 两层 A* 布线
│   ├── pin_rules.py         # ERC 规则库加载与判定
│   └── winproc.py           # 子进程不弹窗（STARTUPINFO + SW_HIDE）
├── scripts/
│   ├── env_check.py         # 环境自检（W1 核心工具）
│   ├── hello_kicad.py       # KiCad 接口连通性测试
│   ├── mvp.py               # 一句话需求 -> BOM -> 连接关系 JSON
│   ├── check_netlist.py     # 连接关系 JSON 结构校验
│   ├── netlist_to_sch.py    # 连接关系 JSON -> KiCad 原理图
│   ├── verify_sch.py        # 原理图对账（反导网表逐网络比对）
│   ├── netlist_to_pcb.py    # 连接关系 JSON -> PCB（需 KiCad 自带 python）
│   ├── drc_loop.py          # DRC 闭环：判 → 改参数 → 重画 → 再判
│   ├── pcb_marks.py         # ERC 问题点 → PCB 焊盘坐标（需 pcbnew）
│   ├── sch_marks.py         # ERC 问题点 → 原理图坐标（纯 Python，无需 pcbnew）
│   ├── erc_report.py        # ERC 检查 + 规则库判定（必改/待确认/可悬空）
│   ├── erc_fix.py           # ERC 必改项 -> 网表补丁（模型出方案 + 严格校验）
│   ├── erc_apply.py         # 应用补丁 + 重建 + 复查（一次 spawn 跑完）
│   ├── revise.py            # 第 5 步：一句话改设计并重新生成
│   ├── rebuild.py           # 改参数后从网表重建全部产物
│   ├── offline_run.py       # 无密钥时的人工中转流程
│   ├── auto_run.py          # 命令行全自动流水线
│   ├── md_to_docx.py        # 设计报告 Markdown -> Word
│   ├── make_icon.py         # 生成 icon.ico
│   └── make_shortcut.py     # 生成桌面快捷方式
├── docs/
│   ├── zero-to-week1.md     # 零基础完全手册（GitHub / 电路常识 / KiCad 手把手）
│   ├── week1-checklist.md   # 第一周任务清单与验收标准
│   ├── kicad-crash-course.md# KiCad 概念速成 + 五个坑
│   ├── failure-cases.md     # 16 个失败案例的完整记录
│   └── how-to-check.md      # 四层验收方法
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

原理图 OK 之后可以继续出 PCB（封装 + 板框 + 铺铜 + 两层走线）。**必须用 KiCad 自带的 Python**（要 `pcbnew`）：

```bash
"D:\apps\KiCad\bin\python.exe" scripts/netlist_to_pcb.py out/auto/Board_netlist.json
kicad-cli pcb drc --output out/auto/drc.rpt out/auto/Board.kicad_pcb
```

三件事：**聚类摆放 + 网格迷宫布线 + GND 铺铜**。

- **摆放**（`src/pcb_layout.py`）：按连接度聚类——共享网络多、网络引脚少的元件算"关系近"
  （电源网络权重压到 28%，否则 GND 会把全板粘成一团）。簇内小簇用"卫星贴脚"（元件贴到它连的那个引脚旁），
  大簇用 BFS 顺序铺网格；簇之间按面积做左下角装箱。
- **布线**（`src/pcb_router.py`）：0.5 mm 网格的两层 A*，只走横竖，换层打过孔（代价 14 格）。
  底层代价 ×3.2 → 信号优先走顶层，底层尽量留成完整地平面。每个接入点预留 6 格（3 mm）逃逸走廊，
  否则先布的网络会贴着芯片外沿修"高速路"，把后面所有引脚堵死。
- **铺铜**：GND 双层铺铜；SMD 地焊盘旁自动打过孔缝合到底层地平面（贴片焊盘只长在顶层，
  顶层铜被切碎时它就断地了）。

生成器会同时写一份同名 `.kicad_pro`（线宽 0.2 / 间距 0.15），否则 `kicad-cli` 用内置默认值判定，
结论不可比。布线还会计时三种网络顺序各布一遍、取失败最少的那次。

实测三块板 **DRC 0 违规、0 未连接**，Arduino 板从 296.6 × 108.6 缩到 96.6 × 88.3 mm（面积降 74%）。
布局是"簇 + 装箱"的工程近似，没有做阻抗、热与工艺，属于可演示的雏形，不是可投产的板子。

## DRC 闭环

只跑一次 DRC 是「检查」，不是「闭环」。`scripts/drc_loop.py` 把三步串成循环：
**判 → 按报告改参数 → 重画再判**，最多 4 轮，评审规则固定为间距 0.15 / 线宽 0.20。

```bash
# 默认：一轮即过（就是常规出板流程）
python scripts/drc_loop.py out/auto/555_Blinker_netlist.json

# 压测：第 1 轮故意按 0.05 间距画、按 0.15 判，逼出违规再修回来
python scripts/drc_loop.py out/auto/555_Blinker_netlist.json --stress
```

压测实测：第 1 轮 8 条违规 → 第 2 轮 6 条 → 第 3 轮 0 条收敛。不加压测时默认参数一轮通过。

## 生成之后怎么检查

完整方法见 **[docs/how-to-check.md](docs/how-to-check.md)**，四层从省事到严格：

```bash
# 第 3 层：反导对账（最硬的证据，逐引脚比对）
python scripts/verify_sch.py out/auto/Board_netlist.json out/auto/Board.kicad_sch

# 第 4 层：ERC 电气规则检查（查"合理不合理"，结果分组成人话）
python scripts/erc_report.py out/auto/Board.kicad_sch
```

> 对账通过只说明"图忠实于 JSON"，**不说明电路本身合理**。ERC 才能发现空脚、
> 电源未驱动这类问题——两者都要看。规则库（`data/pin_rules.json`）再往前一步：
> 把「这个脚该不该连」也判出来，49 条噪声能压成 4 条真问题。

## 界面预览

![网页界面](docs/ui-preview.png)

左侧输入需求、中间看五阶段实时日志、下方直接下载产物与预览 PDF。
