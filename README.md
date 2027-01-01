# LF5504 MCP（v0.1）

把 LF5504 / DOLI EDCi50 电液伺服疲劳试验机的 DoPE 程控能力封装成 [MCP](https://modelcontextprotocol.io/) 服务器的**初始原型**，让 AI 客户端（DSH 或其它支持 stdio MCP 的客户端）通过标准工具调用完成“ON → 高压 → 回 0 → 清零 → 保护限位 → 正弦载荷 → 停止/回 0”的流程。

- 仓库：[LYTgogo/lf5504-mcp](https://github.com/LYTgogo/lf5504-mcp)（**公开仓库，开源**；采用 [MIT License](LICENSE)）
- 文档：[设计文档](docs/DESIGN.md) · [工具参考](docs/TOOLS.md) · [配置示例说明](config/README.md)
- 版本：`0.1.0`（v0.1 初始原型，接口与行为可能调整）

---

## ⚠️ 安全警告（请先读）

1. **本项目是 v0.1 初始原型，不是 DynamicExpert 原厂软件的替代品**，没有经过任何功能安全认证。所有运动/载荷操作必须在现场人员确认安全、实体急停可用、油泵/液压正常的条件下使用。软件提供的 `confirm`、保护限位与超限中止只是辅助措施，不能替代硬件急停与现场监护。
2. **默认禁用一切动作**：`LF5504_MCP_ENABLE_MOTION` 未设置时，只能做环境检查、方案预检、只读连接/状态/保护限位读取、100 Hz 采样与离线分析；`on/off`、高/低压、回零、Tare、设置保护限位、正弦、停止、安全关断、断开等动作类工具全部拒绝。把该变量设为 `1` 只是显式解除软件门禁，**不代表现场安全条件已经满足**。
3. **液压泵站（油泵）不在本 MCP 的控制范围内**：本机的液压泵站由独立的 **Siemens 7200 PLC（经 COM1 Modbus RTU）** 控制，MCP 只控制 EDC 控制器，**没有 `pump_on` / `pump_off` 工具**，也不会读取油压。要运行载荷测试，必须先在原配电脑的 DynamicExpert“液压泵站监控系统”（`FrmOilSource`）或现场泵站把泵站启动到 ON+HIGH，并确认**油压表有压力、无报警**。本机没有 COM1，无法从本机启动泵站。
4. **仅 EDC 高压位正常但无实际油压时，载荷不会响应**。本机在 2026-12-27 的 16:13、16:22、16:37、16:43 共 **4 次载荷调零失败**：ON/High 状态位均正常，但 `Move.Pos(LOAD, 50 N/s, 0)` 下发后实际载荷停在约 +310~320 N 不下降（位移约 −0.23 mm），约 18 s 后中止，未能进入清零、限位与正弦步骤；每次失败后自动 LOW→OFF→Dispose，无报警。**不要因为状态里 `high_pressure` 为 true 就认为实际油压已经建立。**
5. **真实设备验证尚未完成，运动/正弦的 MCP 路径更未在真实油压下端到端验证**：目前已完成 C# 桥接的构建与（待最终汇总的）mock 测试。桥接启动时 DoPE DLL 能加载、`DoPE.CheckApi` 通过，但本机“以太网”处于 **Disconnected**（网线已插回原配电脑），`new Edc(...)` 报 `Cannot open EDC by FunctionId`，因此**桥接版连真实设备的只读连接/状态/限位读取/采样都尚未完成**（待网线回到本机后补做）。本机 2026-12-27 的 4 次运动尝试（16:13 / 16:22 / 16:37 / 16:43）均因泵站无实际油压停在载荷调零；此前 15:42–15:56 的探针（**不是**本 MCP 桥接）在油压正常时曾完成 ON/HIGH 与位移/载荷回零。详见[验证状态](#验证状态)。在网线回到本机、油压恢复并完成真机验收前，不要用它做正式试验。
6. **单一 DoPE 会话**：桥接进程是唯一持有 DoPE 会话的进程。不要同时运行 DynamicExpert 与桥接；不要多个客户端共用同一个桥接；同一时间只允许一个正弦会话。
7. 启用前逐项确认：现场人员同意并到场、试样与夹具安装正确、运动范围内无人员与障碍物、实体急停可用、保护限位设置正确且为 `ACTION`、油压已确认。对“位置回零”要格外谨慎：本机试样已装时，除非现场确认，不要做位置方向运动。

---

## 1. 项目是什么

`lf5504-mcp` 把之前用探测程序验证过的 LF5504 / DoPE 能力（连接与状态读取、ON/OFF、高/低压、回零、Tare 清零、保护限位、`Move.DynCycles` 正弦、停止与安全关断）封装为本地 MCP 服务器：

- **Python MCP Server**（Python 3.10+，只依赖标准库）：实现 MCP `initialize` / `tools/list` / `tools/call`，提供 17 个 `lf5504_*` 工具，负责安全门禁、环境检查、方案参数校验、状态协调与调用分析脚本；本身不加载 DoPE。
- **C# DoPEBridge.exe**（x86，.NET Framework 4.x）：唯一持有 DoPE 会话的进程，负责连接/初始化、状态读取、ON/OFF、高低压、回零、Tare、保护限位、异步正弦（`Move.DynCycles`）、停止、安全 LOW/OFF 与 100 Hz 记录。
- **DoPE DLL**（`DoPE10Net.dll` / `DoPE10.dll` 等）：DOLI 专有文件，**不随仓库分发**，构建/运行时用 `LF5504_DOPE_DIR` 指向本机已验证可用的 DoPE 运行库目录。

### v0.1 能做什么

- **环境检查**：检查 DoPE DLL 目录、桥接 exe、Python、串口与运动开关状态。
- **方案预检**：校验正弦方案参数与保护限位是否矛盾（含可选的刚度/位移估算）；不连接设备。
- **只读监视**：启动桥接并连接、初始化 DoPE（**不使能**）；读取状态快照与保护限位；100 Hz 采样 N 秒写 CSV 并返回统计（1~60 s，正弦运行中拒绝）。
- **动作操作**（需 `LF5504_MCP_ENABLE_MOTION=1` 且 `confirm: true`）：ON/OFF、高压/低压、载荷回 0 N 或位置回 0 mm、位移/载荷 Tare 清零、写入保护限位并回读校验。
- **正弦载荷**：异步启动 `Move.DynCycles` 正弦（含保护性 `guard` 监测与 100 Hz 记录）；轮询会话状态；运行中停止；安全关断；正弦结束后按参数回 0 N 并 LOW→OFF。
- **会话分析**：调用 `analysis/analyze_sine.py` 生成曲线图与摘要（需要额外的 numpy + Pillow）。
- **mock 演示/测试**：`LF5504_MOCK=1` 时使用内置 mock 桥接，不连接真实设备。

### v0.1 不能做什么

- **不能启停液压泵站、不能控制油泵、不能读取实际油压**；泵站是独立的 Siemens 7200 PLC / COM1 链路，没有 `pump_on` 工具。
- **不能替代 DynamicExpert**：不包含 DoPE DLL、DynamicExpert 手册或任何 DOLI 专有文件；不负责授权、驱动安装或 Npcap 安装。
- **不使用也不生成原厂 `.m_lcf` 方案文件**，不使用原厂 UI 的“方案管理/运行”按钮；本版本用 DoPE `Move.DynCycles` 等价命令下发参数，参数与日志记录在会话目录中。
- **不支持多控制器/多轴**：仅 LF5504（SN 5104，FunctionId 1）与已配置的 `SENSOR_S`（位移）/ `SENSOR_F`（载荷）。
- **未在真实油压下验证运动/正弦的 MCP 路径**（见安全警告 4、5）。
- 没有图形界面；不做用户权限/审计；不判断试验标准符合性、不做试样寿命评定。
- MCP 的轮询不是实时保护：正弦期间的保护依赖控制器自身限位与桥接监测，**不要用 MCP 轮询代替硬件保护与现场监护**。

---

## 2. 硬件与软件前提

### 硬件 / 现场

- Windows 电脑，通过有线网卡连接 LF5504 控制器（DOLI EDCi50，SN 5104，FunctionId 1）；链路需满足本机已验证的 DoPE 环境（网卡/MAC 配置、Npcap 的 WinPcap API 兼容模式等，详见[故障排查](#故障排查)）。
- LF5504 试验机、已正确安装的试样与夹具、可用的实体急停、现场监护人员。
- 液压泵站（独立 Siemens 7200 PLC，COM1 Modbus RTU）需由现场或原配电脑另行启动到 **ON+HIGH**，并确认油压正常。MCP 不控制泵站。

### 软件

- **Python 3.10 或更高版本**（MCP 服务器只使用标准库，无需安装第三方包；`LF5504_MCP_ENABLE_MOTION` 未设置即可运行只读工具）。分析脚本另需 numpy + Pillow。
- **.NET Framework 4.x**（构建与运行 x86 的 `DoPEBridge.exe`）。
- **本机已安装且可用的 DynamicExpert / DoPE 运行库**：`LF5504_DOPE_DIR` 指向的目录需包含 `DoPE10Net.dll`、`DoPE10.dll`、`netstandard.dll` 以及该环境运行时需要的原生依赖（如 `DoDpx10.dll`、`ftd2xx.dll`、`packet.dll`、`wpcap.dll` 等）。**注意**：本机实测原厂 DynamicExpert 包内的旧版 `DoPE10.dll` 与 `DoPE.CheckApi("10.23")` 不匹配（返回 `VERSION`），必须使用已验证可用的 DoPE 运行库工作副本（本机用的是 `lf5504/dope_link` 下的运行库）。**这些 DLL 与 DynamicExpert 手册均不在仓库内，也不得提交到 git。**
- Npcap（WinPcap API 兼容模式）以及正确的控制器网卡/MAC 链路配置（本机此前已用探测程序验证过 DoPE 通信，本仓库不负责安装这些组件）。
- MCP 客户端：DSH 或任意支持 stdio MCP 服务器的客户端。
- 可选：`numpy`、`Pillow`（仅 `lf5504_analyze_sine` 需要）。

---

## 3. 架构

```
AI / MCP Client（DSH 等）
    │  MCP over stdio（JSON-RPC 2.0，按行分隔）
    ▼
Python MCP Server（server/run_server.py，零第三方依赖）
    │  bridge 协议：stdin/stdout 按行 JSON
    ▼
C# DoPEBridge.exe（x86，.NET Framework 4.x，唯一持有 DoPE 会话）
    │  DoPE10Net.dll / DoPE10.dll（DOLI 专有，不在仓库内）
    ▼
LF5504 / DOLI EDCi50 控制器
    （液压泵站由独立 Siemens 7200 PLC / COM1 控制，不在此链路内）
```

- Python 服务器通过子进程启动桥接（`--allow-motion` 只在运动开关启用时传入），把工具调用转换为 bridge 命令；桥接启动时连接并 `Setup.Initialize()`，之后以 100 Hz 记录数据，标准输出只输出协议 JSON 行，诊断日志写到 stderr。
- 运行期产物（会话、日志、采样 CSV、正弦会话目录）默认写在 `<repo>/runtime/sessions`（可用 `LF5504_WORKDIR` 覆盖）。

---

## 4. 目录与文件结构

```
lf5504-mcp/
  README.md                     本文件
  LICENSE                       MIT 许可证
  .gitignore                    排除 bridge/bin/、*.dll、*.exe、runtime/ 等（专有 DLL 不提交）
  docs/
    DESIGN.md                   设计与协议（工具面第 4 节；桥接协议第 3 节）
    TOOLS.md                    完整工具参考（17 个工具）
  bridge/
    DoPEBridge.cs               桥接主体（连接、状态、ON/OFF、高低压、回零、Tare、保护限位、capture、停止/关断）
    SineWorker.cs               正弦后台线程（DynCycles、100 Hz 记录、guard、回 0、保持）
    MiniJson.cs                 JSON 序列化
    build.ps1                   构建脚本（csc x86；生成 bridge/bin/DoPEBridge.exe 并复制运行期 DLL）
    bin/                        （gitignored）DoPEBridge.exe 与运行期 DoPE DLL（不提交）
  server/
    run_server.py               MCP 服务器入口（stdio；Python 3.10+，仅标准库）
    lf5504_mcp/
      __init__.py               包版本
      config.py                 环境变量、路径解析、日志
      errors.py                 ToolError / BridgeError
      jsonutil.py               JSON 安全转换
      env_check.py              lf5504_environment 实现（纯只读）
      plan_check.py             lf5504_plan_check 实现（纯计算）
      bridge_client.py          真实桥接子进程客户端
      mock_bridge.py            LF5504_MOCK=1 的内置模拟桥接
      tools.py                  17 个工具定义、门禁与处理器
      mcp_server.py             MCP JSON-RPC/stdio 主循环
    tests/                      协议/工具/门禁自动化测试（mock，不连接真实设备；见“验证记录”）
  analysis/
    analyze_sine.py             正弦会话分析脚本（numpy + Pillow）
    requirements.txt            可选分析依赖（numpy、Pillow）
  config/
    mcp_config.example.json     MCP 客户端配置示例（mcpServers 结构）
    sine_plan.example.json      1500±1000 N 正弦方案参数模板（可直接传给 plan_check）
    README.md                   配置示例说明
  runtime/                      （gitignored）会话、日志、采样 CSV、正弦会话目录
```

> 说明：`bridge/bin/`（含构建产物与复制来的 DoPE 运行期 DLL）和 `runtime/` 不纳入版本控制；`.gitignore` 还排除了 `*.dll`、`*.exe`、`*.csv`、`*.jsonl`、`*.png`、`*.log`、`__pycache__/` 等。请勿把本机真实配置、DLL 或令牌提交到仓库。

---

## 5. 环境变量

| 变量 | 含义 | 默认 |
|---|---|---|
| `LF5504_DOPE_DIR` | **可用的 DoPE 运行库目录**（含 `DoPE10Net.dll` / `DoPE10.dll` / `netstandard.dll` 等）：构建期（`build.ps1` 的引用与运行期 DLL 复制来源）与运行期（桥接 `--dope-dir`）共用 | 真实模式必填 |
| `LF5504_BRIDGE_EXE` | `DoPEBridge.exe` 路径 | `<repo>/bridge/bin/DoPEBridge.exe` |
| `LF5504_WORKDIR` | 会话/日志目录 | `<repo>/runtime/sessions` |
| `LF5504_MCP_ENABLE_MOTION` | 设为 `1` 才启用动作类工具 | 未设置（禁用） |
| `LF5504_MOCK` | 设为 `1` 时使用内置 mock 桥接（演示/测试，不连接真实设备） | 未设置（真实桥接） |
| `LF5504_MCP_LOG` | 可选的 MCP 服务器日志文件 | 未设置（写到 stderr） |

补充说明：

- `LF5504_MCP_ENABLE_MOTION` 只有显式设为 `1` 才启用运动动作；未设置、设为 `0` 或其它值都按禁用处理。修改环境变量后需要重启 MCP 服务器（通常重启 MCP 客户端即可让其重新拉起）。
- `LF5504_MOCK=1` 仅用于无设备的演示和自动化测试；真实试验请勿开启。mock 模式下的动作工具是否仍受运动开关与 `confirm` 约束，见 [TOOLS.md 的通用约定](docs/TOOLS.md#通用约定)。
- 未设置 `LF5504_BRIDGE_EXE` / `LF5504_WORKDIR` 时默认值相对于仓库根目录解析（`<repo>/bridge/bin/DoPEBridge.exe`、`<repo>/runtime/sessions`），因此移动仓库目录后无需改默认值；环境变量中的相对路径也按**仓库根目录**解析（不是按进程当前目录），并支持 `~` 与环境变量展开。建议在 MCP 客户端配置中直接写绝对路径。
- `LF5504_WORKDIR` 对应的目录需要可写（不存在时会在首次启动桥接/采样时自动创建）。真实模式下 `LF5504_DOPE_DIR` 必须指向已安装的 DynamicExpert/DoPE 目录（`lf5504_environment` 会检查其中的 `DoPE10Net.dll`、`DoPE10.dll`、`netstandard.dll`）。

---

## 6. 安装与构建

### 6.1 获取代码

仓库已开源（MIT License），可直接克隆：

```powershell
git clone https://github.com/LYTgogo/lf5504-mcp.git
cd lf5504-mcp
```

不要把任何 token、密码或凭据写进仓库、脚本或配置文件。

### 6.2 构建 C# 桥接（DoPEBridge.exe）

前提：Windows + .NET Framework 4.x（x86 目标，32 位进程），以及**可用的 DoPE 运行库目录**（`LF5504_DOPE_DIR`）中的 `DoPE10Net.dll`、`netstandard.dll`（构建时作为引用）与 `DoPE10.dll`（运行时）。在仓库根目录执行：

```powershell
# 方式一：先设置 DoPE 运行库目录环境变量（推荐，与 MCP 配置共用同一个值）
$env:LF5504_DOPE_DIR = 'C:\path\to\dope-runtime'
powershell -ExecutionPolicy Bypass -File bridge\build.ps1

# 方式二：通过参数显式指定，并可选指定输出目录
powershell -ExecutionPolicy Bypass -File bridge\build.ps1 -DopeDir 'C:\path\to\dope-runtime'
# 可选：-OutDir 'D:\somewhere\bin'（默认 bridge\bin）
```

构建脚本调用 .NET Framework 自带的 `csc.exe`（`-platform:x86`），编译 `bridge\DoPEBridge.cs`、`bridge\SineWorker.cs`、`bridge\MiniJson.cs`，引用 `DoPE10Net.dll`、`netstandard.dll` 和框架的 `System.Web.Extensions.dll`，产物为 `bridge\bin\DoPEBridge.exe`。**构建脚本还会把 `$DopeDir` 下的运行期 DLL（`DoPE10Net.dll`、`DoPE10.dll`、`netstandard.dll`、`DoDpx10.dll`、`wpcap.dll`、`packet.dll`、`ftd2xx.dll`，存在才复制）复制到输出目录 `bridge\bin\`**，供 `DoPEBridge.exe` 运行时从自身目录加载；因此运行期 `--dope-dir` 是可选的（MCP 服务器仍会把 `LF5504_DOPE_DIR` 作为 `--dope-dir` 传给桥接）。**这些 DLL 是 DOLI 专有文件，不会进入 git（`.gitignore` 已排除 `bridge/bin/`、`*.dll`、`*.exe` 与 `runtime/`），绝不要手动提交。** 未设置 `LF5504_MCP_ENABLE_MOTION` 也能正常构建，构建动作本身不会让任何设备运动。如果构建失败，见[故障排查](#故障排查)。

> 本机 2026-12-27 的构建命令为 `bridge/build.ps1 -DopeDir <可用的 DoPE 运行库工作目录>`（`csc x86` 编译成功）。DoPE DLL 版本需先确认：原厂 DynamicExpert 包内的旧版 `DoPE10.dll` 会让 `DoPE.CheckApi("10.23")` 返回 `VERSION`；换用已验证可用的工作副本后 `CheckApi` 才通过。

### 6.3 准备 Python 环境

- 安装 **Python 3.10 或更高版本**（Windows 官方安装包即可；开发/测试使用 3.13）；MCP 服务器**不需要** `pip install` 任何包。
- 可选：如需 `lf5504_analyze_sine` 出图与摘要，安装分析依赖（与运行 MCP 服务器的同一个 Python）：

```powershell
python -m pip install numpy Pillow
# 或使用仓库内的依赖清单：python -m pip install -r analysis\requirements.txt
```

### 6.4 配置并自检

1. 复制 `config\mcp_config.example.json`，替换占位符路径并合并到 MCP 客户端的 `mcpServers` 配置中（见下一节）。
2. 重启 MCP 客户端，确认工具列表出现 17 个 `lf5504_*` 工具。
3. 先保持 `LF5504_MCP_ENABLE_MOTION` 为 `0`/未设置，调用 `lf5504_environment` 检查 DoPE 目录、桥接 exe、串口与运动开关；如需验证真实设备只读连接（不使能、无任何运动），在**网线已连接到本机以太网且控制器就绪**时再调用 `lf5504_connect`、`lf5504_status`、`lf5504_get_protect_limits`、`lf5504_capture`。本机目前网线不在位，这一步尚未完成。
4. 无设备时可设置 `LF5504_MOCK=1` 做演示/自测（mock 不访问真实设备，也不绕过运动开关与 `confirm`）。服务器是 stdio MCP 服务，由 MCP 客户端按上一节方式拉起；也可以直接运行自动化 mock 测试（不连接真实设备，仅需 Python 标准库）：

```powershell
# 在仓库根目录 lf5504-mcp 下执行
python -m unittest discover -s server\tests -v
```

   测试的最终结果以主代理汇总为准（见[验证记录](#验证记录)）。

> 构建/测试的具体输出与最近一次验证结果见[验证状态](#验证状态) 与[验证记录](#验证记录)。

---

## 7. MCP 客户端配置（Windows 示例）

示例文件：[config/mcp_config.example.json](config/mcp_config.example.json)（说明见 [config/README.md](config/README.md)）。它使用通用的 `mcpServers` 结构，DSH 与其它支持 stdio MCP 的客户端均可使用（具体粘贴/导入位置以客户端文档为准）。

```json
{
  "mcpServers": {
    "lf5504": {
      "command": "python",
      "args": ["C:\\path\\to\\lf5504-mcp\\server\\run_server.py"],
      "env": {
        "LF5504_DOPE_DIR": "C:\\path\\to\\DynamicExpert",
        "LF5504_BRIDGE_EXE": "C:\\path\\to\\lf5504-mcp\\bridge\\bin\\DoPEBridge.exe",
        "LF5504_WORKDIR": "C:\\path\\to\\lf5504-mcp\\runtime\\sessions",
        "LF5504_MCP_ENABLE_MOTION": "0",
        "LF5504_MOCK": "0"
      }
    }
  }
}
```

要点：

- 把 `C:\path\to\...` 占位符替换为本机真实路径，并保留 JSON 中的双反斜杠（`\\`）。示例里**没有**写死任何本机绝对路径。
- `command` 建议写本机 Python 可执行文件的完整路径（如 `C:\\path\\to\\Python\\python.exe`），避免客户端进程的 `PATH` 找不到 `python`。
- `args` 指向 `server\run_server.py`。
- `env` 中的 `LF5504_MCP_ENABLE_MOTION`：示例固定为 `"0"`（安全默认，全部动作工具禁用）。**只有现场确认安全后**才改为 `"1"`，然后重启 MCP 服务器/客户端；未设置等效禁用。
- `LF5504_MOCK`：真实试验保持 `"0"`；无设备演示/联调时改为 `"1"`。
- `LF5504_DOPE_DIR` 在真实模式下必填；mock 模式不需要真实 DoPE。
- 可选变量 `LF5504_MCP_LOG` 可写入日志文件路径；不设置则日志写到 stderr。
- 修改配置后需要让客户端重新加载/重启 MCP 服务器；确认工具列表为 17 个 `lf5504_*` 工具。

---

## 8. 标准操作流程（推荐）

> 本流程与 [DESIGN.md](docs/DESIGN.md) 第 4.1 节一致。**执行前必须先完成现场确认并启动液压泵站到 ON+HIGH、确认油压正常**；MCP 只负责 EDC 侧。下文中“运动开关已启用”指启动 MCP 服务器时 `LF5504_MCP_ENABLE_MOTION=1`。

| 步骤 | 工具调用 | 说明 |
|---|---|---|
| 0 | （现场） | 泵站 ON+HIGH 且油压正常；试样已装；急停可用；现场人员确认；以 `LF5504_MCP_ENABLE_MOTION=1` 启动 MCP 服务器 |
| 1 | `lf5504_environment {}` | 检查 DoPE DLL、桥接 exe、串口、运动开关 |
| 2 | `lf5504_plan_check {"mean_n":1500,"amplitude_n":1000,"frequency_hz":1,"cycles":100,"peak_ctrl":"ONE","ramp_nps":100,"limits":{"pos_upper_mm":1.0,"pos_lower_mm":-1.0,"load_upper_n":3000,"load_lower_n":-200,"reaction":"ACTION"}}` | 校验正弦方案参数与保护限位是否矛盾（1500±1000 N、1 Hz、100 周期、峰值 2500 N；限位 POS ±1.0 mm、LOAD +3000/−200 N；不连接设备） |
| 3 | `lf5504_power {"action":"on","confirm":true}` | 控制器 ON（`Move.On`，确认 `CtrlState1 READY`、`DRIVE_ENABLE` 输出） |
| 4 | `lf5504_pressure {"mode":"high","confirm":true}` | 低压→高压（`IOHighPressureSet(true)`，确认 `CtrlState2 HIGH_PRESSURE`） |
| 5 | `lf5504_move_zero {"target":"load","speed":50,"confirm":true}` | 以 50 N/s 把实际载荷回 0 N，并进入载荷控制（LOAD） |
| 6 | `lf5504_tare {"sensor":"pos","enable":true,"confirm":true}` 然后 `lf5504_tare {"sensor":"load","enable":true,"confirm":true}` | 位移清零、载荷调零（等价于原厂“清零”面板勾选位移/载荷；`both` 也按先位移后载荷执行） |
| 7 | `lf5504_set_protect_limits {"pos_upper_mm":1.0,"pos_lower_mm":-1.0,"load_upper_n":3000,"load_lower_n":-200,"reaction":"ACTION","confirm":true}` | 写入保护限位并回读验证；`reaction` 必须为 `ACTION`（对应原厂保护限位右侧方框 `Sft`） |
| 8 | `lf5504_start_sine {"mean_n":1500,"amplitude_n":1000,"frequency_hz":1,"cycles":100,"peak_ctrl":"ONE","ramp_nps":100,"hold_seconds":0,"confirm":true}` | 异步启动正弦载荷（`Move.DynCycles` 等价命令）；返回 `session_id` / `session_dir` |
| 9 | 轮询 `lf5504_sine_status {}` / `lf5504_status {}`；必要时 `lf5504_stop_motion {}` | 观察状态、周期数、F/S；`hold_seconds=0` 时正常完成后自动回 0 N 并 LOW→OFF；`hold_seconds>0` 时保持指定秒数后 LOW→OFF |
| 10 | `lf5504_analyze_sine {"session_dir":"<第 8 步返回的 session_dir>"}` | 生成曲线图与摘要（需要 numpy + Pillow） |
| 11 | `lf5504_disconnect {"confirm":true}` | 安全关断并结束桥接进程 |

> `lf5504_connect` 不在上述 11 步里：需要连接的工具会在首次使用时自动启动桥接并连接（`lf5504_status` 也会自动连接）；需要显式预连接时可单独调用。

### 8.1 与原厂 DynamicExpert 界面的对应关系

| 原厂界面操作 | 本 MCP 等价操作 | 说明 |
|---|---|---|
| 控制器 OFF→ON | `lf5504_power {"action":"on"}` | `Move.On()`，确认 `CtrlState1 READY`、`DRIVE_ENABLE` 输出 |
| 低压→高压 | `lf5504_pressure {"mode":"high"}` | `IOHighPressureSet(true)`，确认 `CtrlState2 HIGH_PRESSURE`；只检查 EDC 高压位，不保证实际油压 |
| **位移归零、载荷调零（右上角方框）** | `lf5504_tare {"sensor":"pos"|"load"|"both","enable":true}` | 等价于 `[V]` → 清零面板勾选位移/载荷（`Tare(SENSOR_S,true)` / `Tare(SENSOR_F,true)`）；`both` 先位移后载荷；`enable:false` 取消清零 |
| **保护限位右侧方框** | `lf5504_set_protect_limits {…,"reaction":"ACTION"}` | 对应 `Ctrl.Sft(..., ACTION)`（原厂“保护限位”页发送/生效方框）。`ACTION` 表示超限触发保护动作；`STATUS` 仅状态显示，不满足 `start_sine` 的前置条件 |
| 方案管理/编辑/保存、点击“运行” | `lf5504_start_sine {…}` | **本版本不使用原厂 `.m_lcf` 方案文件，也不点击原厂 UI 运行按钮**；直接用 DoPE `Move.DynCycles(SINE, LOAD, …)` 等价命令下发，参数记录在 `sine_meta.json` |
| 运行中停止 | `lf5504_stop_motion {}` | 正弦中置停止标志，桥接执行 `Move.SHalt`（失败回退 `Move.Halt(CTRL.LOAD)`），保留 ON+高压，状态 `stopped_holding`；无正弦时直接停止当前运动 |
| 停止后回 0、关断、取件 | `lf5504_move_zero {"target":"load"}` → `lf5504_safe_shutdown {"confirm":true}` → `lf5504_disconnect {"confirm":true}` | 确认载荷回 0、设备 OFF 后，由人工取下试样 |
| 看力/位移曲线、峰谷值 | `lf5504_analyze_sine {"session_dir":…}` | 对正弦会话数据出图与摘要（numpy + Pillow） |

### 8.2 顺序与前置条件要点

- **顺序不能颠倒**：实际载荷先回 0 N（步骤 5）→ Tare 清零（步骤 6）→ 设置保护限位（步骤 7）→ 启动正弦（步骤 8）。**Tare 会平移保护限位的软端数值**（已在空闲测试中验证），若先设保护限位再 Tare，限位数值会被平移，覆盖范围会偏离预期。
- **位置回零**（`lf5504_move_zero {"target":"position"}`）一般用于装样前；本机当前试样已装，不建议在装样状态下再做位置移动，除非现场确认。
- `lf5504_start_sine` 的前置条件与参数范围：驱动 ON；高压位存在；`ActiveCtrl == 2`（载荷控制）；`|F| ≤ 20 N`；保护限位回读存在且 POS、LOAD 的 `reaction` 均为 `ACTION`；当前 F/S 严格在限位内；`load_upper > max(0, mean+amp)+20`、`load_lower < min(0, mean−amp)−10`（严格不等式，MCP 预检、mock 与真实桥接一致）、`destination_n` 距上下限至少 5 N；POS 上下限跨 0 且在 ±75 mm 内、LOAD 在 ±55000 N 内。参数范围：振幅 > 0，`0 < frequency_hz ≤ 5`，`1 ≤ cycles ≤ 2000`（整数），`0 < ramp_nps ≤ 500`，`0 ≤ hold_seconds ≤ 3600`，`|mean|+amp ≤ 50000`，`guard_n > |mean|+amp+20` 且 `<= 60000`（缺省为 `max(|mean|+2.2*amp+100, 3200)`；若该公式值 > 60000，必须显式传入合法的 `guard_n`）；`peak_ctrl` 省略时默认 `"ONE"`（建议显式给出）。MCP 层先做参数范围校验（失败 `INVALID_ARGUMENT`，不启动桥接），桥接再校验设备状态/限位（失败保留 `PRECONDITION` / `BAD_REQUEST` / `BUSY`）。
- 正弦运行期间（`active=true`）只接受 `stop_motion`、`safe_shutdown`、`status`、`get_protect_limits`（返回启动时缓存限位）、`sine_status`（以及桥接层 `ping`）；`environment`/`plan_check`/`analyze_sine` 不接触桥接仍可用；其余工具返回 `BUSY` 错误。
- `lf5504_sine_status` 的返回字段（`state`、`active`、`target_cycles`、`cycles_observed`、`files` 等）直接位于 `structuredContent` 顶层；尚无会话时 `state="idle"`。终态：正常完成为 `sine_complete`（回 0 N 后已 LOW→OFF），保持中为 `sine_holding`，`stop_motion` 后为 `stopped_holding`（保留 ON+高压、不自动回 0；之后即使 `safe_shutdown` 该 `state` 仍保持 `stopped_holding`），运行中 `safe_shutdown` 为 `shutdown`，保护触发为 `guard_aborted`，异常为 `error`。`status` 快照里的 `sine` 字段为同一摘要（无会话时为 `null`）。
- `stop_motion` 在正弦运行中只停止波形并**保留 ON+高压**（状态 `stopped_holding`），之后需要调用方继续 `lf5504_move_zero {"target":"load"}` 把载荷回 0，再 `lf5504_safe_shutdown`（或 `lf5504_disconnect`）完成 LOW→OFF。
- `hold_seconds=0` 时正弦正常完成后立即 LOW→OFF；`hold_seconds>0` 时回 0 N 后保持指定秒数再 LOW→OFF。正弦结束后连接仍在，直到 `lf5504_disconnect`。
- 保护限位与正弦参数请先用 `lf5504_plan_check` 预检；方案模板见 [config/sine_plan.example.json](config/sine_plan.example.json)。
- **ActiveCtrl 映射**（状态字段 `active_ctrl` / `active_ctrl_name`）：`0=空闲`、`1=位置控制`、`2=载荷控制`。这是 `Data.ActiveCtrl` 的实测语义，**不是** `DoPE.CTRL` 的 0-based 枚举（POS=0、LOAD=1）；文档与工具均按前者标注，请勿误读。

---

## 9. 工具清单概览（17 个）

完整的用途、参数、返回、前置条件与错误说明见 **[docs/TOOLS.md](docs/TOOLS.md)**。工具名统一 `lf5504_` 前缀。

| 工具 | 作用 | `confirm` | 需运动开关 | 关键参数 |
|---|---|---|:---:|---|
| `lf5504_environment` | 本机环境检查（DoPE DLL、桥接 exe、串口、运动开关） | 否 | 否 | 无 |
| `lf5504_plan_check` | 校验正弦方案参数与保护限位是否矛盾 | 否 | 否 | `mean_n`, `amplitude_n`, `frequency_hz`, `cycles`, `peak_ctrl`, `ramp_nps`, `limits{…}`, 可选 `stiffness_n_per_mm` |
| `lf5504_connect` | 启动桥接、连接并初始化 DoPE（不使能） | 否 | 否 | 无 |
| `lf5504_status` | 当前快照（未连接则自动连接；只读） | 否 | 否 | 无 |
| `lf5504_get_protect_limits` | 读 POS/LOAD 保护限位 | 否 | 否 | 无 |
| `lf5504_capture` | 100 Hz 采样 N 秒写 CSV 并返回统计 | 否 | 否 | `seconds`（数字，1~60，允许小数） |
| `lf5504_power` | ON（使能）或 OFF（先低压再 OFF） | 是 | 是 | `action`: `"on"` / `"off"` |
| `lf5504_pressure` | 高压 / 低压 | 是 | 是 | `mode`: `"high"` / `"low"` |
| `lf5504_move_zero` | 载荷控制回 0 N 或位置控制回 0 mm | 是 | 是 | `target`, `speed`, `guard_n`, `guard_mm`, `timeout_s` |
| `lf5504_tare` | 位移/载荷清零（复选框等价） | 是 | 是 | `sensor`, `enable`（可省略，默认 `true`） |
| `lf5504_set_protect_limits` | 设置保护限位并回读 | 是 | 是 | `pos_upper_mm`, `pos_lower_mm`, `load_upper_n`, `load_lower_n`, `reaction`（可省略，默认 `"ACTION"`） |
| `lf5504_start_sine` | 异步启动正弦载荷（`DynCycles`） | 是 | 是 | `mean_n`, `amplitude_n`, `frequency_hz`, `cycles`, `peak_ctrl`（可省略，默认 `"ONE"`）, `ramp_nps`, `hold_seconds` 等 |
| `lf5504_sine_status` | 查询正弦会话状态 | 否 | 否 | 无 |
| `lf5504_stop_motion` | 停止当前运动/正弦（正弦停止后保留 ON+高压） | 否（安全动作） | 是 | 无 |
| `lf5504_safe_shutdown` | 停止运动（如有）+ 低压 + OFF | 是 | 是 | 无 |
| `lf5504_disconnect` | 安全关断并结束桥接进程 | 是 | 是 | 无 |
| `lf5504_analyze_sine` | 调用 `analysis/analyze_sine.py` 生成图与摘要 | 否 | 否 | `session_dir` |

> “需运动开关”指 `LF5504_MCP_ENABLE_MOTION=1`（严格等于字符串 `1`）；未启用时动作类工具返回明确错误（`MOTION_DISABLED`），不会启动桥接或调用动作。`lf5504_stop_motion` 是安全动作，不需要 `confirm`，但仍需运动开关已启用，且不会自动启动桥接。`lf5504_disconnect` 也是动作类工具（需要运动开关 + `confirm`）；只读模式下请勿调用，MCP 服务器退出时会自动清理桥接。只读工具中 `environment`/`plan_check`/`analyze_sine` 完全不接触桥接；`status`/`get_protect_limits`/`capture`/`sine_status` 会按需以只读方式自动启动桥接。

---

## 10. 已知限制

- **液压泵站不在 MCP 控制范围**：本机液压泵站供压故障；MCP 只控制 EDC，没有 `pump_on` 工具。泵站由独立 Siemens 7200 PLC 经 COM1 Modbus RTU 控制；本机只有 COM3–COM6 蓝牙串口、没有 COM1，无法从本机启动。需要在原配电脑的 DynamicExpert“液压泵站监控系统”（`FrmOilSource`）或现场把泵站启动到 ON+HIGH，并确认油压正常。
- **真实设备验证尚未完成**：桥接版在真实设备上的只读连接/状态/限位/采样尚未验证（本机网线不在位，“以太网”Disconnected，`Edc` 打不开）；运动/正弦的 MCP 路径也尚未在真实油压下端到端验证。此前 15:42–15:56 的探针（非 MCP 桥接）在油压正常时验证过 ON/HIGH 与位移/载荷回零；本机 4 次 MCP 前身尝试（16:13 / 16:22 / 16:37 / 16:43）均因无实际油压停在载荷调零。需网线回到本机、油压恢复后按验收步骤复测。
- **本机桥接的连接参数写死在源码中**：`bridge/DoPEBridge.cs` 的 `Connect()` 当前内置 `FunctionId=1`、LAN 端口 `0x200` 以及本机已验证的控制器 MAC（`88:AE:DD:47:76:D0`）。换到另一台电脑/控制器或网卡 MAC 不同的环境时，需要按现场值修改源码并重新构建（本版本不做配置化）。
- **不包含 DOLI 专有文件**：DoPE DLL、DynamicExpert 手册、`.m_lcf` 方案等均不在仓库内；运行/构建依赖本机已安装的 DynamicExpert 环境。
- **不使用原厂 `.m_lcf` 方案文件与 UI 运行按钮**：本 MCP 使用 `Move.DynCycles` 等价命令；原厂“方案管理/运行”按钮到 DoPE 的完整映射未在本机复现。
- **`analyze_sine.py` 依赖 numpy + Pillow**（可选安装）；MCP 核心服务器只依赖 Python 3 标准库。分析脚本曾在合成正弦数据上验证，真实正弦数据尚未产生（正弦尚未成功施加）。
- **仅支持单控制器/单轴**：LF5504（SN 5104，FunctionId 1）与已配置的 `SENSOR_S` / `SENSOR_F`。
- **单一 DoPE 会话、单一正弦会话**：不要同时运行 DynamicExpert 与桥接；正弦运行期间不接受新的运动/采样/清零等操作。
- **无硬实时保证**：MCP 客户端轮询存在延迟；实时保护依赖控制器保护限位与桥接监测，不可用轮询替代急停与现场监护。
- 其他 v0.1 限制请见 [docs/DESIGN.md](docs/DESIGN.md) 第 5 节。

---

## 11. 故障排查

| 现象 | 可能原因 | 处理 |
|---|---|---|
| **泵站无油压时载荷调零不动**：`lf5504_move_zero {"target":"load"}` 后实际 F 停在约 +310~320 N、S≈−0.23 mm，约 18 s 后报 `GUARD`/`TIMEOUT` 并自动 LOW→OFF（ON/High 位正常、无报警） | 液压泵站没有实际供压；`high_pressure` 只代表 EDC 高压位 | 先在原配电脑 DynamicExpert“液压泵站监控系统”（`FrmOilSource`）或现场泵站启动到 ON+HIGH，确认油压表有压力且无报警；确认试样/夹具与现场安全后再重试。本机 2026-12-27 的 4 次失败即此原因 |
| **COM1 / 泵站串口问题**：无法从本机启动泵站或读取泵站 | 泵站由独立 Siemens 7200 PLC 经 COM1（Modbus RTU）控制；本机只有 COM3–COM6（蓝牙），没有 COM1；该链路不在 MCP 内 | MCP 不控制泵站；不要尝试由 MCP 启动。到原配电脑/现场启动泵站并确认油压；如需本机排查串口，在设备管理器核对 COM 口分配与线缆，不要把泵站控制接入本 MCP |
| **DoPE DLL 缺失**：`lf5504_environment` 报告 DLL 缺失，或桥接启动失败（`startup_error` / `DOPE_ERROR`） | `LF5504_DOPE_DIR` 未设置或目录不对；目录缺 `DoPE10Net.dll` / `DoPE10.dll` / `netstandard.dll` 或原生依赖（如 `ftd2xx.dll`、`packet.dll`、`wpcap.dll`） | 指向本机已安装且验证可用的 DynamicExpert/DoPE 目录；确认 DLL 为 x86 所需版本；查看桥接 stderr 诊断。仓库不提供这些专有 DLL |
| **桥接 exe 未构建**：`lf5504_environment` 或 `lf5504_connect` 报找不到 `DoPEBridge.exe` | 尚未运行 `bridge\build.ps1`，或 `LF5504_BRIDGE_EXE` 路径不对 | 在仓库根目录运行 `powershell -ExecutionPolicy Bypass -File bridge\build.ps1`，确认生成 `bridge\bin\DoPEBridge.exe`；或把 `LF5504_BRIDGE_EXE` 指向正确路径 |
| **构建失败** | 非 Windows；缺 .NET Framework 4.x 的 `csc.exe`；源码被安全软件隔离 | 确认 `C:\Windows\Microsoft.NET\Framework\v4.0.30319\csc.exe` 存在；以普通 PowerShell 重新运行构建脚本并阅读报错 |
| **Python 版本/找不到 `python`**：MCP 客户端启动服务器失败，或 `lf5504_environment` 报 `PYTHON_TOO_OLD` / Python 找不到 | 需要 **Python 3.10+**（开发/测试使用 3.13）；客户端 `PATH` 中可能无 Python 或指向旧版本 | 在配置中用 Python 3.10+ 解释器的完整路径（如 `C:\\path\\to\\Python\\python.exe`）；在终端运行 `python --version` 确认版本；必要时用 `py -3` 的完整路径 |
| **`Cannot open EDC by FunctionId` / “以太网 Disconnected”**：`lf5504_connect`、`lf5504_status` 等启动桥接后连接失败 | 本机有线网卡未连接（网线插在原配电脑上）；或控制器未上电/未初始化；或网卡/MAC 链路与已验证环境不一致 | 把网线接到本机以太网口并确认链路为 Connected（本机 2026-12-27 即因网线不在本机而失败）；确认控制器开机完成、Npcap 服务运行、网卡/MAC 配置与已验证环境一致；关闭同时运行的 DynamicExpert。待网线回到本机后先补做只读验证 |
| **`DoPE.CheckApi failed: VERSION`**：桥接启动即报 `startup_error` / `DOPE_ERROR` | `LF5504_DOPE_DIR` 指向了原厂 DynamicExpert 包里的旧版 `DoPE10.dll`（与 `10.23` 不匹配）或混用了不同版本 DLL | 指向已验证可用的 DoPE 运行库工作目录（本机使用 `lf5504/dope_link` 下的运行库副本），重新构建并确认 `bridge/bin` 中 DLL 一致；不要手工替换 `bridge/bin` 中的单个 DLL |
| **分析脚本缺 numpy / Pillow**：`lf5504_analyze_sine` 报 `ModuleNotFoundError: No module named 'numpy'` 或 `'PIL'` | 未安装可选分析依赖 | 用运行 MCP 服务器的同一个 Python 执行 `python -m pip install numpy Pillow`；核心工具不受影响 |
| **动作工具被拒绝**：提示未启用运动或需要 `confirm` | `LF5504_MCP_ENABLE_MOTION` 未设置/不为 `1`；未传 `confirm: true`；或处于正弦运行中 | 现场确认安全后才把环境变量设为 `1` 并重启 MCP 服务器；动作调用传 `confirm: true`（`stop_motion` 除外）；正弦运行中只做轮询/停止/安全关断 |
| **正弦启动被拒绝**（`PRECONDITION`） | 未满足前置条件：未 ON、无高压位、`active_ctrl != 2`、`|F| > 20 N`、限位不是 `ACTION`、限位不覆盖波形/当前读数、参数越界 | 按[标准操作流程](#8-标准操作流程推荐)逐步执行：ON→HIGH→回 0 N→Tare→设置 ACTION 保护限位→`start_sine`；必要时用 `status` 与 `get_protect_limits` 查看实际值 |
| **`BUSY` 错误** | 正弦后台任务正在运行，工具不在允许列表内；或桥接正在处理其它命令 | 正弦运行中可轮询 `sine_status` / `status`、读取缓存限位 `get_protect_limits`，必要时 `stop_motion` 或 `safe_shutdown`；等待完成后再调用其它工具 |
| **只读状态显示 `high_pressure: true` 但设备不动作** | 只有 EDC 高压位，没有实际油压；或保护限位/安全状态阻断 | 同第一行：检查泵站油压与报警；查看 `state_text`、`safety`、`ctrl1`/`ctrl2`；无油压时不要反复重试运动 |
| **连接失败 / 设备无数据** | 未连接控制器、网卡/MAC 链路不对、Npcap 未安装或服务未运行、控制器未上电、DynamicExpert 同时占用会话 | 检查网线/USB、控制器上电与初始化；确认 Npcap 已安装且服务运行、网卡/MAC 配置与已验证环境一致；关闭同时运行的 DynamicExpert；查看桥接 stderr 日志与 `lf5504_environment` 输出 |
| **正弦/采样数据找不到** | `LF5504_WORKDIR` 指向别处或不可写 | 查看工具返回的 `session_dir` 与 `file` 绝对路径；确认 `LF5504_WORKDIR` 可写 |

---

## 12. 验证状态

> 最终以主代理提交记录与下方“验证记录”为准；下表只列已经实际做过的验证，未做的明确标注“未完成/未验证”。**不要把未验证的说成已验证。**

| 验证项 | 状态 | 说明 / 证据 |
|---|---|---|
| C# 桥接构建（`DoPEBridge.exe`） | **已完成** | `csc` x86 编译成功（exit 0）；构建命令 `bridge/build.ps1 -DopeDir <可用的 DoPE 运行库工作目录>`。`build.ps1` 会把运行期 DLL 复制到 `bridge/bin/`（不提交 git）；运行期 `DoPEBridge.exe` 从自身目录加载 DLL，`--dope-dir` 可选。本机用 `lf5504/dope_link` 的 DoPE 运行库（原厂 DynamicExpert 包内旧 DLL 与 10.23 不匹配，`CheckApi` 报 `VERSION`）。最终版（19:23）补充了 `motion_bits`、`sine_meta.json` 的 `protect_*` 字段与严格不等式，仅做了编译与代码审查，**未在真机上运行该新构建** |
| mock 模式协议与工具测试（无设备） | **通过** | Python 3.13.5（仅标准库）在仓库根执行 `python -m unittest discover -s server\tests` → **Ran 55 tests / OK**（约 5.9 s）。修复测试临时目录隔离后：串行连续 10/10 全通过（约 5.9 s/次）＋3 个测试进程并发 × 3 轮共 9 套全部通过；补加元数据/边界断言后再连续 5/5 全通过。全部在 `LF5504_MOCK=1` / 伪桥接子进程下运行，**未触碰真实设备**。详见下方“验证记录” |
| 真实设备只读：桥接 `connect` / `status` / `get_protect_limits` / `capture` | **未完成** | 桥接启动时 DoPE DLL 加载成功、`DoPE.CheckApi` 通过，但本机“以太网”为 **Disconnected**（网线已插回原配电脑），`new Edc(...)` 报 `Cannot open EDC by FunctionId`。**待网线回到本机后补做只读验证** |
| 运动/正弦的 MCP 路径（真实油压端到端） | **未验证** | 本机 2026-12-27 的 4 次相关尝试（16:13 / 16:22 / 16:37 / 16:43）均因泵站无实际油压停在载荷调零；需网线到位、油压恢复后验证。**运动/正弦仍待油压恢复后验证** |
| 正弦会话分析 `analyze_sine.py`（真实正弦数据） | **未验证** | 仅用合成正弦数据验证过脚本可运行；尚未成功施加真实正弦 |
| 历史探针（**不是** MCP 桥接）：ON/HIGH → 回 0 | 已于 2026-12-27 15:42–15:56 在油压正常时验证 | 探针程序 `Move.On` / `IOHighPressureSet(true)` / 位移调零（15:48 成功）与载荷调零（15:54 从约 −549 N 开始、约 11 s 回到 0 N）。这证明程序化序列在油压正常时可行，但**不等同于** MCP 桥接版本在真实载荷下的闭环验证 |
| 保护限位、Tare 等底层 DoPE 调用（探针/空闲测试） | 已做空闲验证（非 MCP 端到端） | 先前报告记录：保护限位写入回读一致、Tare 清零生效（Tare 会平移软端）；这是本 MCP 动作路径的前身，不等同于 MCP 在真实油压下的端到端验证 |

### 验证记录

- **桥接构建（2026-12-27，最终版 19:23）**：`bridge/build.ps1 -DopeDir <可用的 DoPE 运行库工作目录>`，`csc` x86 编译成功（exit 0，仅有未使用字段/变量 warning）；运行期 DLL 复制到 `bridge/bin/`（不提交 git）。最终版相对首次编译补充：`status` 快照的 `motion_bits`、`sine_meta.json` 的 `protect_pos_upper_mm` / `protect_pos_lower_mm` / `protect_load_upper_N` / `protect_load_lower_N`、`guard_n` 与载荷限位覆盖的严格不等式。**这些新增字段/判定只做了编译与代码审查，未在真实设备上运行验证。**
- **真实设备（桥接版只读）**：**未完成**。首次构建启动时 DoPE DLL 加载成功、`DoPE.CheckApi("10.23")` 通过；`new Edc(...)` 因本机以太网 Disconnected 报 `Cannot open EDC by FunctionId`（网线已插回原配电脑，之后未再尝试真机连接）。**待网线回到本机后补做只读验证**（`lf5504_environment` → `lf5504_connect` → `lf5504_status` → `lf5504_get_protect_limits` → `lf5504_capture`）。
- **mock / 伪桥接测试（2026-12-27，最终）**：Python 3.13.5（仅标准库），在仓库根 `lf5504-mcp` 下执行
  `python -m unittest discover -s server\tests` → **Ran 55 tests in ~5.9 s / OK**（skipped=0, failed=0, exit 0；不依赖 `PYTHONIOENCODING`/`PYTHONUTF8`）。
  用例分布：`server/tests/test_mcp_protocol.py` 17 个（MCP 协议/协商/工具 schema/environment/plan_check/JSON-RPC 错误/只读 mock/门禁/完整动作流程/终态/hold/safe_shutdown/analyze 合成会话）、`test_bridge_client.py` 9 个（真实 BridgeClient + 伪桥接子进程 `fake_bridge.py`）、`test_units.py` 29 个。**全部在 `LF5504_MOCK=1` 或伪桥接下运行，未连接真实设备、未访问 DoPE DLL。**
  - 稳定性：开发期间（两个子代理与主代理同时运行同一套测试时）曾出现偶发失败（`test_units` 的 mock `sine_meta.json` 断言、`test_bridge_client` 伪桥接退出码 1）。根因是三个测试模块共用并互相删除 `tests/_tmp`，并发测试进程会删掉彼此正在使用的文件。已改为每个模块每个进程独立的 `_tmp_<module>_<pid>_<random>/`（`tests/.gitignore` 忽略 `_tmp*/`）；修复后串行连续 10 次全部通过，3 个测试进程并发 × 3 轮共 9 套全部通过。随后补充 mock 元数据 `protect_*` 断言与 `guard_n == |mean|+amp+20` 被拒断言，再连续 5 次全部通过。
- **独立 mock 端到端演示（主代理，2026-12-27）**：启动 `run_server.py`（`LF5504_MOCK=1`、`LF5504_MCP_ENABLE_MOTION=1`）走 stdio JSON-RPC：`initialize`（协商 2025-06-18）→ `tools/list`（17 个工具）→ `environment` → `plan_check`（示例方案 `ok=true`，`default_guard_n=3800`，无 errors/warnings）→ `connect` → `power on` → `pressure high` → `move_zero load` → `tare both` → `set_protect_limits`（POS ±1.0 mm、LOAD +3000/−200 N、ACTION）→ 无 `confirm` 的 `power on` 被 `CONFIRM_REQUIRED` 拒绝 → `start_sine`（1500±1000 N、5 Hz、2 周期；mock 演示缩短时长）→ 轮询至 `sine_complete`（`cycles_observed=2`、`F_N=0`、`guard=null`）且驱动/高压自动回 OFF → `safe_shutdown` → `disconnect`；服务器退出码 0，错误列表为空。**仅为 mock 演示，不代表真机验证。**
  - 文档侧另做过一次标准流程 mock 冒烟（`config/sine_plan.example.json` 原样预检通过；mock 会话无 100 Hz CSV，`lf5504_analyze_sine` 按设计返回 `ANALYZER_FAILED`）。
- **真实油压下的运动/正弦**：尚未验证（历史探针与 4 次失败记录见上表）。

**网线回到本机、油压恢复后的验收步骤（建议）**：

1. 把网线接到本机以太网口，确认链路为 Connected、控制器已上电初始化；现场/原配电脑启动泵站到 ON+HIGH，确认油压正常、无报警；
2. 保持 `LF5504_MCP_ENABLE_MOTION` 未启用（只读），补做桥接版只读验证：`lf5504_environment` → `lf5504_connect` → `lf5504_status` → `lf5504_get_protect_limits` → `lf5504_capture`（不使能、无运动）；
3. 需要演示/回归工具流程时，用 `LF5504_MOCK=1` 运行 mock 测试（mock 不访问真实设备，但仍受运动开关与 `confirm` 约束）；
4. 现场确认安全并启用运动开关后，按[标准操作流程](#8-标准操作流程推荐)执行：ON → HIGH → 50 N/s 回 0 N → 位移/载荷 Tare → 保护限位（POS ±1.0 mm、LOAD +3000/−200 N、ACTION）→ `start_sine`（1500 N ± 1000 N、1 Hz、100 周期、PeakCtrl=ONE、hold_seconds=0）→ 轮询 → `analyze_sine` → `disconnect`；
5. 核对实测均值/幅值/频率/周期数与方案一致，记录会话目录与结果，并更新本节与“验证记录”。

---

## 13. 相关文档

- [LICENSE](LICENSE)：MIT 许可证（Copyright (c) 2026-2027 LYTgogo）。
- [docs/DESIGN.md](docs/DESIGN.md)：总体设计、桥接协议（bridge 命令/错误码）、工具面与安全原则。
- [docs/TOOLS.md](docs/TOOLS.md)：17 个 MCP 工具的完整参考（用途、参数、`confirm`、运动开关、返回、前置条件、错误）。
- [config/README.md](config/README.md)：MCP 客户端配置与正弦方案模板的说明。
- [config/mcp_config.example.json](config/mcp_config.example.json)：Windows 下 `mcpServers` 配置示例（占位符路径）。
- [config/sine_plan.example.json](config/sine_plan.example.json)：1500 N ± 1000 N、1 Hz、100 周期、PeakCtrl=ONE、ramp 100 N/s 的方案参数模板。

---

## 14. 许可证

本项目源码与文档采用 **MIT License** 开源，版权归 **LYTgogo** 所有，全文见 [LICENSE](LICENSE)。

你可以在遵守 MIT 许可证（保留版权声明与许可声明）的前提下自由使用、修改、分发本项目，包括商业用途。本项目按“现状”提供，不附带任何明示或默示担保；用于真实试验机控制前请自行评估并承担安全责任。

> 说明：DOLI/DynamicExpert 的专有文件（如 `DoPE10Net.dll`、`DoPE10.dll`、`DoPEDll` 相关运行库与手册）**不在本仓库内**，不属于 MIT 许可授权范围；使用它们须遵守原厂许可。仓库中的 mock/伪桥接测试不依赖这些文件。
