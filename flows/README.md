# 流程样例

`ujshot run --flow <名字>` 会先看当前目录，再看这里。所以流程文件名就是「流程名」。

两条现成的：

| 文件 | 用途 |
|---|---|
| `smoke.json` | 最小冒烟：Tab 能切、模块能进。换了新构建先跑这个 |
| `currency.json` | 文案断言样例：中文界面不该出现 ISO 代码 |

`currency.json` 演示 `expectAbsent`：断言中文界面里不出现 `CNY` / `USD` / `HKD`。
里面的 `tap` 目标（「币种」）是示例名字，换项目要改成自己的入口文案。

两条都是**模板**，不是给某个 App 定制的；跑之前先按自己的界面改 `expect` / `label`。

```json
{ "op": "shot", "id": "03-currency", "expect": ["设置"], "expectAbsent": ["CNY", "USD"] }
```

### 长图截取（`longshot`）

列表或设置页一屏截不完时，用 `longshot` 自动边滑边截并拼成一张长图（输出同样落在 `screens/<id>.png`，并复用 `shot` 的 `expect` / `expectAbsent` / AX 树 / OCR 规则，会在所有帧的 OCR 并集上做断言，截完后自动滑回顶部）：

```json
{
  "op": "longshot",
  "id": "04-settings-long",
  "title": "设置（长图）",
  "maxScrolls": 8,
  "scrollRatio": 0.6,
  "expect": ["隐私政策"],
  "expectAbsent": ["TODO"]
}
```

- `id`（必填）：输出文件名与步骤 ID，不能与其它 `shot` / `longshot` 重复
- `maxScrolls`（可选，默认 `8`）：最多向上滑屏次数；检测到画面不再变化即提前停止
- `scrollRatio`（可选，默认 `0.6`）：每次按屏高比例慢速上滑（`0 < scrollRatio <= 1.0`），避免惯性甩飞
- `wait`（可选，默认 `0.8`）/ `duration`（可选，默认 `1.8`）：每次滑动后等待秒数与单次慢滑时长
- 若未安装 `pillow`（`[diff]` 依赖），会输出提示并自动降级为单屏 `shot`

加新流程直接复制一个改，或者：

```bash
ujshot init --name my-flow
```

---

## 导图视图（Mind Map）与层级规范

`ujshot-board` 的 **`🗺 导图`** 会基于流程与截图自动构建页面树，适用于任意 iOS 项目，提供两种视图：

- **`🏛 架构`（信息架构）**：存在可选 `map.json` 时按手工声明的分组展示；未提供时自动按 Tab / 全局入口 / 主题聚类。
- **`🔀 路径`（跳转链路）**：严格按流程里的 `tap → shot` / `longshot` 链路推导页面父子关系。

### 让任意项目的流程自动长出干净层级

- **顶层 Tab**：在流程顶层设 `"startTab": "tab.home"`；切 Tab 时使用 `tab.*` 作为 `id`，或在 `tap` 步骤加 `"tab": true`。
- **全局悬浮入口**：使用 `global.*` / `floating.*` 作为 `id`，或在 `tap` 步骤加 `"global": true`。
- **关闭弹窗 / Sheet**：优先用 `{"op": "back"}`、标准关闭文案（`取消` / `完成` / `关闭`）、`*.done` / `*.cancel` / `*.close` id、`"dismiss": true`，或用纯坐标点击 `{"op": "tap", "x": ..., "y": ...}` 点空白处关闭。
- **自定义控件兜底固定父节点**：遇到非标准转场或无法靠点击推回上一层时，在任意 `shot` / `longshot` 步骤直接指定 `"parent": "<shot-id>"`。
- **AX 辅助自动识别**：归档的 `.ax.json` 旁路文件会自动辅助推断分段控件（Segmented Control / 横向子 Tab 栏）及 `AXUniqueId ↔ AXLabel` 别名映射，无需额外手写标注。

### 可选手工架构树（`map.json`）

把 `map.json` 放在流程文件同目录或上一级目录（如 `flows/map.json`），运行 `ujshot run --board-dir` 时会自动同步为 `<board>/.meta/map-tree.json`；屏幕节点的 `title` 与 `via` 未填写时会自动继承流程里的定义：

```json
{
  "children": [
    {
      "id": "tab:home",
      "kind": "tab",
      "title": "首页",
      "children": [
        { "id": "01-首页-默认态" },
        { "id": "cat:settings", "kind": "category", "title": "设置", "children": [
          { "id": "02-设置-主页" }
        ]}
      ]
    }
  ]
}
```
