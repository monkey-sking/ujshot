# ujshot

> **Zero-invasion iOS Simulator UI walkthroughs, OCR/AX CI gates, multi-round visual review board & local AI agent dispatcher.**

No SDK to link, no `@ViewBuilder` macro side effects, no source code edits required. Drive any iOS app in the Simulator from declarative JSON flows, verify on-screen copy with Vision OCR + regex rules, review dark/light builds side-by-side or with a curtain slider, long-press live screens to extract AX/OCR element clues, and dispatch annotations with red-box marker PNGs directly to **Claude Code**, **Codex**, **Antigravity**, or **OpenCode**.

### Highlights

- **Declarative JSON walkthroughs & CI gates** (`ujshot run --flow smoke`): 5-step element resolution (`AXUniqueId` → prefix → `AXLabel` → contains → Vision OCR coordinates), `expect` / `expectAbsent` (including `re:` regex rules), dead-tap detection (`no-visible-change`), and non-zero exit codes for CI.
- **Zero-invasion AX/OCR element inspection**: Automatically archives `.meta/*.ax.json` and `.ocr.json` sidecars; pin or box annotations resolve the target element (`#identifier`, `AXLabel`, enclosing `within` container, and same-row `near` labels) and attach red-box marker screenshots when dispatching to agents.
- **Multi-round Dark/Light Review Board** (`ujshot-board`): Single daemon hosting multiple boards under `/b/<name>/`, strict dark/light appearance slots, `after/<build>/` per-build preservation, automatic unchanged-screen deduplication, cross-screen regression detection (`↻ updated`), and side-by-side / curtain-slider / single-image views.
- **Navigation Mind Map** (`🗺 导图`): Dual `🏛 架构` (optional curated `map.json` or auto-clustered IA) and `🔀 路径` (`tap → shot` traversal) views with round-vs-round diff status, hover thumbnail preview, and planned placeholder nodes.
- **Live Simulator Control & Long-Press Annotate**: Tap, swipe, type, and launch inside the browser; long-press (`480ms` or `Option+Click`) to freeze a crisp frame, inspect the pressed element, and open an annotation right away.
- **Local AI Agent Dispatch**: Serial per-repo execution queue with live `stream-json` progress & `--resume` session continuation, plus direct `codex queue` hot-session injection via CLI or Web UI.

### Quickstart

Requires macOS + Xcode Simulator + [AXe](https://github.com/cameroncooke/AXe). Core runtime has zero mandatory Python dependencies (`[diff]` adds Pillow for pixel diffs and red-box marker images).

```bash
brew install cameroncooke/axe/axe
uv tool install "git+https://github.com/monkey-sking/ujshot.git" --with pillow
# or: pipx install "git+https://github.com/monkey-sking/ujshot.git[diff]"

ujshot doctor
ujshot init
ujshot run --flow smoke --board-dir artifacts/review-board --board-as-after --serve
```

---

## 中文文档

iOS 模拟器界面走查自动化：**点进去 → 截图 → 抓 AX 树 → OCR 识别文案 → 出一份 HTML 图册**，一条命令。

```bash
ujshot run --flow smoke --open
```

它不做「像素级设计稿比对」（那是另一类工具），它回答的是三个更朴素的问题：

1. 这些界面**点得进去**吗？（链路能不能走通）
2. 进去以后**显示的是不是该显示的东西**？（`expect` / `expectAbsent` 文案断言）
3. 点完**有没有反应**？（相邻两屏像素差 < 0.5% 就判 `no-visible-change`）

因为判定是机器做的，它可以直接当 CI 关卡用：任一屏不达标就 `exit 1`。

---

## 装

需要 macOS + Xcode（模拟器）+ [axe](https://github.com/cameroncooke/AXe)。

```bash
brew install cameroncooke/axe/axe     # AX 树 / 点击 / 滑动
xcode-select --install                # 如果还没装命令行工具

git clone https://github.com/monkey-sking/ujshot.git ~/dev/ujshot
pipx install -e ~/dev/ujshot          # 或者：pip install -e ~/dev/ujshot[diff]
```

`[diff]` 会装 Pillow（像素差判定）。不装也能跑，只是跳过 diff 那一项。

```bash
ujshot doctor        # 自检：xcrun / axe / OCR / Pillow / 配置
ujshot devices       # 列已启动的模拟器
```

OCR 用的是系统 Vision，首次运行会把自带的 Swift 小工具编译到
`~/Library/Caches/ujshot/`（不用手动做任何事）。

---

## 用

### 1. 在任何项目里初始化

```bash
cd /path/to/your-app
ujshot init
```

生成 `ujshot.toml` + `flows/smoke.json`。`bundle_id` 会尝试从 `project.yml` 里猜，
猜不到就写 `com.example.app`——**这是唯一必填项**。

```toml
[app]
bundle_id = "com.example.app"
state_path = ""                 # 可选：种子数据写进容器的哪个文件

[device]
name = "iPhone 18 Pro Max"
appearance = "dark"

[paths]
out = "ujshot-out"
flow_dir = "flows"

[board]
script = ""                     # 可选：外部评审板脚本（见下）
port = 8766
```

`ujshot.toml` 会从当前目录**向上查找**，所以在子目录里跑也能命中。

### 2. 写一条流程

`flows/smoke.json`：

```json
{
  "name": "smoke",
  "note": "最小冒烟：三个 Tab + 一个模块",
  "startTab": "tab.home",
  "steps": [
    { "op": "shot", "id": "01-home", "title": "首页", "expect": ["首页"] },
    { "op": "tap", "label": "设置", "wait": 2.2 },
    { "op": "shot", "id": "02-settings", "title": "设置页",
      "expect": ["设置"], "expectAbsent": ["TODO"] }
  ]
}
```

### 3. 跑

```bash
ujshot run --flow smoke --open
```

产物在 `ujshot-out/<时间戳>-smoke/`：

```
index.html      图册：每屏缩略图 + diff% + AX 节点数 + 判定
steps.json      每步回执（含 OCR 原文、判定、耗时相关字段）
screens/*.png   原图
trees/*.json    AX 树原文
ocr/*.json      OCR 行 + 归一化坐标
```

---

## 流程文件参考

### 顶层字段

| 字段 | 作用 |
|---|---|
| `name` | 流程名，也是默认输出目录后缀 |
| `note` | 说明，会显示在图册顶部 |
| `startTab` | 启动后先点这个 identifier（如 `tab.home`） |
| `launch.restart` | 是否重启 App（默认 `true`） |
| `launch.args` | 传给 App 的启动参数 |
| `beforeMap` | `{shotId: 改前图文件名}`，灌评审板时用 |
| `steps` | 步骤数组 |

### 步骤

| `op` | 必填 | 可选 | 说明 |
|---|---|---|---|
| `shot` | `id` | `title` `note` `parent` `expect` `expectAbsent` | 截一屏并判定。`id` 同时是文件名，必须唯一 |
| `longshot` | `id` | `title` `note` `parent` `maxScrolls` `scrollRatio` `wait` `duration` `expect` `expectAbsent` | 自动慢滑截多屏并去重拼接为长图；对全帧 OCR 并集断言后滑回顶部（缺 Pillow 时降级为 `shot`） |
| `tap` | 见下 | `wait` `dangerous` `optional` | `id` / `label` / `x`+`y` 任一定位方式 |
| `ensure` | `text` | `then` `retries` `wait` | 确保文案在屏幕上；不在就点 `then` 里的目标重试 |
| `swipe` | — | `from` `to` `wait` | 纵向滑，`from`/`to` 是屏高比例（0.75 → 0.32） |
| `type` | `text` | — | 往焦点输入，**仅 ASCII** |
| `clipboard` | `text` | `paste` | 走剪贴板 + Cmd+V，中文用这个 |
| `key` | `code` | `modifiers` | HID 键码；`modifiers: [227]` 是 Cmd |
| `wait` | — | `seconds` | 硬等 |
| `expect` | `text` | — | 断言当前屏出现这些文案 |
| `launch` | — | `args` | 重启 App |
| `back` | — | — | 点 `BackButton`，找不到就左缘右滑 |

**`tap` 的定位顺序**（每一步都试，命中即停）：

```
identifier 全等 → identifier 前缀 → label 全等 → label 包含 → OCR 坐标兜底
```

OCR 兜底不是锦上添花：`axe describe-ui` 在部分模拟器上会偶发只返回应用根节点，
这时所有 id / label 都查不到，只有 OCR 坐标还能点。所以**流程里写 `label` 最稳，
坐标最不稳**（换机型就废）。

**`dangerous`**：`tap` 的标签命中删除 / 清空 / 退出这类词时会被跳过，并在回执里
记 `skipped`。走查不该改用户数据。

**`optional`**：目标不存在不算失败（用于"有就关掉"的收尾动作）。

---

## 判定

| `verdict` | 含义 | 算失败 |
|---|---|---|
| `ok` | 截图成功、`expect` 全中、`expectAbsent` 全无、与上屏有明显差异 | 否 |
| `no-visible-change` | 与上一屏像素差 < 0.5%（点了没反应） | 是 |
| `expect-missing` | `expect` 里有词没在 OCR 里出现 | 是 |
| `unexpected-text` | `expectAbsent` 里的词出现了 | 是 |
| `ocr-unavailable` | 要断言文案但 OCR 跑不起来 | 是（**不假装通过**） |
| `skipped` | 危险点击被跳过 | 否 |
| `optional-missing` | 可选目标不存在 | 否 |

`expectAbsent` 是这套工具最实用的一个字段。典型用法：中文界面里不该出现 ISO
货币代码，或用 `re:<正则>` 做全角/汉字/格式断言（`expect`、`expectAbsent`、`ujshot check`、`op: "expect"`、`op: "ensure"` 均通用）：

```json
{ "op": "shot", "id": "03-currency", "expect": ["设置"], "expectAbsent": ["CNY", "USD"] }
{ "op": "shot", "id": "04-english", "expect": ["Settings"], "expectAbsent": ["re:[\\u4e00-\\u9fff]"] }
```

同一套断言也能离线跑在**任何已有截图**上（不起模拟器）：

```bash
ujshot check --image old-shot.png --expect 设置 --must-not CNY,USD
ujshot check --image en-shot.png --expect Settings --must-not 're:[\u4e00-\u9fff]'
# {"verdict":"unexpected-text","leaked":["CNY"],...}   退出码 1
```

改前/改后对比时特别好用：改前那张应该是 `unexpected-text`，改后应该是 `ok`。

---

## 代码里用

```python
from ujshot import config, flow, runner
from ujshot import device as dev

cfg = config.load(".")
fl = flow.load("flows/smoke.json")
axe = dev.which_axe()
udid = dev.resolve_device(cfg.device)
dev.ensure_booted(udid)

r = runner.Runner(axe, udid, fl, outdir="ujshot-out/manual",
                  bundle=cfg.bundle_id).run()
print(r.ok, len(r.shots), r.anomalies)
```

---

## 版本号

图册和评审板都会记录**这批截图是哪个版本拍的**。读的是模拟器上那份包的
`Info.plist`（`CFBundleShortVersionString` + `CFBundleVersion`），不是仓库里的配置——
因为「本机改了但没出包」时这两个数字不一样，证据必须写实际跑起来的那份。

```bash
ujshot run --flow smoke --open
# 输出：版本 0.1.0 (237)
```

- 图册顶部会显示；`steps.json` 的 `meta.version` 也有一份
- 灌评审板时自动写进 `<board>/versions.json`（`--board-as-after` 就记到 `after`，否则 `before`）
- 读不到 Info.plist 就留空并在图册标「未标版本」，**不猜**

单独补标 / 改标（比如从别处导入了一批旧图）：

```bash
ujshot board --set-version "0.1.0 (233)" --side before --into out/board
ujshot board --set-version "0.1.0 (236)" --side after --image old.png --into out/board
```

`versions.json` 是**旁挂文件**，和 `annotations.json` 分开：清空批注不会把版本信息一起抹掉。

```json
{
  "before": "0.1.0 (233)",
  "after": "0.1.0 (237)",
  "overrides": { "before": {}, "after": { "old.png": "0.1.0 (236)" } }
}
```

`overrides` 里放单张例外，整批标签不受影响。

## 评审板（内置）

图册是**只读**的。要人**在截图上框选批注、把问题回传**，用自带的评审板：
`ujshot-board`（等同 `ujshot board --serve`）。**一个服务托管所有板子**，板子挂在
`/b/<板名>/`，页头板名就是切换入口。

```bash
ujshot-board <board-dir>              # 起服务 / 把这块板登记到已在跑的服务
ujshot-board --list                   # 有哪些板
ujshot-board <board-dir> --port 8766  # 指定端口
```

板子内置 **`🗺 导图`**（`🏛 架构` / `🔀 路径` 双视图）：支持轮次差异对比、悬停缩略图预览与规划占位节点；若流程同目录或上层目录放置可选 `map.json`，`ujshot run --board-dir` 会自动同步到 `<board>/.meta/map-tree.json`（流程层级规范见 [`flows/README.md`](flows/README.md)）。

目录约定（任何遵守同样约定的板子也能接）：

```
<board-dir>/                  # 改前图
<board-dir>/after/            # 改后图（同名才能并排对比）
<board-dir>/after/<build>/    # 同一问题修了多轮：一轮一个目录
<board-dir>/annotations.json  # {"version":1,"annotations":[...]}
```

板子清单跟着项目走（`<仓库>/.ujshot/boards.json`，存相对路径）；端口和 bundle id
读项目自己的 `ujshot.toml`，工具里不写死任何项目。

```bash
ujshot run --flow smoke \
  --board-dir out/board --board-as-after \
  --board-baseline out/old-screens --serve
```

| 参数 | 作用 |
|---|---|
| `--board-dir` | 把截图灌进板子目录 |
| `--board-as-after` | 进 `after/`（改后图） |
| `--board-round` | 进 `after/<build>/`；默认取 App 的构建号，`none` 退回 `after/` 根目录 |
| `--board-force-all` | 强制拷贝全部截图（默认自动跳过画面未变化且无问题的界面） |
| `--board-baseline` | 改前图目录，按流程的 `beforeMap` 配对 |
| `--board-script` | 换用别的板子程序；不写就用内置的 |
| `--serve` | 起板子并打印地址 |

自动批注带 `source: "ujshot"`，**重跑只替换自己那批，不动人的批注**。

### 智能去重与「界面有更新」自动检测

在多轮 `--board-as-after` 模式下，`ujshot` 会将每张新截图与上一轮最新截图做像素对比（自动裁掉顶部 5.5% 的系统状态栏时间/电量区域）：

1. **未改动且无问题的界面自动跳过**：如果像素差异 `< 0.25%` 且该界面没有待处理/待验收的人工批注，**不再往 `after/<build>/` 重复拷贝相同截图**（需要强制全量存图时传 `--board-force-all`）。
2. **连带变动自动标为「↻ 界面有更新」**：如果某界面之前已点过「✓ 界面没问题」（或历史人工批注已全部「已通过」），但受公共组件或其他改动影响导致画面变化（像素差 `>= 0.25%`），`ujshot` 会保存新图并在评审板上自动将其标为 **「↻ 有更新」**（`screenChecks[key].status = "updated"`），点开时自动并排对照变动前后的两个 Build。

### 一个原始问题修了好几轮

第一轮修完人不满意、退回重做，第二轮不能把第一轮的截图覆盖掉，否则"上轮到底改成什么样"
永久丢失。所以改后图按构建号分轮放：

```
after/234/01-fab.png     ← 第一轮
after/235/01-fab.png     ← 第二轮（第一轮原样留着）
```

```
--board-round 234    # 显式指定
--board-round none   # 不分轮，仍放 after/ 根目录（老布局）
```

不给 `--board-round` 时用装着的 App 的 `CFBundleVersion`（如 `237`）作轮次名；
读不到就不分轮。版本标签同时写进 `versions.json` 的 `rounds`：`{"234": "0.1.0 (234)"}`。

每条批注可以带自己的轮次结论，一轮一套，互不覆盖：

```json
{"id": "U41", "image": "live-215844.png", "status": "fixed",
 "rounds": [{"build": "234", "status": "rejected", "rejectReason": "还在显示这个块"},
            {"build": "235", "status": "fixed"}]}
```

`status` 仍是这条批注的最新结论（顶部统计、列表筛选看它），`rounds` 只负责记历史。

反向读人标的（加 `--inspect` 自动反查 `.meta/` 中的 AX 树与 OCR，返回命中控件 `#identifier` / `AXLabel` / 同行相邻标签）：

```bash
ujshot board --read out/board --status rejected --inspect
# [{id, image, target, status, text, elementHint, inspection, screenshotPath, box:{x,y,w,h}}, ...]

# 直接把匹配批注（含定位线索与红框标注图）投递进正在运行的 Codex 会话
ujshot board --read out/board --status open,rejected --queue-codex <session-id>
```

`box` 是归一化坐标（0…1），拿来定位足够；在实时模拟器模式下**长按（480ms）或 Option+点击**画面会自动定格高清截图、抓 AX/OCR 元数据并直接弹出元素定位提示。派发给本地 Agent 时，`ujshot` 会把命中的 AX/OCR 定位线索与临时红框标注图一起写进提示词。

### 迁移/合并另一个板子

```bash
# 从磁盘（板子没在跑）
ujshot board --import old-board --into out/board

# 从正在跑的板子导入：带上浏览器里尚未保存的批注
ujshot board --import-url http://127.0.0.1:8765 --into out/board \
  --push http://127.0.0.1:8766
```

做的是：复制 `<源>/` 与 `<源>/after/**` 的全部图片（同名不覆盖，分轮目录原样保留），把人工批注并入
目标 `annotations.json`，`--push` 再让已打开的板子立刻刷新。

| 行为 | 说明 |
|---|---|
| 批注 id 冲突 | 两个板子都从 `U1` 起，同 id 但内容不同 → 重命名为 `U11@<源目录名>`；**不静默覆盖** |
| 同图同文案同坐标 | 视为重复，默认跳过（`--prefer src` 可改为用来源的） |
| 来源标记 | 每条导入补 `importedFrom: <源目录名>`，板子里看得到出处 |
| 图片 | 已存在就跳过，不覆盖目标板已经看过的图 |

`--import-url` 比 `--import` 更准：`/api/state` 返回的是页面当前内容，磁盘上的
`annotations.json` 只有已落盘的。

---

## 已知限制

- **只有 macOS。** 依赖 `xcrun simctl` 和 Vision，没法跨平台。
- **`type` 只支持 ASCII。** 中文/emoji 用 `clipboard` op（模拟器不装中文键盘）。
- **首次启动的系统授权弹窗**（麦克风、相册等）会影响首屏。`run` 启动后会尝试点
  「允许 / 使用App时允许」；新类型的弹窗需要自己加一句 `tap`。
- **编辑类断言不可行。** 这是截图工具，不是 XCUITest：它证明"屏幕上是什么"，
  不证明"数据库里写了什么"。数据正确性请用单测。
- **OCR 会认错字。** 断言文案要选稳定的短词（两三个字的名词），别断言整句；容错靠
  `check --expect` 一次给多个词。

---

## 专用无头模拟器与生命周期规则

为避免自动化走查抢占你正在使用的个人模拟器（或并发 Agent 任务互相撞车），`ujshot` 支持以 **无头专用模拟器** 模式运行：

```bash
# 使用专用无头模拟器（ujshot · <设备名>），跑完自动关机
ujshot run --flow smoke --isolated

# 跑完后保留开机（方便连续多轮调试）
ujshot run --flow smoke --isolated --keep-booted

# 查看模拟器列表（托管设备会带 [ujshot] 标记）
ujshot devices --all

# 关闭 / 彻底删除所有 ujshot 托管模拟器（绝不触碰个人模拟器）
ujshot devices --shutdown
ujshot devices --clean
```

四条核心生命周期规则：

1. **命名隔离**：所有由 `ujshot` 创建和管理的模拟器统一以 `ujshot · ` 为前缀（如 `ujshot · iPhone 18 Pro Max`）；`delete_device` 与 `devices --shutdown/--clean` 严格校验前缀，绝不操作任何个人模拟器。
2. **复用优先与自动同步构建**：`--isolated` 会优先复用同型号已存在的托管模拟器；若未传 `--app` 且托管设备尚未安装目标 App，或本地已有另一台已启动模拟器的构建号更新，会自动拷贝其 `.app` 并安装。
3. **单设备文件锁（Per-UDID Lock）**：每次 `ujshot run` 均会在 `~/.ujshot/locks/<udid>.lock` 上获取排他 `flock`（默认等待超时 600s），同一台模拟器上的并发任务自动排队，杜绝启动、安装、注入种子或截图冲突。
4. **无头启动与自动关机**：`--isolated` 仅通过 `xcrun simctl boot` / `bootstatus -b` 无头启动（不弹出 `Simulator.app` 窗口），执行结束后在 `finally` 中自动关机（传入 `--keep-booted` 时保留开机）。

## 为什么这样设计

来自 2026-11-20 一次真实的 48 屏走查，当时踩到的坑直接决定了现在的形状：

| 踩到的坑 | 现在的做法 |
|---|---|
| 一次性脚本，换人就重写 | 流程是 JSON，加场景只写数据 |
| `axe describe-ui` 偶发只返回根节点 | 每次查询都重试，且永远留 OCR 坐标兜底 |
| `axe screenshot` 返回过期帧 | 截图统一走 `xcrun simctl io screenshot` |
| 点了个控件没反应，图看着却"正常" | 相邻两屏像素差 < 0.5% 判 `no-visible-change` |
| 只看图不知道文案对不对 | OCR + `expect` / `expectAbsent` 机器判定 |
| OCR 挂了悄悄通过 | 单独一个 `ocr-unavailable` 判定，算失败 |
| 走查脚本把种子数据改花 | 危险标签默认跳过（`dangerous`） |
| 已知缺陷让流程整条卡死 | `ensure` op：断言 + 补点，穿过缺陷继续走 |

## 截图命名规范（`shot.id`）

评审板直接把 `shot.id` 作为文件名与图片标题，并按文件名绑定改前/改后对比与批注。为避免同一看板里中英文标题混杂：

- **统一三段格式**：`编号-页面-状态`（两位/三位编号 + 可选字母后缀，不含 `.png`），例如 `01-首页-默认态`、`07b-弹窗-记账转账`、`36-首页-浅色`。
- **禁止中英混排**：同一流程文件内混用中文 ID 与纯英文 ID 会被 `ujshot` 直接拦截报错。
- **项目级强制风格**：在项目根目录 `ujshot.toml` 的 `[board]` 下配置 `shot_id_style = "zh"`（或 `"en"`），运行 `ujshot run` / `--dry-run` 时会自动校验每条 `shot.id`：
  ```toml
  [board]
  port = 8766
  shot_id_style = "zh"
  ```

## 许可

MIT。见 [LICENSE](LICENSE)。

---

## AI Agent Skills（内置技能）

仓库自带面向 Claude Code / Codex / Gemini / OpenCode 等 Agent 的通用技能，位于 [`skills/`](skills/)（不含任何特定项目配置，可直接软链或复制到全局技能目录）：

- [`skills/ujshot/SKILL.md`](skills/ujshot/SKILL.md)：iOS 模拟器自动化走查、文案断言（`expect` / `expectAbsent`）、三段式截图命名规范与评审板灌图工作流。
- [`skills/ui-review-board/SKILL.md`](skills/ui-review-board/SKILL.md)：内置多版本评审板（`ujshot-board`）的人机闭环协议、暗色/亮色分槽、多轮对比、智能跳过未改动界面与「界面有更新」复核流程。

```bash
# 安装到全局 Agent 技能目录（示例）
ln -sfn "$(pwd)/skills/ujshot" ~/.agents/skills/ujshot
ln -sfn "$(pwd)/skills/ui-review-board" ~/.agents/skills/ui-review-board
```
