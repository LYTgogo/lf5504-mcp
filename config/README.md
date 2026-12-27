# 配置示例说明

本目录只有**示例与模板**，不包含任何真实凭据、令牌或本机绝对路径。示例中的 `C:\path\to\...` 都是占位符，使用前必须替换为本机真实路径，并保留 JSON 中的双反斜杠（`\\`）。

- [mcp_config.example.json](mcp_config.example.json)：MCP 客户端配置示例（`mcpServers` 结构，适用于 DSH 及通用 stdio MCP 客户端）。
- [sine_plan.example.json](sine_plan.example.json)：1500 N ± 1000 N、1 Hz、100 周期正弦试验的参数模板（**不是** DynamicExpert 的 `.m_lcf` 方案文件）。

## mcp_config.example.json

通用的 `mcpServers` 结构，可直接合并到支持 stdio MCP 的客户端配置中（DSH 等；具体粘贴/导入位置以客户端文档为准）。字段含义：

| 字段 | 说明 |
|---|---|
| `command` | 启动 MCP 服务器的 Python 命令。建议改成 Python 3 解释器的完整路径（如 `C:\\path\\to\\Python\\python.exe`），避免客户端进程的 `PATH` 找不到 `python`。 |
| `args[0]` | `server\run_server.py` 的绝对路径（仓库内）。 |
| `env.LF5504_DOPE_DIR` | **可用的 DoPE 运行库目录**：含 `DoPE10Net.dll`、`DoPE10.dll`、`netstandard.dll`（以及 `DoDpx10.dll`、`ftd2xx.dll`、`packet.dll`、`wpcap.dll` 等原生依赖）的目录。构建期与运行期共用（`build.ps1` 用它做引用并复制运行期 DLL；MCP 服务器把它作为 `--dope-dir` 传给桥接）。真实模式下必填；mock 模式不需要真实 DoPE。原厂 DynamicExpert 包内的旧版 DLL 可能导致 `DoPE.CheckApi` 报 `VERSION`，请使用已验证可用的运行库工作副本。 |
| `env.LF5504_BRIDGE_EXE` | 构建产物 `DoPEBridge.exe` 的绝对路径。未设置时默认为 `<repo>/bridge/bin/DoPEBridge.exe`。 |
| `env.LF5504_WORKDIR` | 会话与日志输出目录（需可写）。未设置时默认为 `<repo>/runtime/sessions`。 |
| `env.LF5504_MCP_ENABLE_MOTION` | 严格等于 `"1"` 才启用动作类工具。示例固定为 `"0"`（安全默认：所有动作工具禁用）；**只有现场确认安全后**才改为 `"1"` 并重启 MCP 服务器/客户端。未设置、`"0"` 或其它值均按禁用处理。 |
| `env.LF5504_MOCK` | 严格等于 `"1"` 时使用内置 mock 桥接（无设备演示/测试）；真实试验保持 `"0"` 或删除该项。mock 不绕过运动开关与 `confirm`。 |

可选环境变量（示例未列出）：`LF5504_MCP_LOG` 可指定 MCP 服务器的日志文件路径；不设置则日志写到 stderr（也可设为相对路径，按仓库根目录解析）。

注意事项：

1. 该文件是 JSON，**不能写注释**；字段取值都必须是字符串（如 `"0"`，不是数字 `0`）。
2. `env` 中的相对路径（以及 `lf5504_analyze_sine` 的相对 `session_dir`）都按**仓库根目录** `lf5504-mcp/` 解析，而不是按进程当前目录；支持 `~` 与环境变量展开。示例用绝对路径占位符，建议实际配置也写绝对路径。
3. 真实试验时不要提交填好真实路径的配置文件或任何令牌到仓库。
4. 修改 `env` 后必须让 MCP 客户端重新启动 MCP 服务器（通常重启客户端即可）；确认工具列表出现 17 个 `lf5504_*` 工具。
5. 完整环境变量说明与配置步骤见仓库根目录的 [README.md](../README.md)。

## sine_plan.example.json

这是**正弦试验参数模板**，对应原厂界面的“1500 N 均值、1000 N 振幅、1 Hz、100 周期、PeakCtrl=ONE、斜坡 100 N/s”方案，以及建议的保护限位（POS ±1.0 mm、LOAD +3000/−200 N、`reaction=ACTION`）。

- 它**不是** DynamicExpert 的 `.m_lcf` 方案文件；本 MCP v0.1 不读取、不生成、不保存 `.m_lcf`，使用的是 DoPE `Move.DynCycles` 等价命令。
- 工具本身不会自动加载这个文件；请把其中的字段复制到对应的工具参数中（由客户端脚本读取文件的情况除外）。字段按工具分述如下：

| 字段 | 用于 | 说明 |
|---|---|---|
| `mean_n`: 1500、`amplitude_n`: 1000、`frequency_hz`: 1、`cycles`: 100、`peak_ctrl`: `"ONE"`、`ramp_nps`: 100 | `lf5504_plan_check` 与 `lf5504_start_sine` | 1500 N ± 1000 N（峰值 2500 N、谷值 500 N）、1 Hz、100 个完整周期、PeakCtrl=ONE、起始/结束斜坡 100 N/s。`hold_seconds` 未写在模板里，调用 `lf5504_start_sine` 时补 `"hold_seconds": 0`（默认 0）与 `"confirm": true`；`destination_n` 默认 0。 |
| `limits` 对象（`pos_upper_mm`: 1.0、`pos_lower_mm`: -1.0、`load_upper_n`: 3000、`load_lower_n`: -200、`reaction`: `"ACTION"`） | `lf5504_plan_check` 的嵌套参数；也对应 `lf5504_set_protect_limits` 的参数 | 预检时整体作为 `limits` 传入；实际下发保护限位时把这些字段作为 `lf5504_set_protect_limits` 的顶层参数（再加 `"confirm": true`）。`start_sine` 不接受 `limits` 字段，限位来自设备回读。 |
| 可选 `stiffness_n_per_mm`（N/mm） | `lf5504_plan_check` | 仅用于线性估算位移（`dS ≈ dF/k`）并给出警告，不替代实测；模板未包含，可按试样/夹具刚度临时添加。实际位移取决于试样与夹具刚度，请以实测为准。 |

- 直接用法示例：
  - 预检：把本文件整体作为 `lf5504_plan_check` 的参数（无需 `confirm`）。
  - 启动正弦：`{"mean_n": 1500, "amplitude_n": 1000, "frequency_hz": 1, "cycles": 100, "peak_ctrl": "ONE", "ramp_nps": 100, "hold_seconds": 0, "confirm": true}`（不要带 `limits` 字段）。
  - 设置保护限位：`{"pos_upper_mm": 1.0, "pos_lower_mm": -1.0, "load_upper_n": 3000, "load_lower_n": -200, "reaction": "ACTION", "confirm": true}`。
- 预检规则要点：LOAD 上限必须 `> max(0, mean+amp)+20 = 2520 N`（本模板 3000 N 满足）；下限必须 `< min(0, mean−amp)−10 = −10 N`（本模板 −200 N 满足）；POS/LOAD 均需跨 0；`reaction` 必须为 `ACTION`（`STATUS` 会被预检拒绝）。
- 本模板不包含任何形式的“运行许可”：实际执行前必须完成 README 中的现场确认（泵站 ON+HIGH、油压正常、试样与急停确认），并保持 `LF5504_MCP_ENABLE_MOTION` 的显式门禁与 `confirm: true` 约束。
- 与 [docs/DESIGN.md](../docs/DESIGN.md) 4.1 节一致的操作顺序：**回 0 N → 位移/载荷 Tare → 设置保护限位（ACTION）→ `start_sine`**。Tare 会平移保护限位软端，顺序不能颠倒。
