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
