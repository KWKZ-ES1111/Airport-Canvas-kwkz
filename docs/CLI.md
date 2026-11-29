# ACP Agent CLI

这个 CLI 直接调用 Airport Canvas 的场景模型、审阅器和共享导出器，不启动桌面窗口。当前是源码入口，不包含在 `AirportCanvas.exe` 的命令行参数中。

## 环境和入口

在仓库根目录创建 Python 3.12 环境并安装依赖：

```powershell
uv venv --python 3.12 .venv
uv pip install --python .venv/Scripts/python.exe -r requirements.txt
.venv/Scripts/python.exe airport_canvas_cli.py --help
```

也可以用已安装的 Python 3.12 执行 `-m venv .venv`，再用 `.venv/Scripts/python.exe -m pip install -r requirements.txt` 安装。

从其他工作目录调用时，使用 `airport_canvas_cli.py` 的绝对路径。所有输入输出路径相对于调用者的当前目录解析；响应里的路径为绝对路径。

## 命令

- `schema`：发现 13 类操作的 JSON Schema、11 类资产、连接角色、标记模板及退出码。
- `new -o FILE [--demo]`：创建空 ACP 或内置 demo。
- `inspect FILE [--id ID] [--kind KIND] [--name TEXT] [--junctions]`：查看概要、对象清单、对象完整数据和计算得到的路口。`--kind` 使用资产类型或 `MOVEMENT` / `GROUP`；`--id` 返回完整对象，不应用清单过滤。
- `apply FILE --operations OPS.json (-o COPY.ACP | --in-place | --dry-run)`：执行一个完整事务。
- `audit FILE [-o REPORT.json] [--fail-on STATUS]`：输出完整审阅报告，可选按问题状态设置退出码。`--fail-on` 可以重复。
- `export FILE -o OUTPUT [--mode MAP] [--format png]`：导出普通图、F5、F6、F7 或 F8。
- `route FILE --from ID --to ID [--require-permit]`：按当前情景查询有向路线，返回 `found` 和模型的路线数据。

全局 `--pretty` 放在子命令之前。各子命令的 `--help` 列出全部参数。

```powershell
.venv/Scripts/python.exe airport_canvas_cli.py schema
.venv/Scripts/python.exe airport_canvas_cli.py --pretty inspect src/airport_canvas/ZSQD.ACP --kind RUNWAY
.venv/Scripts/python.exe airport_canvas_cli.py audit src/airport_canvas/ZSQD.ACP --fail-on FAIL
.venv/Scripts/python.exe airport_canvas_cli.py export src/airport_canvas/ZSQD.ACP -o airport.png --width 1200
.venv/Scripts/python.exe airport_canvas_cli.py export src/airport_canvas/ZSQD.ACP -o chart.svg --mode F8
```

## 一个完整的 Agent 编辑流程

`docs/examples/agent-airport.json` 是可直接执行的操作批次：创建跑道、滑行道、出口连接和分组，并设置工程元数据。

```powershell
.venv/Scripts/python.exe airport_canvas_cli.py new -o blank.ACP
.venv/Scripts/python.exe airport_canvas_cli.py apply blank.ACP --operations docs/examples/agent-airport.json --dry-run
.venv/Scripts/python.exe airport_canvas_cli.py apply blank.ACP --operations docs/examples/agent-airport.json -o agent-airport.ACP
.venv/Scripts/python.exe airport_canvas_cli.py audit agent-airport.ACP -o review.json
.venv/Scripts/python.exe airport_canvas_cli.py export agent-airport.ACP -o agent-airport.png --labels
```

修改现有工程时，先用 `inspect` 取得真实 ID，再给 `apply` 提供操作数组：

```json
[
  {
    "op": "update_asset",
    "id": "从 inspect 取得的 ID",
    "name": "A 滑行道",
    "props": {"width": 23, "source_note": "Agent 调整"}
  }
]
```

`--operations -` 从 stdin 读取 UTF-8 JSON。Windows 下优先使用 JSON 文件，避免 shell 管道编码差异；Python subprocess 调用需设置 `encoding="utf-8"`。支持 UTF-8 BOM。

## 批量操作契约

输入是一个非空 JSON 数组。支持以下 `op`，字段定义以 `schema` 的 `batch_schema` 为准：

- `create_asset`、`update_asset`、`translate`、`delete`
- `connect`、`update_movement`、`configure_junction`
- `create_marking`、`split_asset`
- `create_group`、`reparent`
- `set_scenario`、`update_meta`

产生 ID 的操作可使用 `"as": "twy"` 定义别名。后续操作使用 `{"$ref":"twy"}` 引用它；引用可放在端口、父级或 `props` 的数组中。禁止重复别名和向前引用。别名只在当前批次有效，实际 ID 会在响应的 `aliases` 中返回。

坐标单位为米，+x 向东/右，+y 向北/上，属于工程本地坐标。连接端口的 `station` 是沿资产轴线的弧长，`direction` 为整数 `1` 或 `-1`。点状标记也需要两个点：定位点和方向参考点。

`update_asset.props` 和 `set_scenario.props` 合并顶层字段，保留未提供的字段。`update_meta.props` 合并 `meta` 的顶层键；提供一个嵌套对象时会替换该键的整个值，例如完整替换某个航图设置对象。资产属性种类很多，由现有模型校验；`schema` 不声称列举了所有可用属性。

CLI 拒绝未知操作、拼错的操作顶层字段、无效引用和不存在的目标 ID。所有操作处于同一个 `scene.transaction()` 内，结束时执行关联同步和结构校验，任一步失败整批回滚。事务中的派生同步在批次结束时执行；需要读取新生成路口再配置时，应分成两个批次，先保存，再 `inspect --junctions`。

`--dry-run` 完整执行模型事务，但不保存文件；新建对象的随机 ID 仅用于此次预演，正式执行会产生新的 ID。撤销/重做历史是进程内状态，不跨 CLI 调用持久化。

## 输出和退出码

除 `--help` 外，stdout 始终只有一个 UTF-8 JSON 响应，其他诊断输出到 stderr。

```json
{"ok": true, "command": "apply", "result": {"operations": [], "aliases": {}, "dry_run": false, "output": "绝对路径", "summary": {}}}
```

```json
{"ok": false, "error": {"type": "CliError", "message": "具体错误"}}
```

- `0`：命令成功。审阅发现问题默认仍返回 0。
- `1`：未预期的内部错误，stderr 包含 traceback。
- `2`：输入、文件、依赖或模型校验错误。
- `3`：审阅命中了 `--fail-on` 指定的状态；此时命令执行成功，`ok` 仍为 `true`，完整报告保留。

审阅保留 `NOT_CERTIFIED`、`FAIL`、`UNKNOWN`、`UNVERIFIED`、`REVIEW_REQUIRED` 等原始状态。成功读取、编辑或导出不代表设计已通过审阅。

## 文件和导出行为

编辑默认要求另存路径，只有 `apply --in-place` 可以覆盖输入 ACP。其他命令即使带 `--force`，也不能把报告或导出写到输入 ACP。独立输出已存在时，需要显式 `--force`。输出目录必须已存在。CLI 先在目标目录写临时文件，完成后替换目标；失败时保留原目标。

导出复用 GUI 的 `export14.export()`，支持 PNG、SVG、GIF、PDF、PSD、PPTX 和 MAP/F5/F6/F7/F8 五种模式。格式可从扩展名推断。常用参数包括 `--width`、`--dpi`、`--box XMIN YMIN XMAX YMAX`、`--transparent`、`--labels`、`--no-facilities`、`--protection`、`--scale-bar`。

F8 使用 ACP 保存的航图配置和排版，F7 的 GIF 支持动态灯光。PNG 等栅格导出沿用项目的 2400 万像素预算；GIF 还受原导出器的帧总量限制。SVG 不受栅格像素预算限制。SVG 文本引用字体，接收方仍需对应字体；它不内嵌字体文件。PDF / PSD / PPTX 使用现有分图层导出实现，不保证全矢量。

CLI 操作磁盘文件，不会同步刷新已经打开的桌面窗口。保存后需要在 GUI 重新打开工程。

### F8 滑行道标签位置

本 fork 支持将滑行道名称沿中线移动，而不改变道面或逻辑分段。通过 `update_meta` 保存完整的 `chart_f8` 配置，其中 `taxi_label_stations` 使用资产 ID、逻辑段 ID 和全路线长度比例（0～1）：

```json
{"taxi_label_stations": {"A-example": {"A-example": 0.25}}}
```

未分段路线的逻辑段 ID 就是资产 ID。已分段路线使用 `logical_segments18` 中的段 ID，比例限制在该段的 `lo`～`hi` 内；未指定时沿用段中点。此配置同时作用于本 fork 的 F8 GUI 和导出器；没有这项功能的旧版软件会忽略它。

## 验证

```powershell
.venv/Scripts/python.exe -B -m unittest discover -s tests -v
.venv/Scripts/python.exe -B src/airport_canvas/release_check.py
```

集成测试覆盖 UTF-8 文件名及 stdin、别名引用、创建/编辑/连接/拆分/分组/删除、路口配置、路线查询、失败回滚、dry-run、覆盖保护和退出码。使用 ZSQD 的 167 个资产、40 条连接验证编辑、保存重载、审阅，以及五种显示模式的 PNG / SVG 导出；另以小工程验证全部六种导出格式。

当前 ZSQD 示例的审阅包含 6 条 FAIL；测试将它作为既有示例状态核对。GUI 交互与接收软件中 PDF/PSD/PPTX 的实际显示不在这组无窗口测试范围内。
