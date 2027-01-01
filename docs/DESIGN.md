# LF5504 MCP 初始版本设计（v0.1）

> 目标：把已经验证过的 LF5504 / DOLI EDCi50 程控能力封装成 MCP（Model Context Protocol）服务器，供 AI 客户端通过标准工具调用执行“ON → 高压 → 回 0 → 清零 → 保护限位 → 正弦载荷 → 停止/回 0”的流程。
>
> 重要声明：本项目是**初始原型**，不是原厂软件替代品。所有运动/载荷操作必须在现场人员确认安全、实体急停可用、油泵/液压正常的条件下使用。油泵站（液压泵站）不在本 MCP 的控制范围内；本机实测油源由独立 Siemens 7200 PLC（COM1 Modbus RTU）控制，详见 README 的“已知限制”。

## 1. 总体架构

```
AI/MCP Client
    │  MCP over stdio (JSON-RPC 2.0, newline-delimited)
    ▼
Python MCP Server (zero third-party deps)
    │  newline-delimited JSON bridge protocol
    ▼
C# DoPEBridge.exe (x86, .NET Framework 4.x, holds ONE DoPE session)
    │  DoPE10Net.dll / DoPE10.dll (DOLI proprietary, NOT included)
    ▼
LF5504 / DOLI EDCi50 controller
```

- **Python MCP Server**：实现 MCP `initialize` / `tools/list` / `tools/call`、工具 schema、安全门禁、环境检查、方案参数校验、分析脚本调用；本身不加载 DoPE。
- **C# DoPEBridge.exe**：唯一持有 DoPE 会话的进程；负责连接/初始化、状态读取、ON/OFF、高低压、回零、Tare、保护限位、异步正弦（`Move.DynCycles`）、停止、安全 LOW/OFF、100 Hz 日志。
- **DoPE DLL**：`DoPE10Net.dll` / `DoPE10.dll` 为 DOLI 专有文件，**不随仓库分发**。运行/构建时用 `LF5504_DOPE_DIR` 指向本机已安装的 DynamicExpert 目录。

## 2. 仓库布局

```
lf5504-mcp/
  README.md
  LICENSE
  .gitignore
  docs/
    DESIGN.md
    TOOLS.md
  bridge/
    DoPEBridge.cs
    SineWorker.cs
    MiniJson.cs
    build.ps1
    bin/            (gitignored; DoPEBridge.exe + local DoPE runtime DLLs)
  server/
    run_server.py
    lf5504_mcp/
      __init__.py
      config.py
      errors.py
      jsonutil.py
      mcp_server.py
      bridge_client.py
      tools.py
      plan_check.py
      env_check.py
      mock_bridge.py
    tests/
      fake_bridge.py
      test_mcp_protocol.py
      test_bridge_client.py
      test_units.py
  analysis/
    analyze_sine.py
    requirements.txt
  config/
    mcp_config.example.json
    sine_plan.example.json
    README.md
  runtime/          (gitignored; sessions, logs)
```

## 3. Bridge 协议（stdin/stdout，按行 JSON）

### 3.1 启动

`DoPEBridge.exe --out <sessions_dir> [--dope-dir <dir>] [--allow-motion] [--rate 0.01]`

- 启动时连接并 `Setup.Initialize()`、设置数据速率（默认 0.01 s = 100 Hz），然后向 stdout 输出一行：
  `{"event":"ready","protocol":"lf5504-bridge/0.1","version":"0.1.0","allow_motion":false,"out":"..."}`
- 启动失败输出 `{"event":"startup_error","message":"..."}` 并退出（stderr 保留诊断日志）。
- stdout **只允许**出现协议 JSON 行；诊断日志写 stderr。
- `--allow-motion` 未给出时，所有写/运动/校准/限位/正弦命令必须返回 `MOTION_DISABLED` 错误；只读命令仍可用。

### 3.2 请求/响应

请求：`{"id": 1, "cmd": "status"}`；参数与 `cmd` 同级。
成功：`{"id":1,"ok":true,"result":{...}}`
失败：`{"id":1,"ok":false,"error":{"code":"...","message":"..."}}`

错误码建议：
`MOTION_DISABLED`, `BAD_REQUEST`, `BUSY`, `PRECONDITION`, `DOPE_ERROR`, `TIMEOUT`, `GUARD`, `NOT_CONNECTED`, `INTERNAL`。

### 3.3 命令

#### 只读

- `ping` → `{pong:true, version, allow_motion}`
- `status` → 当前快照（见 3.5）。若正弦后台线程正在运行，使用线程共享快照，不再调用 DoPE。
- `get_limits` → POS/LOAD 保护限位读回（正弦运行中可返回启动时缓存值）：
  `{"pos":{"upper_m":0.001,"lower_m":-0.001,"reaction":1,"reaction_name":"ACTION"},"load":{"upper_n":3000,"lower_n":-200,"reaction":1,"reaction_name":"ACTION"}}`
- `sine_status` → 正弦后台任务状态（见 3.6）。
- `capture` `{seconds: 1..60}` → 100 Hz 采样 `seconds` 秒，写 `capture_YYYYMMDD_HHMMSS.csv`，返回 `{file, samples, F_min_N, F_max_N, F_mean_N, S_min_mm, S_max_mm, cycles_first, cycles_last}`。正弦运行中拒绝（BUSY）。

#### 写/运动（均要求 `--allow-motion`）

- `on` → `Move.On()`；确认 `CtrlState1 READY`、`DRIVE_ENABLE` 输出；返回 `status` 快照。
- `off` → 安全语义：若高压位存在先 `IOHighPressureSet(false)`，再 `Move.Off()`；返回快照。正弦运行中拒绝（BUSY）。
- `high` → 要求 drive ON；`IOHighPressureSet(true)`；确认 `CtrlState2 HIGH_PRESSURE`。
- `low` → `IOHighPressureSet(false)`；返回快照。
- `move_zero`：
  - `{target:"load"|"position", speed?:number, guard_n?:number, guard_mm?:number, timeout_s?:number}`
  - `load`：默认 speed=50 N/s；`Move.Pos(CTRL.LOAD, speed, 0.0)`；轮询至 `|F|<=3 N` 且稳定，或超时；`guard_n` 默认为 `max(3200, |startF|+500)`；超限/超时 → 尝试 `SHalt`/`Halt(LOAD)`，随后安全 LOW→OFF，并返回错误（`GUARD`/`TIMEOUT`）。
  - `position`：speed 单位为 mm/min（默认 1000，内部转 m/s）；`Move.Pos(CTRL.POS, speed_mps, 0.0)`；轮询至 `|S|<=1 mm`，`guard_n` 默认 5000 N，`guard_mm` 默认 75 mm；超限/超时同安全处理。
  - 两者都要求 drive ON、高压力位存在（按标准流程 ON→HIGH→回 0）；拒绝在正弦运行时调用（BUSY）。
- `tare` `{sensor:"pos"|"load"|"both", enable:bool}` → 依次 `Tare(SENSOR_S, enable)` / `Tare(SENSOR_F, enable)`；返回当前 `TareGetValue` 与读数。`both` 时先位移、后载荷（按标准流程）。正弦运行中拒绝。
- `set_limits` `{pos_upper_mm, pos_lower_mm, load_upper_n, load_lower_n, reaction:"ACTION"|"STATUS"}` → 校验有限/范围/上下关系/当前读数在限位内/上下限跨 0；`Ctrl.Sft(POS,pos_upper_m/1000,pos_lower_m/1000,reaction)` 与 `Ctrl.Sft(LOAD,load_upper_n,load_lower_n,reaction)`；回读验证并返回；不一致时尝试回滚并返回错误。正弦运行中拒绝。
- `start_sine`（异步）：
  - 参数：`mean_n`, `amplitude_n`, `frequency_hz`, `cycles`, `peak_ctrl`("ONE"|"NONE"), `ramp_nps`(默认100), `destination_n`(默认0), `guard_n`(默认 `max(|mean|+2.2*amp+100, 3200)`；显式或默认值均须 `|mean|+amp+20 < guard_n <= 60000`), `guard_s_mm`(默认5), `guard_delta_mm`(默认3), `hold_seconds`(默认0)。
  - 前置条件：drive ON；高压位存在；`ActiveCtrl==2`（载荷控制）；`|F|<=20 N`；保护限位回读存在、POS/LOAD 均为 `ACTION`；当前 F/S 在限位内；`load_upper > max(0, mean+amp)+20`；`load_lower < min(0, mean-amp)-10`（严格不等式，与 MCP 预检/mock 一致）；POS 上下限跨 0；参数范围合法（振幅>0，0<freq<=5，1<=cycles<=2000，ramp 0<...<=500）。
  - 在后台线程调用 `Move.DynCycles(SINE, LOAD, PeakCtrl, RelativeDestination=false, SpeedToStart=ramp, Offset=mean, Amplitude=amp, HaltAt...=0, Frequency=freq, HalfCycles=2*cycles, SpeedToDestination=ramp, Destination=destination_n, 所有 Sweep OFF, Superposition OFF, Bimodal CTRL_OFF, SENSOR_F, 0,0,1)`，100 Hz 记录；监测 `CYCLES_ACTIVE`、周期计数、F/S 越限、状态位；正常完成后回 0 N；可选保持 `hold_seconds`，然后 LOW→OFF；`hold_seconds=0` 时完成后立即 LOW→OFF。
  - 返回：`{session_id, session_dir, state:"sine_running", params}`。
  - 运行中 `status`/`sine_status` 读取共享状态；只接受 `stop_motion`、`safe_shutdown`、`status`、`get_limits`（返回启动时缓存限位）、`sine_status`、`ping`，其余返回 BUSY。
- `stop_motion`：正弦运行中 → 置停止标志（后台做 `Move.SHalt`，失败回退 `Move.Halt(CTRL.LOAD)`；随后停止记录、保留 ON+High、状态 `stopped_holding`，由调用方继续 `move_zero load` 与 `safe_shutdown`）；无正弦时 → 直接对当前运动 `SHalt`/`Halt(LOAD)` 并返回快照。**不要求 confirm**（安全动作），但仍需 motion enabled。
- `safe_shutdown`：若有正弦在跑 → 置停止+关断标志（后台 SHalt/Halt → LOW → OFF）；否则：若运动中先 SHalt/Halt，然后 `IOHighPressureSet(false)`、`Move.Off()`。返回快照或 `{shutdown_requested:true}`。不 dispose 连接。
- `shutdown`：先做 `safe_shutdown`（若已 ON/运动中）；正弦运行中返回 BUSY；LOW→OFF→Dispose，返回 `{bye:true}` 后进程退出。
- 若 stdin EOF（MCP 服务器进程退出/被关闭）：执行安全关断后退出；若正弦在运行，先置关断标志并等待后台线程完成安全关断。

### 3.4 状态字段（`status`）

至少包含：

```json
{
  "local_time": "2026-12-27T17:30:00+08:00",
  "drive_on": true,
  "high_pressure": true,
  "active_ctrl": 2,
  "active_ctrl_name": "LOAD",
  "F_N": 0.4, "S_mm": -0.25, "cycles": 356,
  "api_time_s": 123.45,
  "ctrl1": 2448, "ctrl2": 2048, "safety": 0,
  "in_signals": 0, "out_signals": 3591,
  "command": 0.0, "feedback": 0.3, "output": 2.5,
  "state_text": "CTRL1=0x0990(...);...",
  "motion_bits": {"move": false, "up": false, "down": false},
  "limits": {"pos": {...}, "load": {...}} | null,
  "tare": {"pos_m": 0.0, "load_N": 0.0} | null,
  "sine_active": false,
  "sine": null | { ...3.6... }
}
```

注意 `Data.ActiveCtrl` 不是 `DoPE.CTRL` 的 0-based 值：实测 **0=空闲、1=位置控制、2=载荷控制**（由 Command/Feedback 单位 m/N 判断）。文档/工具必须这样映射，不能直接按 `DoPE.CTRL` 枚举（POS=0, LOAD=1）标注。

### 3.5 正弦会话输出

目录：`<out>/sine_YYYYMMDD_HHMMSS/`：

- `sine_phase_samples.csv`（100 Hz；列与既有探针一致：`sample_seq,segment,host_utc,host_local,host_elapsed_s,api_time_s,F_N,S_mm,Cycles,CtrlState1,CtrlState2,SafetyState,InSignals,OutSignals,ActiveCtrl,UpperLimits,LowerLimits,UpperSft,LowerSft,BitOut0,Command,Feedback,Output,state_text`）
  - `segment="05_sine"` 从 DynCycles 下发起至 `CYCLES_ACTIVE` 清除；`segment="06_after_sine_return"` 为周期完成后等待自然回 0 的段；若需主动下发 `Move.Pos(LOAD, ramp, 0)` 回 0，则记为 `segment="07_after_sine_to_zero"`。
- `sine_hold_samples.csv`（若 hold_seconds>0；100 Hz 保持数据）
- `sine_meta.json`（字段兼容 `analysis/analyze_sine.py`：`sine_mean_N`, `sine_amplitude_N`, `sine_frequency_Hz`, `sine_cycles_requested`, `sine_peakctrl`, `sine_ramp_Nps`, `sine_guard_N`, `protect_pos_upper_mm`, `protect_pos_lower_mm`, `protect_load_upper_N`, `protect_load_lower_N`, `protect_limits`, `cycles_before`, `cycles_after`, `cycles_delta`, `sine_done`, `sine_guard`, `sine_rc`, `sine_tan`, `sine_wall_s`, `sine_samples`, `sine_stopped_by_user`, `sine_shutdown` 等）
- `sine_calls.jsonl` / `sine_events.jsonl`

### 3.6 `sine_status` / `status.sine`

```json
{
  "session_id": "sine_20261227_173000",
  "session_dir": "...",
  "state": "idle|sine_running|stopped_holding|sine_holding|sine_complete|guard_aborted|shutdown|error",
  "active": true,
  "target_cycles": 100,
  "cycles_observed": 42,
  "F_N": 1700.2, "S_mm": 0.32,
  "F_min_N": 501.2, "F_max_N": 2498.8,
  "elapsed_s": 55.2,
  "guard": null,
  "error": null,
  "stop_requested": false,
  "shutdown_requested": false,
  "files": {"phase_csv": "...", "hold_csv": null, "meta_json": null}
}
```

## 4. MCP 服务器工具面（v0.1）

工具名统一 `lf5504_` 前缀。动作类工具需要 `confirm=true`（除纯只读与 `stop_motion` 外）并受 `LF5504_MCP_ENABLE_MOTION=1` 环境变量门禁；未启用运动时，动作类工具返回明确错误。`stop_motion` 作为安全动作不需要 `confirm`，但仍需运动已启用。`lf5504_disconnect` 也受运动开关门禁（只读模式下桥接由 MCP 服务器在 stdin EOF/退出时自动安全清理）。

| 工具 | 作用 | confirm | 关键参数 |
|---|---|---|---|
| `lf5504_environment` | 本机环境检查（DoPE DLL、桥接 exe、串口、运动开关） | 否 | 无 |
| `lf5504_plan_check` | 校验正弦方案参数与保护限位是否矛盾 | 否 | mean/amplitude/freq/cycles/peak_ctrl/ramp、limits、可选刚度 |
| `lf5504_connect` | 启动桥接、连接并初始化 DoPE（不使能） | 否 | 无 |
| `lf5504_status` | 当前快照（未连接则自动连接；只读） | 否 | 无 |
| `lf5504_get_protect_limits` | 读 POS/LOAD 保护限位 | 否 | 无 |
| `lf5504_capture` | 100 Hz 采样 N 秒写 CSV 并返回统计 | 否 | seconds |
| `lf5504_power` | ON（使能）或 OFF（先低压再 OFF） | 是 | action:"on"|"off" |
| `lf5504_pressure` | 高压 / 低压 | 是 | mode:"high"|"low" |
| `lf5504_move_zero` | 载荷控制回 0 N 或位置控制回 0 mm | 是 | target, speed, guards |
| `lf5504_tare` | 位移/载荷清零（复选框等价） | 是 | sensor, enable |
| `lf5504_set_protect_limits` | 设置保护限位并回读 | 是 | pos_upper_mm, pos_lower_mm, load_upper_n, load_lower_n, reaction |
| `lf5504_start_sine` | 异步启动正弦载荷（DynCycles） | 是 | mean_n, amplitude_n, frequency_hz, cycles, peak_ctrl, ramp_nps, hold_seconds 等 |
| `lf5504_sine_status` | 查询正弦会话状态 | 否 | 无 |
| `lf5504_stop_motion` | 停止当前运动/正弦（正弦停止后保留 ON+高压） | 否（安全动作） | 无 |
| `lf5504_safe_shutdown` | 停止运动（如有）+ 低压 + OFF | 是 | 无 |
| `lf5504_disconnect` | 安全关断并结束桥接进程 | 是 | 无 |
| `lf5504_analyze_sine` | 调用 `analysis/analyze_sine.py` 生成图与摘要（需要 numpy/Pillow） | 否 | session_dir |

### 4.1 推荐标准流程（与用户 16:34 描述对齐）

1. `lf5504_environment` 检查环境；
2. `lf5504_plan_check` 校验方案+限位；
3. `lf5504_power {action:"on", confirm:true}`；
4. `lf5504_pressure {mode:"high", confirm:true}`；
5. `lf5504_move_zero {target:"load", speed:50, confirm:true}`（把实际载荷回 0 N；进入 LOAD 控制）；
6. `lf5504_tare {sensor:"pos", enable:true, confirm:true}` 与 `lf5504_tare {sensor:"load", enable:true, confirm:true}`（等价 [V]→清零面板勾选位移/载荷）；
7. `lf5504_set_protect_limits {pos_upper_mm:1.0, pos_lower_mm:-1.0, load_upper_n:3000, load_lower_n:-200, reaction:"ACTION", confirm:true}`；
8. `lf5504_start_sine {mean_n:1500, amplitude_n:1000, frequency_hz:1, cycles:100, peak_ctrl:"ONE", ramp_nps:100, hold_seconds:0, confirm:true}`；
9. 轮询 `lf5504_sine_status` / `lf5504_status`；必要时 `lf5504_stop_motion`；结束后（hold_seconds=0）自动 LOW→OFF；若 hold_seconds>0，保持后自动关断；
10. `lf5504_analyze_sine {session_dir}` 出图/摘要；
11. `lf5504_disconnect`。

> 位置清零（`move_zero target=position`）一般用于装样前；本机当前试样已装，不建议在装样状态下再移动位置，除非现场确认。

### 4.2 安全原则

- 默认 `LF5504_MCP_ENABLE_MOTION` 未设置 → 只能只读连接/检查/分析；所有动作工具拒绝。
- 动作工具要求 `confirm=true` 并在工具描述中明确现场安全前提。
- 单一 DoPE 会话；同一时间只允许一个正弦会话；正弦运行中只接受状态/停止/安全关断。
- 保护限位必须为 `ACTION` 且覆盖波形与当前读数，否则 `start_sine` 拒绝。
- 泵站/油压不在本 MCP 控制范围；`start_sine` 只检查 EDC 高压位，不保证实际油压。README 必须在最显眼位置提示：**仅 EDC 高压位正常但无实际油压时，载荷不会响应（本机已实测 4 次）**。

## 5. 已知限制 / 未验证项

- **油泵站**：本机实测液压泵站供压故障；MCP 只控制 EDC。没有 `pump_on` 工具。要运行载荷测试，必须先在原配电脑的 DynamicExpert“液压泵站监控系统”（FrmOilSource）或现场泵站启动到 ON+HIGH，并确认油压。
- **真机只读与运动/正弦的 MCP 路径均尚未完成真实设备验证**：已完成 C# 桥接编译、DoPE 运行期加载与 `DoPE.CheckApi("10.23")` 通过；但本机以太网网卡当时为 `Disconnected`（网线已插回原配电脑），`new Edc(...)` 报 `Cannot open EDC by FunctionId`，真实 EDC 的只读状态/限位/采样未验证。MCP 层以 mock/伪桥接完成 55 项自动化测试。另因泵站无实际油压，真实运动/正弦从未成功执行。待网线回到本机后先补只读验证；油压恢复并按 README 验收步骤复测运动/正弦。
- 未创建/保存 DynamicExpert `.m_lcf` 方案文件，也未使用原厂 UI 的“运行”按钮；本 MCP 使用 DoPE `Move.DynCycles` 等价命令。
- `analyze_sine.py` 依赖 numpy + Pillow（可选安装）；MCP 核心服务器只依赖 Python 3 标准库。
- 不包含 DoPE DLL、DynamicExpert 手册或任何 DOLI 专有文件；构建/运行依赖本机已安装的 DynamicExpert。
- 不支持多控制器/多轴；仅 LF5504（SN 5104, FunctionId 1）与已配置的 SENSOR_S/SENSOR_F。

## 6. 环境变量

| 变量 | 含义 | 默认 |
|---|---|---|
| `LF5504_DOPE_DIR` | 含 DoPE10Net.dll / DoPE10.dll / netstandard.dll 的目录 | 必填（真实模式） |
| `LF5504_BRIDGE_EXE` | DoPEBridge.exe 路径 | `<repo>/bridge/bin/DoPEBridge.exe` |
| `LF5504_WORKDIR` | 会话/日志目录 | `<repo>/runtime/sessions` |
| `LF5504_MCP_ENABLE_MOTION` | `1` 才启用动作类工具 | 未设置（禁用） |
| `LF5504_MOCK` | `1` 使用内置 mock 桥接（演示/测试） | 未设置 |
| `LF5504_MCP_LOG` | 日志文件（可选） | stderr |
