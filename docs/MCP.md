# Airport Canvas MCP

本地 stdio MCP server，提供 ACP 编辑和 APN 寻路能力。基于[官方 Python MCP SDK 2.3.0](https://github.com/modelcontextprotocol/python-sdk/tree/v2.3.0)。不启动 GUI，不监听网络端口。

## 安装与连接

使用仓库的 Python 3.12 环境：

```powershell
uv pip install --python .venv/Scripts/python.exe -r requirements-mcp.txt
.venv/Scripts/python.exe airport_canvas_mcp.py --print-config
```

第二条命令输出带绝对 Python 路径、脚本路径和 workspace 路径的完整 `mcpServers` JSON，合并到支持 stdio 的客户端配置即可。不要用终端里普通的 `python` 替换该绝对路径，除非对应环境已安装依赖。

生成的配置结构如下，路径以本机实际输出为准：

```json
{
  "mcpServers": {
    "airport-canvas": {
      "command": "E:/Airport-Canvas-kwkz/.venv/Scripts/python.exe",
      "args": ["-B", "E:/Airport-Canvas-kwkz/airport_canvas_mcp.py", "--workspace", "E:/Airport-Canvas-kwkz"],
      "env": {"PYTHONUTF8": "1"}
    }
  }
}
```

server 由客户端作为子进程启动。直接执行 `airport_canvas_mcp.py` 会等待 MCP 请求，这是正常的 stdio 行为；不要向该进程手工输入 CLI 命令。模型诊断写入 stderr，stdout 留给 MCP 协议。

`--workspace` 默认是仓库根目录。工具路径可以是绝对路径或相对于 workspace 的路径，解析后必须在 workspace 内；`..` 和指向外部的符号链接会被拒绝。需要操作其他项目时，在客户端启动参数中改为对应 workspace。workspace 是本服务的路径边界，不是操作系统 sandbox。

## 9 个工具

- `airport_schema`：查询 13 类 ACP 批量操作的 JSON Schema、标记模板、导出模式、workspace 和 APN 说明。
- `airport_list_files`：查找 ACP/APN 文件，支持目录、递归和分页；跳过 `.git`、`.venv`、`build`、`release` 等目录。
- `airport_new`：创建空 ACP 或 demo。
- `airport_inspect`：读取 ACP/APN 概要和对象；支持名称/类型过滤、分页及 `object_id` 完整字段。ACP 可额外读取计算路口。
- `airport_apply`：直接接收操作数组，调用与 CLI 相同的事务编辑入口，支持别名、另存、原地修改和 dry-run。
- `airport_audit`：返回完整审阅统计和分页问题列表，支持按状态过滤。
- `airport_export`：调用共享渲染器，导出 MAP/F5/F6/F7/F8，支持 PNG/SVG/GIF/PDF/PSD/PPTX。
- `airport_route`：按资产 ID 查询 ACP/APN 有向路径，返回距离、路径点和连接 ID。APN 还返回经过的线路 ID 和名称。
- `airport_export_topology`：从 ACP 生成 `.apn`，保留名称、标签锚点、中线和可用有向图，移除底图等绘图内容。

读操作有 MCP `readOnlyHint`，写操作标记为可能修改文件。调用失败返回标准 MCP `isError`，错误后 server 仍可继续使用；审阅发现 FAIL 等问题时，工具执行本身仍成功，问题保留在数据中。

## 典型调用

以下是 MCP 工具参数 JSON，不是终端命令。先发现文件和对象 ID：

```json
{"directory":"local-data/airport-ground-chart/v6","limit":100}
```

传给 `airport_list_files`。然后传给 `airport_inspect`：

```json
{"path":"local-data/airport-ground-chart/v6/airport-ground-chart-v6.ACP","kind":"RUNWAY"}
```

用查询得到的资产 ID 调用 `airport_apply`：

```json
{
  "path":"input.ACP",
  "output_path":"output.ACP",
  "operations":[{"op":"update_asset","id":"实际资产ID","props":{"width":23}}],
  "dry_run":false
}
```

原地修改使用 `in_place:true`。独立输出已存在时使用 `overwrite:true`。修改仍然要求明确的输出路径或 `in_place`；`dry_run:true` 可以只在内存中完整执行。输出目录需要预先存在，文件写入沿用 CLI 的临时文件和原子替换。

导出路网并查询路线：

```json
{"path":"input.ACP","output_path":"network.apn"}
```

传给 `airport_export_topology`。再传给 `airport_route`：

```json
{"path":"network.apn","start_asset":"起点资产ID","end_asset":"终点资产ID","require_permit":false}
```

`start_asset` 和 `end_asset` 使用 ID，避免同名线路（例如两个 L）发生歧义。与 ACP 路由一致，资产级查询从起点资产的第一个点前往终点资产的最后一个点。`require_permit:true` 对涉及跑道的连接额外检查许可和 stopbar 状态。

## APN 边界与分页

APN 是导出时运行情景下的路网快照，节点保留方向状态；零权重边是有效的拓扑接点。改变关闭状态、翼展、流向或几何后，编辑源 ACP 并重新导出 APN。MCP 不原地编辑 APN。

新导出的 APN 同时保留曲线连接的采样点，查询能返回完整路径几何；此前生成的 v6 APN 仍可读取。APN 中的名称和世界坐标标签锚点不依赖 F8 渲染器。

`airport_inspect`、`airport_list_files`、`airport_audit` 默认每页 100 项，最大 1000 项。返回 `pagination.total` 和 `pagination.has_more`，后续使用 `offset` 继续读取。审阅的 `summary` 始终为完整统计，`statuses` 只过滤分页问题。`object_id` 查询不分页。

导出工具返回文件路径、格式、尺寸和字节数，不把大图或底图直接塞进 MCP 响应。ACP 保存后不会自动刷新已经打开的桌面窗口。

## 验证

```powershell
.venv/Scripts/python.exe -B -m unittest discover -s tests -v
```

MCP 测试使用官方 `ClientSession` 和 `stdio_client` 启动真实 server 子进程，验证 initialize、tools/list、tools/call、结构化输出、中文路径、错误恢复、批次回滚、覆盖保护、路径边界、导出及 ACP/APN 寻路一致性。没有安装 MCP 可选依赖时，协议测试会跳过；ACP CLI 测试仍可运行。
