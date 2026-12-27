# LF5504 MCP 工具参考（v0.1）

本文档是 LF5504 MCP 服务器 v0.1 的**完整工具参考**，与 [DESIGN.md](DESIGN.md) 第 4 节一一对应：共 **17 个工具**，工具名统一 `lf5504_` 前缀。

- 面向第一次接触本项目的人，请先读仓库根目录的 [README.md](../README.md)，尤其是“安全警告”“标准操作流程”“已知限制”“验证状态”。
- 本文档依据服务器实现（`server/lf5504_mcp/`）与桥接实现（`bridge/`）整理。若与 [DESIGN.md](DESIGN.md) 或实际 `tools/list` schema 有不一致，以实际 schema/返回为准，并请反馈给维护者。
- **v0.1 是初始原型**：到目前为止，**桥接版在真实设备上的只读验证尚未完成**（本机网线不在位），运动/正弦的 MCP 路径也未在真实油压下端到端验证。详见 README“验证状态”。

---

## 通用约定

### 1. 安全门禁：运动开关与 `confirm`

| 类别 | 工具 | 运动开关（`LF5504_MCP_ENABLE_MOTION=1`） | `confirm: true` |
|---|---|:---:|:---:|
| 只读 / 检查（不使能） | `lf5504_environment`、`lf5504_plan_check`、`lf5504_connect`、`lf5504_status`、`lf5504_get_protect_limits`、`lf5504_capture`、`lf5504_sine_status`、`lf5504_analyze_sine` | 不需要 | 不需要 |
| 动作（高风险） | `lf5504_power`、`lf5504_pressure`、`lf5504_move_zero`、`lf5504_tare`、`lf5504_set_protect_limits`、`lf5504_start_sine`、`lf5504_safe_shutdown`、`lf5504_disconnect` | **需要** | **需要** |
| 安全动作 | `lf5504_stop_motion` | **需要** | 不需要（可选的 `confirm` 字段会被接受并忽略） |

- **默认禁用运动**：`LF5504_MCP_ENABLE_MOTION` 只有**严格等于字符串 `1`** 才启用运动（`"1"`；`true`、`yes`、`"0"`、未设置都不算）。未启用时，上表“动作/安全动作”九个工具全部被 MCP 服务器直接拒绝（错误码 `MOTION_DISABLED`），**不会启动桥接、不会调用任何动作**。只读工具仍可用；其中 `lf5504_status`/`lf5504_get_protect_limits`/`lf5504_capture`/`lf5504_sine_status` 会按需启动**不带 `--allow-motion`** 的桥接（仅只读）。**mock 模式（`LF5504_MOCK=1`）不绕过运动开关与 `confirm`**，只读 mock 下动作工具同样返回 `MOTION_DISABLED`。
- **门禁检查顺序**：先检查运动开关，再检查 `confirm`。所以运动开关未启用时，即使漏传 `confirm`，得到的也是 `MOTION_DISABLED`。
- **`confirm`**：必须显式传入布尔值 `true`（JSON 的 `true`）。缺省、`false`、字符串 `"true"`、数字 `1` 都会返回 `CONFIRM_REQUIRED`，不会启动桥接或调用动作。`confirm` 只是防误触，**不是**安全认证；每次动作前仍必须确认现场安全前提。
- **启用运动开关**：先把环境变量 `LF5504_MCP_ENABLE_MOTION` 设为 `1`，再重启 MCP 服务器（通常重启 MCP 客户端即可让它重新拉起）；只改当前终端的环境变量不会影响已经启动的服务器进程。
- **只读模式下的桥接清理**：`lf5504_disconnect` 属于动作类工具，需要运动开关已启用，因此只读模式下不能调用它来结束由 `status` 等自动启动的桥接；当 MCP 客户端关闭、服务器退出（stdin EOF / 进程结束）时，服务器会自动清理桥接（尝试 `shutdown`，失败则 `safe_shutdown` 后关闭 stdin，由桥接安全收尾）。
- **参数严格校验**：所有工具都拒绝未声明的参数（`INVALID_ARGUMENT`）。无参工具请传空对象 `{}`，不要额外传 `confirm` 等字段（`stop_motion` 例外：它接受并忽略可选的 `confirm`）。

### 2. 单一会话与正弦运行期间的规则

- **单一 DoPE 会话**：桥接进程是唯一持有 DoPE 会话的进程。不要同时运行 DynamicExpert 与桥接；不要多个客户端共享同一个桥接；同一时间只允许一个正弦会话。
- **自动启动/连接**：
  - `lf5504_environment`、`lf5504_plan_check`、`lf5504_analyze_sine` **从不接触桥接**；
  - `lf5504_connect` 启动桥接、连接并初始化 DoPE（显式重连入口）；
  - `lf5504_status`、`lf5504_get_protect_limits`、`lf5504_capture`、`lf5504_sine_status` 在桥接未运行时自动启动桥接（按当前运动开关决定是否带 `--allow-motion`）；
  - `lf5504_stop_motion`、`lf5504_safe_shutdown`、`lf5504_disconnect` **不会自动启动桥接**，只作用于已存在的桥接（见各工具说明）。
  - 若桥接进程此前已意外退出，自动启动类工具会返回 `BRIDGE_EXITED`（提示现场确认并使用实体急停），需要先调用 `lf5504_connect` 重新连接。
- **正弦运行期间**（`active=true`，即 `state=sine_running` 或 `sine_holding`）：真实桥接只接受 `lf5504_status`、`lf5504_get_protect_limits`、`lf5504_sine_status`、`lf5504_stop_motion`、`lf5504_safe_shutdown`（桥接层另有 `ping`）；其余会调用桥接的工具返回 `BUSY`（包括 `lf5504_capture`、`lf5504_power`、`lf5504_pressure`、`lf5504_move_zero`、`lf5504_tare`、`lf5504_set_protect_limits`、`lf5504_start_sine`、`lf5504_disconnect`）。`lf5504_environment`、`lf5504_plan_check`、`lf5504_analyze_sine` 不接触桥接，运行中仍可调用。运行期间 `status`/`sine_status` 读取共享状态，不再直接调用 DoPE；`limits`/`tare` 为启动时缓存值（`get_protect_limits` 也返回缓存的限位）。
- **正弦会话状态（`sine_status` 的 `state`）**：

  | 状态 | 含义 |
  |---|---|
  | `idle` | 尚无正弦会话（真实桥接此时返回空，MCP 层统一归一化为字段齐全的 idle 对象；mock 同样返回 idle 对象） |
  | `sine_running` | 正弦运行中（`active=true`） |
  | `sine_holding` | 已完成周期并回 0 N，正在 `hold_seconds` 保持（`active=true`，仅 `hold_seconds>0` 时出现） |
  | `sine_complete` | 正常完成（回 0 N、保持结束如适用、已 LOW→OFF）；真实桥接与 mock 均使用此终态 |
  | `stopped_holding` | 被 `stop_motion` 停止；**保留 ON+高压**，不自动回 0，需调用方继续处理。之后即使调用 `safe_shutdown` 完成关断，`sine_status.state` 仍保持 `stopped_holding`（`active=false`） |
  | `guard_aborted` | 触发 `guard`（载荷/位移/位移变化/报警位/周期位超时/时长保护等）并已安全关断（SHalt/Halt → LOW→OFF） |
  | `shutdown` | 被 `safe_shutdown` 中止并已关断（LOW→OFF） |
  | `error` | 异常（如 `Move.DynCycles` 失败、回 0 失败、线程异常、线程启动失败）并已尝试安全关断 |

  > `sine_status` 成功结果中这些字段位于 `structuredContent` 顶层（`state`、`active`、`session_id`、`files` 等，另加 `mock`、`ok`、`tool`）；`lf5504_status` 的快照里也有 `sine` 字段（尚无会话时为 `null`）。尚无会话时 MCP 归一化的 idle 对象为：`session_id/session_dir=null`、`state="idle"`、`active=false`、`target_cycles=0`、`cycles_observed=0`、`F_N/S_mm/F_min_N/F_max_N=null`、`elapsed_s=0.0`、`guard/error=null`、`stop_requested/shutdown_requested=false`、`files={phase_csv:null, hold_csv:null, meta_json:null}`。
- 正弦结束后**不会自动恢复**先前的保护限位，也不会改动 Tare 零点；需要时请自行再次调用 `lf5504_set_protect_limits`。

### 3. `ActiveCtrl` 映射（重要）

状态中的 `active_ctrl` / `active_ctrl_name` 来自 `Data.ActiveCtrl` 的实测语义：

| `active_ctrl` | `active_ctrl_name` | 含义 |
|---:|---|---|
| `0` | `IDLE` | 空闲（无控制模式） |
| `1` | `POS` | 位置控制 |
| `2` | `LOAD` | 载荷控制 |
| 其它 | `RAW_<n>`（mock 为 `UNKNOWN`） | 未定义的原始值 |

**不要按 `DoPE.CTRL` 的 0-based 枚举（POS=0、LOAD=1）去标注 `ActiveCtrl`**——那是下发命令时使用的控制通道枚举，与状态里的 `ActiveCtrl` 不同。`lf5504_start_sine` 的前置条件要求 `active_ctrl == 2`（LOAD）；`lf5504_move_zero {"target":"load"}` 使控制器进入载荷控制，`{"target":"position"}` 进入位置控制。

### 4. 单位与字段约定

| 字段 | 单位 / 取值 | 说明 |
|---|---|---|
| `F_N` | N | 载荷读数（`SENSOR_F`） |
| `S_mm` | mm | 位移读数（`SENSOR_S`，桥接层由米换算为毫米） |
| `pos_upper_mm` / `pos_lower_mm` | mm | 位置保护限位（桥接下发 `Ctrl.Sft(POS, upper_m=mm/1000, lower_m=mm/1000, reaction)`） |
| `load_upper_n` / `load_lower_n` | N | 载荷保护限位 |
| `reaction` | `ACTION` / `STATUS` | 保护限位动作方式；`ACTION` 才在越限时触发保护动作，`STATUS` 仅状态显示 |
| `mean_n` / `amplitude_n` | N | 正弦 Offset（平均值）/ Amplitude（振幅） |
| `frequency_hz` | Hz | 正弦频率，范围 `(0, 5]` |
| `cycles` | 个完整周期 | 整数，范围 `[1, 2000]`；下发时 `HalfCycles = 2 * cycles` |
| `peak_ctrl` | `ONE` / `NONE` | 峰值控制开关；1500±1000 N 示例用 `ONE` |
| `ramp_nps` | N/s | 起始/结束斜坡（`SpeedToStart` / `SpeedToDestination`），范围 `(0, 500]` |
| `destination_n` | N | 正弦结束目标载荷，默认 `0`；需在保护限位内（距上下限至少 5 N） |
| `hold_seconds` | s | 正弦结束回 0 后的保持时间，默认 `0`，桥接范围 `[0, 3600]`；要像原厂流程那样保持约 15 分钟可传 `900` |
| `move_zero.speed` | N/s（load）/ mm/min（position） | 回零速度 |
| `guard_n` / `guard_mm` / `guard_s_mm` / `guard_delta_mm` / `timeout_s` | N / mm / mm / mm / s | 软件保护阈值与超时 |
| `capture.seconds` | s（整数） | 100 Hz 采样时长，`[1, 60]` |
| `tare` 结果 | `pos_m`（m）/ `load_N`（N） | 真实桥接 `TareGetValue` 读回字段（快照中的 `tare` 结构见附录 A） |

### 5. 返回与错误

- **成功**：`tools/call` 返回 `isError: false`、`content: [{type:"text", text}]`（格式化 JSON）与 `structuredContent`；`structuredContent` 形如 `{"ok": true, "tool": "<工具名>", ...}`，桥接返回的结果字段被合并进来。`environment` 与 `plan_check` 始终 `isError: false`，其 `ok` 字段表示检查/校验结论（可能为 `false`）。
- **失败**：`tools/call` 返回 `isError: true`，`structuredContent` 形如
  `{"ok": false, "tool": "<工具名>", "error": {"code": "...", "message": "...", "source": "...", "hint": "...", "details": {...}}}`（`source`/`hint`/`details` 视情况出现）。工具执行失败**不会**作为 JSON-RPC 错误抛出。
- **MCP 服务器侧错误码**：`CONFIRM_REQUIRED`、`MOTION_DISABLED`、`INVALID_ARGUMENT`、`NOT_CONNECTED`、`BRIDGE_EXITED`、`TIMEOUT`、`CONFIG_ERROR`、`BRIDGE_NOT_FOUND`、`BRIDGE_START_FAILED`、`ANALYZER_MISSING`、`ANALYZER_FAILED`、`ANALYZER_TIMEOUT`、`INTERNAL`。
- **桥接侧错误码（原样透传）**：`MOTION_DISABLED`、`BAD_REQUEST`、`BUSY`、`PRECONDITION`、`DOPE_ERROR`、`TIMEOUT`、`GUARD`、`NOT_CONNECTED`、`INTERNAL`。
- **出错后不要假设设备状态未变**：`move_zero` 触发 `GUARD`/`TIMEOUT`、正弦 `guard_aborted`/`error`、`safe_shutdown` 等都可能已经执行了 SHalt/Halt → LOW→OFF。出错后先用 `lf5504_status` 确认实际状态，再决定下一步；不要盲目重试动作。若桥接意外退出（`BRIDGE_EXITED`），立即现场确认设备状态并使用实体急停，再 `lf5504_connect` 重连。
- 所有涉及 DoPE 调用的错误都会写入工作目录下的 `bridge_log.txt`、`bridge_events.jsonl`、`bridge_calls.jsonl`，便于排查。
- **返回形状（真实桥接与 mock 已对齐）**：
  - `lf5504_status` / `lf5504_connect` 中的 `status`：快照字段（`drive_on`、`high_pressure`、`F_N`、`S_mm`、`active_ctrl`、`limits`、`tare`、`sine` 等）**直接位于 `structuredContent` 顶层**，并带 `bridge_state`（`connected` / `sine` / `disconnected`）与 `mock`；
  - `lf5504_sine_status`：正弦摘要字段直接位于顶层（无嵌套 `sine`），无会话时归一化为 `state:"idle"`；
  - `lf5504_get_protect_limits`：归一化为 `structuredContent.limits = {pos:{...}, load:{...}}`（桥接原始 `{pos, load}` 被收纳到 `limits` 下）；
  - 动作工具（`power`/`pressure`/`move_zero`/`tare`/`stop_motion`/`safe_shutdown`）在真实桥接中带 `snapshot`；`set_protect_limits` 返回 `limits` 与写入值（无 `snapshot`）；mock 对部分动作同步完成，可能额外给 `state`/`snapshot`（见各工具说明）。请以实际返回为准。

### 6. 运行期文件

默认目录为 `<repo>/runtime/sessions`（`LF5504_WORKDIR` 可覆盖）：

| 文件/目录 | 来源 | 内容 |
|---|---|---|
| `bridge_log.txt` | 桥接 | 诊断日志（stderr 同步输出） |
| `bridge_events.jsonl`、`bridge_calls.jsonl` | 桥接 | DoPE 事件与每次 API 调用的名称/参数/返回码/耗时 |
| `capture_YYYYMMDD_HHMMSS.csv` | `lf5504_capture` | 100 Hz 采样 CSV（mock 也生成模拟 CSV） |
| `sine_YYYYMMDD_HHMMSS[_n]/` | `lf5504_start_sine` | 正弦会话目录，见 `lf5504_start_sine`；mock 只写 `sine_meta.json`（标记 `"mock": true`），不写 100 Hz 采样 CSV |

`capture` CSV 列：`sample_seq, host_utc, host_local, host_elapsed_s, api_time_s, F_N, S_mm, Cycles, CtrlState1, CtrlState2, SafetyState, InSignals, OutSignals, ActiveCtrl, Command, Feedback, Output, state_text`。

---

## 一、只读与检查类工具（8 个）

### 1. `lf5504_environment`

- **用途**：本机环境检查——DoPE DLL 目录、桥接 exe、工作目录、串口列表、运动开关、分析脚本与可选依赖。**纯只读**：不连接 DoPE、不启动桥接、不打开串口、不执行任何动作。
- **参数**：无（传 `{}`）。
- **`confirm` / 运动开关**：不需要 / 不需要。
- **返回**（`structuredContent`）：
  - 顶层：`ok` / `ready`（无阻塞问题时为 true）、`tool`、`mock`、`motion_enabled`、`mode`（`real` / `mock`）、`summary`、`errors`、`warnings`、`checks`、`repo_root`、`workdir`、`analysis_script`、`log_target`、`server_python`、`note`。`isError` 始终为 false，`ok: false` 表示环境有阻塞问题。
  - `checks.python`（版本、解释器、最低要求 `3.10`）、`checks.platform`、`checks.mode`（`mock`、`motion_enabled`、`dope_required`、`bridge_exe_required`）；
  - `checks.dope_dir`：**仅真实模式**检查 `DoPE10Net.dll`、`DoPE10.dll`、`netstandard.dll` 是否存在（不检查其它原生依赖），mock 模式跳过；
  - `checks.bridge_exe`：仅真实模式检查 exe 是否存在，mock 跳过；
  - `checks.workdir`：是否存在、是否可写（不存在时检查最近的现有上级目录是否可写）；
  - `checks.serial_ports`：只读枚举串口（Windows 读注册表 `SERIALCOMM`），仅供参考；**不打开串口**；泵站 PLC 不在本 MCP 控制范围；
  - `checks.analysis`：分析脚本是否存在、numpy / Pillow 是否可导入（可选依赖）；
  - `checks.runtime`：桥接是否正在运行、ready 信息、mock、日志目标。
  - `errors` 例：`DOPE_DIR_NOT_SET`、`DOPE_DIR_NOT_FOUND`、`DOPE_DLL_MISSING`、`BRIDGE_EXE_NOT_FOUND`、`PYTHON_TOO_OLD`、`WORKDIR_NOT_WRITABLE` / `WORKDIR_NOT_DIRECTORY`；`warnings` 例：`MOTION_DISABLED`（只读模式的正常提示）、`MOCK_MODE`、`ANALYZER_DEPS_MISSING`、`ANALYZER_SCRIPT_MISSING`、`NO_SERIAL_PORT`、`SERIAL_PORT_SCAN_FAILED`。
- **前置条件与说明**：无。检查结果只反映本机软件环境，**不代表油压正常、网线已连接或现场安全**。发现 DLL 缺失、桥接 exe 未构建等问题时，按 README“故障排查”处理。

### 2. `lf5504_plan_check`

- **用途**：离线校验正弦方案参数与保护限位是否矛盾；不连接设备，不产生任何动作。纯计算。
- **参数**：正弦参数（必填 `mean_n`、`amplitude_n`、`frequency_hz`、`cycles`、`peak_ctrl`，可选 `ramp_nps`、`stiffness_n_per_mm`）加一个**必填的嵌套对象 `limits`**（`pos_upper_mm`、`pos_lower_mm`、`load_upper_n`、`load_lower_n`，可选 `reaction`）。不接受的字段（包括 `confirm`）会被 `INVALID_ARGUMENT` 拒绝。[config/sine_plan.example.json](../config/sine_plan.example.json) 可**直接**作为本工具的 `arguments`。

  | 参数 | 类型 | 必填 | 默认 | 说明 |
  |---|---|---:|---|---|
  | `mean_n` | number | 是 | — | 正弦平均值（Offset），N |
  | `amplitude_n` | number | 是 | — | 正弦振幅，N（> 0） |
  | `frequency_hz` | number | 是 | — | 正弦频率，Hz（`0 < f ≤ 5`） |
  | `cycles` | integer | 是 | — | 完整周期数（`1..2000`，必须是整数） |
  | `peak_ctrl` | string | 是 | — | 必须显式给出 `"ONE"` 或 `"NONE"` |
  | `ramp_nps` | number | 否 | `100` | 起始/结束斜坡，N/s（`0 < ramp ≤ 500`） |
  | `limits` | object | 是 | — | 保护限位对象，字段见下 |
  | `limits.pos_upper_mm` | number | 是 | — | 位置保护上限，mm（> 0 且大于下限） |
  | `limits.pos_lower_mm` | number | 是 | — | 位置保护下限，mm（< 0 且小于上限） |
  | `limits.load_upper_n` | number | 是 | — | 载荷保护上限，N（> 0 且大于下限） |
  | `limits.load_lower_n` | number | 是 | — | 载荷保护下限，N（< 0 且小于上限） |
  | `limits.reaction` | string | 否（建议给出） | — | `"ACTION"` 或 `"STATUS"`。**未提供只产生 warning**；为 `STATUS` 则报错（`REACTION_NOT_ACTION`）；`ACTION` 才无异议 |
  | `stiffness_n_per_mm` | number | 否 | — | 可选线性刚度估计，N/mm（> 0）；仅用于位移估算警告（`dS ≈ dF/k`），不替代实测 |

- **`confirm` / 运动开关**：不需要 / 不需要。
- **返回**：`{ok, errors: [...], warnings: [...], computed: {...}}`（`isError` 始终为 false；`ok=false` 表示有 errors）。
  - `errors` / `warnings` 每项形如 `{code, message, field?}`。非法参数值会被收集到 `errors`，不会抛异常；类型不对（如字符串数字）会报 `INVALID_NUMBER` / `INVALID_INTEGER`。
  - 常见 `errors`：`MISSING_REQUIRED`、`INVALID_NUMBER`、`INVALID_INTEGER`、`PEAK_CTRL_INVALID`、`AMPLITUDE_RANGE`、`FREQUENCY_RANGE`、`CYCLES_RANGE`、`RAMP_RANGE`、`STIFFNESS_RANGE`、`FORCE_RANGE`（`|mean|+amp > 50000 N`）、`LIMITS_INVALID`、`UNKNOWN_LIMIT_FIELD`、`LIMIT_ORDER`、`POS_LIMITS_NOT_CROSS_ZERO`、`LOAD_LIMITS_NOT_CROSS_ZERO`、`POS_LIMIT_RANGE`（POS 限位超出 ±75 mm）、`LOAD_LIMIT_RANGE`（LOAD 限位超出 ±55000 N）、`LOAD_UPPER_COVERAGE`、`LOAD_LOWER_COVERAGE`、`REACTION_NOT_ACTION`、`REACTION_INVALID`。
  - 常见 `warnings`：`REACTION_NOT_SPECIFIED`、`STIFFNESS_POS_UPPER` / `STIFFNESS_POS_LOWER`（按刚度线性估算位移超出 POS 限位）、`DEFAULT_GUARD_RANGE`（缺省 `guard_n` 公式结果 > 60000 N；`start_sine` 时须显式传 `guard_n` 且满足 `> |mean|+amp+20`、`<= 60000`）。warning 不影响 `ok`。
  - `computed`：`waveform_low_n`、`waveform_high_n`、`load_upper_required_n`、`load_lower_required_n`、`default_guard_n`、`cycle_period_s`、`estimated_sine_duration_s`、`limits`、`effective_params`；给出刚度时还有 `displacement_amplitude_mm`、`estimated_max_displacement_mm`、`estimated_min_displacement_mm`、`estimated_peak_abs_displacement_mm`、`stiffness_basis`。
- **校验规则**：振幅 > 0；`0 < frequency_hz ≤ 5`；`1 ≤ cycles ≤ 2000`；`0 < ramp_nps ≤ 500`；`peak_ctrl ∈ {ONE, NONE}`；`stiffness_n_per_mm`（如给出）> 0；`|mean_n| + amplitude_n ≤ 50000`（`FORCE_RANGE`）；POS 上下限在 ±75 mm 内（`POS_LIMIT_RANGE`）、LOAD 上下限在 ±55000 N 内（`LOAD_LIMIT_RANGE`）；POS 与 LOAD 的上下限必须 `upper > lower` 且跨 0（`lower < 0 < upper`）；`limits.reaction` 不能是 `STATUS`；载荷覆盖（**严格不等式**）：`load_upper_n > max(0, mean_n + amplitude_n) + 20`、`load_lower_n < min(0, mean_n − amplitude_n) − 10`。例如 1500±1000 N 时要求上限 `> 2520 N`、下限 `< −10 N`，模板中的 `3000 / −200 N` 满足。若缺省 `guard_n`（`max(|mean|+2.2*amp+100, 3200)`）超过 60000 N，则给出 `DEFAULT_GUARD_RANGE` warning（此时 `start_sine` 必须显式提供满足 `> |mean|+amp+20` 且 `<= 60000` 的 `guard_n`）。
- **前置条件与说明**：无，不连接设备、不产生动作。它是提交前的软件预检，**不替代** `lf5504_start_sine` 在设备侧的前置条件检查与现场确认。注意：本工具不检查当前读数是否在限位内（由 `lf5504_set_protect_limits` / `lf5504_start_sine` 在设备侧校验）；`limits.reaction` 缺失只会产生 warning，因此预检 `ok: true` 并不保证设备已按 `ACTION` 设置限位——仍需实际 `lf5504_set_protect_limits ... "reaction":"ACTION"` 并由 `start_sine` 回读确认。

### 3. `lf5504_connect`

- **用途**：启动桥接子进程（`DoPEBridge.exe --out <LF5504_WORKDIR> --dope-dir <LF5504_DOPE_DIR> [--allow-motion]`），等待桥接完成 DoPE 连接与初始化并返回 ready；然后读取一次 status。**不使能、不上电、不执行动作**；`--allow-motion` 只在 `LF5504_MCP_ENABLE_MOTION=1` 时传入。
- **参数**：无（传 `{}`）。
- **`confirm` / 运动开关**：不需要 / 不需要。
- **返回**：`{ok:true, tool, mock, motion_enabled, bridge: {event:"ready", protocol:"lf5504-bridge/0.1", version, allow_motion, out, rate, ...}, status: {...}}`。`status` 为桥接 status 结果（状态快照字段直接位于其中，并带 `bridge_state`，即 `connected` / `sine`）。若桥接已运行且就绪，直接复用现有会话并返回 ready；若桥接此前已退出，则重新启动。
- **前置条件与说明**：真实模式需要可用的 DoPE 运行库目录（`LF5504_DOPE_DIR`）与 `DoPEBridge.exe`（`LF5504_BRIDGE_EXE` 或默认 `bridge/bin/DoPEBridge.exe`）；mock 模式（`LF5504_MOCK=1`）使用内置模拟桥接，不需要 DLL/exe。不要同时运行 DynamicExpert；启动失败时读取错误文本（`BRIDGE_NOT_FOUND`、`BRIDGE_START_FAILED`、`DOPE_ERROR`、`NOT_CONNECTED` 等）与工作目录下 `bridge_log.txt`。**连接成功不等于设备可联机**：真实桥接在连接阶段会实际打开 EDC；若网线不在位/控制器未就绪会失败（本机最近一次即因网线不在本机而报 `Cannot open EDC by FunctionId`）。

### 4. `lf5504_status`

- **用途**：读取当前状态快照；未连接时自动启动桥接并连接（只读，不使能）。正弦运行中读取线程共享状态，不直接调用 DoPE。
- **参数**：无（传 `{}`）。
- **`confirm` / 运动开关**：不需要 / 不需要。
- **返回**：`{ok:true, tool, mock, ...状态快照字段（见附录 A）..., bridge_state: "connected" | "sine" | "disconnected"}`。快照字段（`drive_on`、`high_pressure`、`F_N`、`S_mm`、`active_ctrl`、`limits`、`tare`、`sine_active`、`sine` 等）直接位于 `structuredContent` 顶层；`sine` 为当前/最近正弦摘要（尚无会话时为 `null`）。
- **前置条件与说明**：无（自动连接；若桥接此前已意外退出则返回 `BRIDGE_EXITED`，需先 `lf5504_connect`）。**`high_pressure: true` 仅表示 EDC 高压位，不能证明液压泵站已供压**；真机只读状态验证目前仍待网线回到本机后补做。

### 5. `lf5504_get_protect_limits`

- **用途**：读取 POS/LOAD 当前保护限位（软端上限/下限、reaction 数值与名称）。自动启动桥接（只读）。
- **参数**：无（传 `{}`）。
- **`confirm` / 运动开关**：不需要 / 不需要。
- **返回**：`{ok:true, tool, mock, limits: {pos: {...}, load: {...}}}`。
  - `pos`：`upper_m`、`lower_m`、`upper_mm`、`lower_mm`、`reaction`、`reaction_name`；
  - `load`：`upper_n`、`lower_n`、`reaction`、`reaction_name`。
  - `reaction_name` 为 `ACTION` 才满足 `start_sine` 的保护限位要求。
- **前置条件与说明**：只读，不修改限位。**正弦运行中**返回启动时缓存的限位（桥接不再调用 DoPE）；`status` 快照中的 `limits` 同样是缓存值。正弦结束、桥接空闲后恢复为实时读回。

### 6. `lf5504_capture`

- **用途**：以 100 Hz 采样 `seconds` 秒，写入 CSV 并返回统计（F 的最小/最大/均值，S 的最小/最大，周期计数首尾）；用于只读观察。不使能、不运动。**正弦运行中返回 `BUSY`。**
- **参数**：

  | 参数 | 类型 | 必填 | 默认 | 说明 |
  |---|---|---:|---|---|
  | `seconds` | number | 是 | — | 采样时长，范围 `[1, 60]`（秒），**允许小数**（桥接按秒计时，100 Hz 采样） |

- **`confirm` / 运动开关**：不需要 / 不需要。
- **返回**：`{ok:true, tool, mock, seconds, file, samples, other_errors, F_min_N, F_max_N, F_mean_N, S_min_mm, S_max_mm, cycles_first, cycles_last}`。`file` 为 CSV 绝对路径，文件直接位于 `LF5504_WORKDIR`，文件名 `capture_YYYYMMDD_HHMMSS.csv`（mock 为模拟样本）。CSV 列见“通用约定 6”。
- **前置条件与说明**：只读采样，需要可用的桥接（自动启动/连接）。正弦运行中返回 `BUSY`。采样期间不要同时发起其它会调用 DoPE 的操作（单一桥接会话）。

### 7. `lf5504_sine_status`

- **用途**：查询当前/最近一次正弦会话状态，不修改任何状态；可在正弦运行中调用。
- **参数**：无（传 `{}`）。
- **`confirm` / 运动开关**：不需要 / 不需要。
- **返回**：`{ok:true, tool, mock, ...}`，正弦字段直接位于 `structuredContent` 顶层（无嵌套 `sine` 包装）；尚无会话时 MCP 归一化为 `state:"idle"` 的完整对象（字段见“通用约定 2”的说明）。字段：

  | 字段 | 说明 |
  |---|---|
  | `session_id`、`session_dir` | 会话标识与输出目录（无会话时为 `null`） |
  | `state` | 见“通用约定 2”的状态取值 |
  | `active` | 正弦后台线程是否仍在运行 |
  | `target_cycles` / `cycles_observed` | 目标周期数 / 已观察到的周期增量 |
  | `F_N`、`S_mm` | 当前（或结束时）的载荷/位移 |
  | `F_min_N`、`F_max_N` | 本次正弦过程中记录到的 F 最小值/最大值 |
  | `elapsed_s` | 自启动起经过的秒数 |
  | `guard`、`error` | guard 触发描述 / 错误描述（无则为 `null`） |
  | `stop_requested`、`shutdown_requested` | 是否收到过停止/关断请求 |
  | `files` | `{phase_csv, hold_csv, meta_json}` 路径（`hold_csv` 在 `hold_seconds>0` 时存在；无会话时为 `null`） |

- **前置条件与说明**：自动启动桥接（只读；若桥接此前已退出返回 `BRIDGE_EXITED`，需先 `lf5504_connect`）。`state=sine_complete` 表示正弦流程正常结束并已 LOW→OFF，**不表示试样已取下或桥接已断开**；仍需 `lf5504_disconnect`（需运动开关已启用）或退出 MCP 服务器完成清理。`status` 快照中的 `sine` 字段为同一摘要（尚无会话时为 `null`）。

### 8. `lf5504_analyze_sine`

- **用途**：调用 `analysis/analyze_sine.py <session_dir>` 对正弦会话目录生成曲线图与摘要（需要运行 MCP 服务器的同一个 Python 已安装 **numpy + Pillow**）；不连接设备、不产生动作。
- **参数**：

  | 参数 | 类型 | 必填 | 说明 |
  |---|---|---:|---|
  | `session_dir` | string | 是 | 正弦会话目录（`lf5504_start_sine` 返回的 `session_dir`，或 `LF5504_WORKDIR` 下的 `sine_YYYYMMDD_HHMMSS[_n]`）。相对路径按**仓库根目录**解析，支持 `~`/环境变量展开 |

- **`confirm` / 运动开关**：不需要 / 不需要。
- **返回**：`{ok:true, tool, session_dir, analyzer, python, returncode: 0, analysis_complete, summary, stdout, stderr, files, files_note, warnings, note}`。
  - `python` 为运行 MCP 服务器的解释器（脚本用 `sys.executable` 启动）；`files` 为 `session_dir` 当前**顶层文件列表**（含输入 CSV 等，不是仅本次产物；`files_note` 会说明）；`stdout`/`stderr` 为脚本输出（截断后）。
  - `summary` 从脚本 stdout 末尾的 JSON 块提取（脚本先打印 `ANALYSIS DONE -> <dir>` 再打印 JSON）；若没有可解析的 JSON 尾部则为 `null`。
  - `analysis_complete: false` + `warnings`（`code: "ANALYSIS_INCOMPLETE"`）：脚本退出码为 0 但输出包含 `NO SINUSOIDAL SEGMENT` 或 `NO ACTIVE CYCLES`（未生成曲线/摘要）；此时工具仍 `ok:true`，请检查 `stdout` 与 `files`。
  - 分析脚本默认把产物写入 `session_dir`（本工具不传 `--out`）：`sine_analysis.json`、`sine_analysis.md`、`sine_cycle_peaks.csv`（检测到峰谷时）以及 `sine_waveform_force_time.png`、`sine_waveform_force_time_zoom.png`、`sine_position_time.png`、`sine_peak_valley_vs_cycle.png`、`sine_hysteresis_force_position.png`。
- **错误与注意**：
  - 分析脚本缺失 → `ANALYZER_MISSING`；依赖缺失或脚本以非零码退出 → `ANALYZER_FAILED`（`details` 带 `returncode`、`stdout_tail`、`stderr_tail`，`hint` 会提示安装 `numpy Pillow` 或检查会话目录）；运行超过 300 s → `ANALYZER_TIMEOUT`。分析失败不影响核心工具与服务器继续运行。
  - **脚本只在合成正弦数据上验证过，尚未用于真实正弦数据**。脚本只分析 `segment == "05_sine"` 的样本；若该段少于 10 行或未观察到 `CYCLES_ACTIVE`（`CtrlState2` 的 0x400 位），脚本会打印提示并以退出码 0 结束、**不生成任何图表/摘要**；MCP 会给出 `analysis_complete:false` 与 warning，请检查 `stdout` 与 `files`。
  - **mock 会话不能用于出图**：mock 只写 `sine_meta.json`（`"mock": true`），没有 `sine_phase_samples.csv`，脚本会报 `missing ...` 并以非零码退出，工具返回 `ANALYZER_FAILED`。出图分析需要真实桥接产生的正弦会话。
  - 可在 `disconnect` 前后离线执行；建议会话完成后执行。

---

## 二、动作类工具（9 个）

> **以下所有工具都涉及真实设备动作，调用前必须确认**：现场人员同意并到场、泵站已由现场/原配电脑启动到 ON+HIGH 且油压正常、试样与夹具正确安装、运动范围内无人无障碍、实体急停可用、保护限位合理。`LF5504_MCP_ENABLE_MOTION=1` 与 `confirm: true` 只是软件门禁，不替代上述确认。**液压泵站不在本 MCP 控制范围。**

### 9. `lf5504_power`

- **用途**：控制器 ON（使能，`Move.On`）或 OFF（安全断电语义：若高压位存在先 `IOHighPressureSet(false)`，再 `Move.Off()`）。**ON 可能使作动器动作。**
- **参数**：

  | 参数 | 类型 | 必填 | 说明 |
  |---|---|---:|---|
  | `action` | string | 是 | `"on"`（使能）或 `"off"`（先低压再 OFF） |
  | `confirm` | boolean | 是 | 必须为 `true` |

- **`confirm` / 运动开关**：**需要** / **需要**。
- **返回**：`{ok:true, tool, mock, action, snapshot: {...}, ...}`。`snapshot` 为操作后的状态快照；若本来就处于目标状态，会带 `already_on: true` 或 `already_off: true`。
- **前置条件与行为**：
  - `on`：若已使能且无 UP/DOWN 运动、无安全报警，直接返回 `already_on`；否则要求控制器处于安全空闲（`SafetyState==0`、`CtrlState2==0`、无模块错误），调用 `Move.On()`，随后确认 `DRIVE_ENABLE` 输出（若未使能且 `DRIVE_NOT_READY` 输入有效则报 `DOPE_ERROR` 并附状态文本）。`on` 前请确认急停可用、人员远离、保护限位合理。
  - `off`：若不在使能/高压位/驱动输出状态则返回 `already_off`；否则执行安全断电（低压 → `Move.Off()`）。
  - **正弦运行中 `on`/`off` 返回 `BUSY`**（正弦结束/停止流程会自动 LOW→OFF；需要中止请用 `safe_shutdown` 或 `stop_motion`）。
  - 失败后不要继续运动；先查看状态与 `bridge_log.txt`。

### 10. `lf5504_pressure`

- **用途**：切换 EDC 高压 / 低压（`IOHighPressureSet(true|false)`）。
- **参数**：

  | 参数 | 类型 | 必填 | 说明 |
  |---|---|---:|---|
  | `mode` | string | 是 | `"high"`（高压）或 `"low"`（低压，保持使能状态） |
  | `confirm` | boolean | 是 | 必须为 `true` |

- **`confirm` / 运动开关**：**需要** / **需要**。
- **返回**：`{ok:true, tool, mock, mode, snapshot: {...}, ...}`（已是目标状态时可能带 `already: true`）。
- **前置条件与行为**：
  - `high`：要求驱动已 ON（`drive_on`），否则返回 `PRECONDITION`；调用后必须确认 `CtrlState2 HIGH_PRESSURE` 位与目标一致，否则报 `DOPE_ERROR`。
  - `low`：关闭高压位并确认（`drive_on` 保持）；带载时切低压可能引起载荷突变，常规关断请优先用 `lf5504_safe_shutdown`。
  - 正弦运行中 `high`/`low` 返回 `BUSY`。
  - **重要**：`high` 只切换 EDC 高压位，**不会启动液压泵站**；仅 EDC 高压位正常但无实际油压时，载荷不会响应（本机已实测 4 次）。泵站需由现场/原配电脑另行启动到 ON+HIGH 并确认油压。

### 11. `lf5504_move_zero`

- **用途**：把实际载荷回 0 N（`load`，载荷控制）或把位移回 0 mm（`position`，位置控制）；带回零速度、保护阈值与超时，失败时自动停止并 LOW→OFF。
- **参数**：

  | 参数 | 类型 | 必填 | 默认 | 说明 |
  |---|---|---:|---|---|---|
  | `target` | string | 是 | — | `"load"`（回 0 N，进入 LOAD 控制）或 `"position"`（回 0 mm，进入 POS 控制） |
  | `speed` | number | 否 | load：`50` N/s；position：`1000` mm/min | 回零速度（> 0）。MCP 层与桥接均限制：load `(0, 500]` N/s；position `(0, 6000]` mm/min（内部换算为 m/s 下发）；超界返回 `INVALID_ARGUMENT` |
  | `guard_n` | number | 否 | load：`max(3200, |起始 F|+500)`；position：`5000` | 载荷保护阈值（N，> 0）；load 模式下桥接还会保证不小于 `|起始 F|+100` |
  | `guard_mm` | number | 否 | `75` | 位置保护阈值（mm，> 0），仅 `position` 使用 |
  | `timeout_s` | number | 否 | 桥接决定：`min(180, max(10, |起始值|/speed + 10))` | 超时（s，> 0）；MCP 层限制 `(0, 300]`（超界 `INVALID_ARGUMENT`） |
  | `confirm` | boolean | 是 | — | 必须为 `true` |

- **`confirm` / 运动开关**：**需要** / **需要**。
- **返回**：`{ok:true, tool, mock, target, F_N, S_mm, elapsed_s, snapshot: {...}}`（真实桥接与 mock 同形）。
- **前置条件**（不满足返回 `PRECONDITION` 或 `BAD_REQUEST`）：
  - 驱动已 ON、**高压位存在**（按标准流程 ON→HIGH 之后调用）；
  - 正弦运行中返回 `BUSY`；控制器报告正在运动（UP/DOWN 位）时拒绝；
  - `load`：默认 50 N/s 回 0 N，使控制器进入载荷控制（`ActiveCtrl=2`）；`position`：进入位置控制（`ActiveCtrl=1`）。
  - **位置回零只应在装样前进行**；本机当前试样已装，除非现场确认，不要对已装试样做位置方向运动。
- **完成判据与安全行为**：
  - `load`：`|F| ≤ 3 N` 连续两次 50 ms 轮询即完成；`position`：`|S| ≤ 1 mm` 连续两次完成。
  - 失败触发：load 的 `|F| > guard_n`、`|S| > 74 mm`、任一报警位（`CTRL2.ERROR`、`SafetyState≠0`、模块错误、上下限状态位）；position 的 `|F| > guard_n`、`|S| > guard_mm`、任一报警位；或超时。触发后桥接尝试 `Move.SHalt`（失败回退 `Move.Halt(CTRL.LOAD)`），随后 LOW→OFF，并返回 `GUARD` / `TIMEOUT` 错误（错误文本包含当时 F/S 与 “drive was safely turned LOW/OFF”）。
  - 请求超时：MCP 侧对桥接的等待时间为 `timeout_s + 30 s`（未给 `timeout_s` 时 150 s）。
  - **本机实测教训**：无实际油压时 `load` 回零会停在约 +310~320 N、S≈−0.23 mm，约 18 s 后因超时/保护中止并自动 LOW→OFF；此时先检查泵站油压，不要盲目重试。2026-12-27 15:54 探针在油压正常时曾用 `Move.Pos(LOAD, 50 N/s, 0)` 约 11 s 把载荷从 −549 N 回到 0（探针，不是 MCP 桥接路径）。

### 12. `lf5504_tare`

- **用途**：位移/载荷 Tare 清零（等价于原厂 `[V]` → 清零面板勾选“位移/载荷”复选框）；也支持取消清零。
- **参数**：

  | 参数 | 类型 | 必填 | 默认 | 说明 |
  |---|---|---:|---|---|
  | `sensor` | string | 是 | — | `"pos"`（位移，`SENSOR_S`）、`"load"`（载荷，`SENSOR_F`）或 `"both"` |
  | `enable` | boolean | 否 | `true` | `true`=清零；`false`=取消清零（恢复 Tare 偏移）。可省略，默认 `true`（与桥接默认一致；仍建议显式给出） |
  | `confirm` | boolean | 是 | — | 必须为 `true` |

- **`confirm` / 运动开关**：**需要** / **需要**。
- **返回**：`{ok:true, tool, mock, sensor, enable, tare: {pos_m, load_N}, F_N, S_mm, limits: {pos, load}, snapshot: {...}}`（`TareGetValue` 读取失败时对应值可能为 `null`）。
- **前置条件与行为**：
  - 正弦运行中返回 `BUSY`；`sensor` 非法在 MCP 层即被拒（`INVALID_ARGUMENT`）。
  - `pos` → `Tare(SENSOR_S, enable)`；`load` → `Tare(SENSOR_F, enable)`；`both` 先位移、后载荷（与原厂勾选顺序及标准流程一致；内部两步间隔约 250 ms）。
  - 标准流程把它放在“实际载荷回 0 N”之后、“设置保护限位”之前：**Tare 会平移保护限位的软端数值**（空闲测试已验证），若先设限位再 Tare，限位会被平移。`enable:false` 取消清零时读数与软端会恢复（空闲测试验证）。
  - 本机当前试样已装：不要为了“归零”而先做位置运动。

### 13. `lf5504_set_protect_limits`

- **用途**：设置 POS/LOAD 保护限位（软端上限/下限与 `reaction`），写入后**回读验证**并返回；对应原厂“保护限位”页右侧的发送/生效方框（`Ctrl.Sft`，`reaction=ACTION`）。
- **参数**：

  | 参数 | 类型 | 必填 | 默认 | 说明 |
  |---|---|---:|---|---|
  | `pos_upper_mm` | number | 是 | — | 位置上限，mm（必须 > 0 且在 +75 mm 内） |
  | `pos_lower_mm` | number | 是 | — | 位置下限，mm（必须 < 0 且不低于 −75 mm） |
  | `load_upper_n` | number | 是 | — | 载荷上限，N（必须 > 0 且不超过 +55000 N） |
  | `load_lower_n` | number | 是 | — | 载荷下限，N（必须 < 0 且不低于 −55000 N） |
  | `reaction` | string | 否 | `"ACTION"` | `"ACTION"`（越限触发保护动作，正弦启动要求）或 `"STATUS"`（仅状态显示）。可省略，默认 `"ACTION"`（与桥接默认一致；仍建议显式给出） |
  | `confirm` | boolean | 是 | — | 必须为 `true` |

- **`confirm` / 运动开关**：**需要** / **需要**。
- **返回**：`{ok:true, tool, mock, limits: {pos, load}, pos_upper_mm, pos_lower_mm, load_upper_n, load_lower_n, reaction}`。`limits` 为回读值；`ok` 恒为 true（失败走错误返回）。不包含 `snapshot`。
- **校验规则**（MCP 层与桥接层双重校验）：
  - 四个限位值必须为有限数字、必填；`reaction` 只能是 `ACTION` 或 `STATUS`。
  - MCP 层静态检查（不通过返回 `INVALID_ARGUMENT`，不会启动桥接）：`pos_upper_mm > pos_lower_mm`、`load_upper_n > load_lower_n`；POS 跨 0（`upper > 0 > lower`）且在 ±75 mm 内；LOAD 跨 0（`upper > 0 > lower`）且在 ±55000 N 内。
  - 桥接层检查：POS 在 ±75 mm 内、LOAD 在 ±55000 N 内；当前 `S_mm`、`F_N` 必须严格位于新限位之内（不满足为 `PRECONDITION`；参数非法为 `BAD_REQUEST`）。
  - 写入 `Ctrl.Sft(POS, upper_m, lower_m, reaction)` 与 `Ctrl.Sft(LOAD, upper, lower, reaction)` 后立即回读：POS 容差 1e-6 m、LOAD 容差 0.5 N、`reaction` 必须一致；不一致时尝试回滚到写入前的值，并返回 `DOPE_ERROR`（文本含 `posOk=... loadOk=...` 与 `rollback attempted`）。
  - 正弦运行中返回 `BUSY`。
- **前置条件与说明**：
  - 标准流程：ON → HIGH → 回 0 N → Tare 清零 → **再调用本工具** → 读取确认 → `start_sine`。
  - **`reaction` 必须为 `ACTION`** 才满足 `start_sine` 的前置条件；`STATUS` 只做显示，不触发保护动作。
  - 1500±1000 N 示例建议：POS `+1.0 / −1.0 mm`、LOAD `+3000 / −200 N`、`ACTION`。`start_sine` 还会检查：LOAD 上限至少高于 `max(0, mean+amp)` 20 N、下限至少低于 `min(0, mean−amp)` 10 N，且 `destination_n` 距上下限至少 5 N。
  - 本版本正弦结束后不会自动恢复旧的保护限位；如需恢复，请在安全状态下自行重新设置（注意 Tare 平移后的数值）。

### 14. `lf5504_start_sine`

- **用途**：**异步**启动正弦载荷试验：后台线程调用 DoPE `Move.DynCycles`（SINE / LOAD），以 100 Hz 记录阶段样本、元数据与事件，并监测周期完成与 `guard`；调用立即返回会话信息。本版本**不使用**原厂 `.m_lcf` 方案文件与 UI“运行”按钮。
- **参数**：

  | 参数 | 类型 | 必填 | 默认 | 说明 |
  |---|---|---:|---|---|---|
  | `mean_n` | number | 是 | — | 平均值 / Offset，N |
  | `amplitude_n` | number | 是 | — | 振幅，N（> 0；桥接还要求 `|mean|+amp ≤ 50000`） |
  | `frequency_hz` | number | 是 | — | 频率，Hz（`0 < f ≤ 5`；100 Hz 记录） |
  | `cycles` | integer | 是 | — | 完整周期数（整数，`1..2000`；下发 `HalfCycles=2*cycles`） |
  | `peak_ctrl` | string | 否 | `"ONE"` | 峰值控制 `"ONE"` / `"NONE"`。可省略，默认 `"ONE"`（MCP 层与桥接默认一致；仍建议显式给出） |
  | `ramp_nps` | number | 否 | `100` | 起始/结束斜坡，N/s（`0 < ramp ≤ 500`） |
  | `destination_n` | number | 否 | `0` | 结束目标载荷，N（必须距保护限位上下限至少 5 N，由桥接校验） |
  | `guard_n` | number | 否 | `max(|mean|+2.2*amp+100, 3200)` | 载荷保护阈值（N）；显式给出时须 `> |mean|+amp+20` 且 `<= 60000`；缺省按公式计算，**若公式值 > 60000 则必须显式传入合法的 `guard_n`（否则 MCP 层返回 `INVALID_ARGUMENT`）** |
  | `guard_s_mm` | number | 否 | `5` | `|S|` 保护阈值（mm，> 0） |
  | `guard_delta_mm` | number | 否 | `3` | 相对启动前位移变化 `|S−S_pre|` 保护阈值（mm，> 0） |
  | `hold_seconds` | number | 否 | `0` | 正弦完成并回 0 N 后的保持时间（s，范围 `[0, 3600]`）。`0`=立即 LOW→OFF；要像原厂流程保持约 15 分钟请传 `900` |
  | `confirm` | boolean | 是 | — | 必须为 `true` |

- **`confirm` / 运动开关**：**需要** / **需要**。
- **返回**：`{ok:true, tool, mock, session_id, session_dir, state: "sine_running", params: {mean_n, amplitude_n, frequency_hz, cycles, peak_ctrl, ramp_nps, destination_n, hold_seconds, guard_n, guard_s_mm, guard_delta_mm}}`（`params` 为实际采用的参数，含由桥接解析出的默认值；`peak_ctrl` 即使省略也会在 `params` 中给出解析后的值）。
- **MCP 层与桥接层的校验分工**：MCP 层先做参数范围校验，失败返回 `isError:true`、`error.code="INVALID_ARGUMENT"`，不会启动桥接（`amplitude_n>0`、`0<frequency_hz≤5`、`cycles` 为整数且 `1..2000`、`0<ramp_nps≤500`、`hold_seconds` 在 `[0,3600]`、`guard_s_mm>0`、`guard_delta_mm>0`、`guard_n>0 且 ≤60000` 且（如给出）`> |mean|+amp+20`、`|mean|+amp ≤ 50000`、缺省 `guard_n` 公式值 `≤ 60000`）；桥接对设备状态/限位/当前读数的前置条件检查失败则保留 `PRECONDITION` / `BAD_REQUEST` / `BUSY`。
- **前置条件（任一不满足都会拒绝；返回 `PRECONDITION` / `BAD_REQUEST` / `BUSY` / `INVALID_ARGUMENT`）**：
  1. 没有其它正弦会话在运行（正弦运行中再次调用 → `BUSY`；MCP 层先做基本范围校验）；
  2. 驱动已 ON；EDC 高压位存在；
  3. `ActiveCtrl == 2`（**载荷控制**；按 `Data.ActiveCtrl` 的 0=空闲、1=位置、2=载荷映射，不是 `DoPE.CTRL` 的 0-based 枚举）——标准流程中由 `lf5504_move_zero {"target":"load"}` 进入载荷控制；
  4. 当前 `|F| ≤ 20 N`；
  5. 保护限位回读成功；**POS 与 LOAD 的 `reaction` 均为 `ACTION`**；当前 F/S 严格在限位内；POS 跨 0 且在 ±75 mm 内；LOAD 跨 0 且在 ±55000 N 内；
  6. `load_upper > max(0, mean+amp) + 20 N`；`load_lower < min(0, mean−amp) − 10 N`（MCP 预检、mock 与真实桥接均为严格不等式，恰好等于会被拒绝）；`destination_n` 距上下限至少 5 N；
  7. 参数范围合法：`amplitude_n > 0`、`0 < frequency_hz ≤ 5`、`1 ≤ cycles ≤ 2000`、`0 < ramp_nps ≤ 500`、`0 ≤ hold_seconds ≤ 3600`、`guard_s_mm > 0`、`guard_delta_mm > 0`、`|mean|+amp ≤ 50000`、`guard_n > |mean|+amp+20`、`guard_n ≤ 60000`（显式给出时；缺省按 `max(|mean|+2.2*amp+100, 3200)`，且该默认值必须 ≤ 60000，否则须显式给出）；
  8. **现场前提**：泵站 ON+HIGH 且**实际油压正常**、试样/夹具就绪、急停可用、现场人员同意。软件只检查 EDC 高压位，不保证实际油压。
- **下发的 DoPE 调用**：
  `Move.DynCycles(SINE, RelativeDestination=false, PeakCtrl=ONE/NONE, LOAD, false, SpeedToStart=ramp_nps, Offset=mean_n, Amplitude=amplitude_n, HaltAt…=0, Frequency=frequency_hz, HalfCycles=2*cycles, SpeedToDestination=ramp_nps, Destination=destination_n, Sweeps=OFF, Superposition=OFF, Bimodal=CTRL_OFF, SENSOR_F, 0, 0, 1, …)`。
- **后台行为**：
  - 启动时缓存保护限位与 Tare 值，创建会话目录 `<LF5504_WORKDIR>/sine_YYYYMMDD_HHMMSS[_n]/`；
  - 100 Hz 写入 `sine_phase_samples.csv`（`segment` 取值：`05_sine` 为 DynCycles 运行段；`06_after_sine_return` 为周期完成后等待自然回 0 的段；若需主动回 0 则为 `07_after_sine_to_zero`）；`hold_seconds>0` 时额外写 `sine_hold_samples.csv`；同时写 `sine_calls.jsonl`、`sine_events.jsonl` 与（结束时）`sine_meta.json`；
  - 监测：`CYCLES_ACTIVE` 位（`CtrlState2` 0x400）、周期增量、载荷 `|F| > guard_n`、`|S| > guard_s_mm`、`|S−S_pre| > guard_delta_mm`、`CTRL2.ERROR`、`SafetyState≠0`、模块错误、上下限状态位、`InSignals ≠ 0`、`CYCLES_ACTIVE` 未在超时内出现（`10 + 2*ramp时长 + 10 s`）、总时长超限、连续 `GetData` 错误等；触发时记为 `guard_aborted`，执行 `Move.SHalt`（失败回退 `Move.Halt(CTRL.LOAD)`）→ LOW→OFF；
  - **正常完成**：识别到周期完成（`CYCLES_ACTIVE` 清除且持续时间/周期增量符合预期）后等待载荷回到零附近（`|F| ≤ 20 N` 连续两次；否则以 `ramp_nps` 下发 `Move.Pos(LOAD, ramp_nps, 0)` 尝试回 0）；回 0 失败 → 状态 `error` 并安全关断；成功后若 `hold_seconds>0` 进入 `sine_holding` 并保持记录（100 Hz 写 `sine_hold_samples.csv`），之后 LOW→OFF，最终 `sine_complete`；`hold_seconds=0` 时回 0 后直接 LOW→OFF（`sine_complete`）。
  - **`stop_motion`**：置停止标志；后台停止（SHalt/Halt）并保留 ON+高压，最终 `stopped_holding`，**不自动回 0**；调用方继续 `move_zero {"target":"load"}` 与 `safe_shutdown`。
  - **`safe_shutdown`**：置关断标志；后台 SHalt/Halt → LOW→OFF，最终 `shutdown`。
  - mock 模式的正弦为模拟运行（按 `cycles/frequency_hz` 的墙钟时间推进）：正常完成（含 hold 结束）终态为 `sine_complete`、保持中为 `sine_holding`、`stop_motion` 后为 `stopped_holding`、运行中 `safe_shutdown` 为 `shutdown`；不写 100 Hz 采样 CSV（只写带 `"mock": true` 的 `sine_meta.json`）。
- **会话目录内容（真实桥接）**：

  | 文件 | 说明 |
  |---|---|
  | `sine_phase_samples.csv` | 100 Hz 阶段样本；列：`sample_seq, segment, host_utc, host_local, host_elapsed_s, api_time_s, F_N, S_mm, Cycles, CtrlState1, CtrlState2, SafetyState, InSignals, OutSignals, ActiveCtrl, UpperLimits, LowerLimits, UpperSft, LowerSft, BitOut0, Command, Feedback, Output, state_text` |
  | `sine_hold_samples.csv` | 仅 `hold_seconds>0`；100 Hz 保持段数据（无 `segment` 列，其余列同上） |
  | `sine_meta.json` | 会话元数据（字段见附录 B；mock 会写 `"mock": true` 且无采样 CSV） |
  | `sine_calls.jsonl` | 每次 DoPE 调用（名称、参数、返回码、耗时） |
  | `sine_events.jsonl` | 正弦事件（启动、周期完成、回 0、保持结束、guard、停止、关断、异常等） |

- **运行期间可用的工具**：`lf5504_status`、`lf5504_get_protect_limits`（返回启动时缓存限位）、`lf5504_sine_status`、`lf5504_stop_motion`、`lf5504_safe_shutdown`（桥接层 `ping`）；`lf5504_environment`、`lf5504_plan_check`、`lf5504_analyze_sine` 不接触桥接、也可用；其余调用桥接的工具返回 `BUSY`。
- **重要提醒**：
  - 本机仅 EDC 高压位正常但无实际油压时，载荷不会响应；本机 4 次尝试（2026-12-27 16:13 / 16:22 / 16:37 / 16:43）都在进入正弦之前的载荷调零阶段中止。
  - **运动/正弦的 MCP 路径尚未在真实油压下端到端验证**。完成油压恢复后的验收前，不要用于正式试验。
  - 正弦结束后**不会自动恢复**旧保护限位；结束状态后连接仍在，直到 `lf5504_disconnect`（需运动开关）或退出 MCP 服务器。

### 15. `lf5504_stop_motion`

- **用途**：停止当前运动/正弦；**安全动作，无需 `confirm`**，但仍需运动开关已启用。**不会自动启动桥接**（避免误启动设备）。
- **参数**：无（可选 `confirm` 字段会被接受并忽略）。
- **`confirm` / 运动开关**：不需要 / **需要**。
- **返回**：
  - 真实桥接——正弦运行中：`{ok:true, tool, mock, stop_requested: true, sine_active: true}`（立即返回；后台线程随后执行停止，最终 `sine_status.state = stopped_holding`）；
  - 真实桥接——无正弦运行：`{ok:true, tool, mock, stop_requested: true, snapshot: {...}}`（先 `Move.SHalt`，失败回退 `Move.Halt(CTRL.LOAD)`，再返回状态快照）；
  - mock——正弦运行中同步完成停止并额外返回 `sine_active:false`、`state:"stopped_holding"` 与 `snapshot`（调用方仍应轮询 `sine_status`）；无正弦时为 `{stop_requested:true, snapshot}`。
- **前置条件与行为**：
  - 若桥接未运行 → `NOT_CONNECTED`（不会自动启动）；若桥接已意外退出 → `BRIDGE_EXITED`（提示立即现场确认并使用实体急停，检查后 `lf5504_connect`）；
  - 正弦运行中：置停止标志，后台执行 `Move.SHalt`（失败回退 `Move.Halt(CTRL.LOAD)`）并停止记录；**保留 ON+高压**，状态 `stopped_holding`，不自动回 0；调用方随后应执行 `lf5504_move_zero {"target":"load"}`（把载荷回 0 N）与 `lf5504_safe_shutdown`（或 `lf5504_disconnect`）；
  - 无正弦运行：直接对当前运动执行 SHalt/Halt(LOAD) 并返回快照；不会切换低压/关闭驱动（如需安全关断继续调用 `safe_shutdown`）。
  - 运动开关未启用时 MCP 层以 `MOTION_DISABLED` 拒绝（默认禁用状态下不能通过本工具下发停止命令；若设备确在运动，应使用现场急停/原厂手段）。

### 16. `lf5504_safe_shutdown`

- **用途**：停止运动（如有）→ 低压 → OFF 的安全关断；不 dispose 连接（桥接进程继续运行，可再次使用）。**不会自动启动桥接。**
- **参数**：`confirm`（boolean，必填 `true`）。
- **`confirm` / 运动开关**：**需要** / **需要**。
- **返回**：
  - 桥接未运行：`{ok:true, tool, mock, already_safe: true, shutdown_requested: false, note: "桥接未运行，没有可关断的设备会话；未执行任何动作。"}`（不会启动桥接）；
  - 桥接已意外退出：`BRIDGE_EXITED` 错误（提示立即现场确认、使用急停，检查后 `lf5504_connect`）；
  - 无正弦运行：`{ok:true, tool, mock, shutdown_requested: true, snapshot: {...}}`（已执行 `StopMotionInternal` → `IOHighPressureSet(false)` → `Move.Off()` 后的快照）；
  - 正弦运行中（真实桥接）：`{ok:true, tool, mock, shutdown_requested: true, sine_active: true}`（立即返回；后台线程执行 SHalt/Halt → LOW→OFF，最终 `sine_status.state = shutdown`、`active=false`；请轮询 `lf5504_sine_status` 确认完成）；
  - 正弦运行中（mock）：同步完成并返回 `{shutdown_requested:true, sine_active:false, state:"shutdown", ..., snapshot}`（仍建议轮询 `sine_status`）。
- **前置条件与行为**：
  - 桥接运行时：若有正弦在跑，置停止+关断标志，后台先 `Move.SHalt`（失败回退 `Move.Halt(CTRL.LOAD)`）再 `IOHighPressureSet(false)`、`Move.Off()`；否则先停止运动（SHalt/Halt），再低压、OFF；返回关断后的快照或 `shutdown_requested`。
  - 不 dispose 连接、不结束桥接进程（`lf5504_disconnect` 才结束进程；退出 MCP 服务器时也会自动清理桥接）。
  - 一个 `safe_shutdown` 之后仍可重新 `power on` 等（桥接仍在），但重新动作前请重新确认现场安全并重新设置保护限位等。

### 17. `lf5504_disconnect`

- **用途**：安全关断并结束桥接进程（对应桥接 `shutdown`：若已连接则执行安全关断，恢复数据速率（0.0001 s）并 Dispose，返回 `bye` 后退出进程）。
- **参数**：`confirm`（boolean，必填 `true`）。
- **`confirm` / 运动开关**：**需要** / **需要**（`LF5504_MCP_ENABLE_MOTION=1`）。
- **返回**：
  - 桥接运行中：`{ok:true, tool, mock, disconnected: true, bye: true}`（桥接已接受 `shutdown` 并退出；客户端等待进程退出）；
  - 桥接未运行：`{ok:true, tool, mock, disconnected: true, already_disconnected: true, note: "桥接未运行，无需断开；未执行任何动作。"}`；
  - 桥接此前已退出：清理句柄后返回 `{ok:true, ..., disconnected: true, already_disconnected: true, note: "桥接进程此前已退出，已清理句柄；现场状态请另行确认。"}`。
- **前置条件与说明**：
  - **正弦运行中桥接返回 `BUSY`**（桥接 `shutdown` 要求空闲），工具将其转换为 `BUSY` 错误并提示：先 `lf5504_stop_motion`（或 `lf5504_safe_shutdown`），轮询 `lf5504_sine_status` 直到 `active=false` 且完成安全关断（`state` 为 `stopped_holding` / `sine_complete` / `shutdown` 等；`stopped_holding` 状态下若只 stop 未 safe_shutdown，桥接仍可 `shutdown`——`shutdown` 会先执行安全关断），再调用 `disconnect`。
  - 若桥接进程被直接终止或 MCP 服务器退出（stdin EOF），桥接会自行安全收尾（正弦运行中先置关断标志并等待后台线程，否则安全关断）；MCP 服务器退出时也会调用 `shutdown`/`safe_shutdown` 清理。
  - **只读模式**（未启用运动开关）下无法调用本工具（`MOTION_DISABLED`）；只读桥接由服务器退出时清理。
  - `disconnect` 成功不代表试样可以立即取下：应先在原厂界面/现场确认载荷为 0、设备 OFF、无残余运动，再由人工取下试样。断开后再次使用设备时，连接类工具会重新启动桥接并连接（重新初始化）。

---

## 附录 A：状态快照

`lf5504_status` 与 `lf5504_connect` 的 `status` 结果直接包含以下快照字段（外加 `bridge_state`）；`lf5504_power`/`pressure`/`move_zero`/`tare`/`stop_motion`/`safe_shutdown` 结果中的 `snapshot` 也是此结构（`set_protect_limits` 不返回 `snapshot`）。`lf5504_status` 另有 `bridge_state`，而动作工具的 `snapshot` 没有。

| 字段 | 类型 | 说明 |
|---|---|---|
| `local_time` | string | 本机时间（ISO 8601，带时区） |
| `api_time_s` | number | DoPE 数据时间戳（s） |
| `F_N` / `S_mm` | number | 载荷（N）/ 位移（mm） |
| `cycles` | int | 控制器周期计数 |
| `drive_on` | boolean | 驱动使能输出（`DRIVE_ENABLE`）是否存在 |
| `high_pressure` | boolean | EDC 高压位（`CTRL2.HIGH_PRESSURE`）；**不代表实际油压** |
| `active_ctrl` / `active_ctrl_name` | int / string | `0=IDLE 空闲`、`1=POS 位置控制`、`2=LOAD 载荷控制`（见“通用约定 3”） |
| `ctrl1`、`ctrl2`、`safety`、`in_signals`、`out_signals` | int | `CtrlState1`、`CtrlState2`、`SafetyState`、`InSignals`、`OutSignals` 原始位值 |
| `command`、`feedback`、`output` | number | 控制命令、反馈、输出 |
| `state_text` | string | 各状态位解析后的文本（`CTRL1=0x…(...);CTRL2=…` 等） |
| `motion_bits` | object | `{move, up, down}`；真实桥接与 mock 快照均提供。真实桥接由 `CTRL1.UP/DOWN` 位与正弦活动状态推导（`move = sine_active 或 up 或 down`）；mock 的 `move` 随模拟正弦运行状态变化 |
| `limits` | object / null | `pos`（`upper_m`、`lower_m`、`upper_mm`、`lower_mm`、`reaction`、`reaction_name`）、`load`（`upper_n`、`lower_n`、`reaction`、`reaction_name`）；正弦运行中为启动时缓存值 |
| `tare` | object / null | 真实桥接：`{pos_m, load_N}`（Tare 读回值，可能为 null）；mock：`{pos, load}`；正弦运行中为启动时缓存值 |
| `sine_active` | boolean | 正弦后台线程是否在运行 |
| `sine` | object / null | 当前/最近正弦摘要（字段同 `lf5504_sine_status` 的返回；尚无会话时为 `null`） |

> 说明：`lf5504_status` 与 `lf5504_connect` 的 `status` 结果在快照字段之外还带 `bridge_state`（`connected` / `sine` / `disconnected`）；动作工具返回的 `snapshot` 内不含 `bridge_state`。MCP 工具结果另加 `mock`、`tool`、`ok`。

## 附录 B：`sine_meta.json` 常见字段（真实桥接）

`experiment`、`session_id`、`started_local`、`finished_local`、`sine_mean_N`、`sine_amplitude_N`、`sine_frequency_Hz`、`sine_cycles_requested`、`sine_peakctrl`、`sine_ramp_Nps`、`sine_destination_N`、`sine_hold_seconds`、`sine_guard_N`、`sine_R_ratio`、`sine_pre_F_N`、`sine_pre_S_mm`、`protect_limits`、`protect_pos_upper_mm`、`protect_pos_lower_mm`、`protect_load_upper_N`、`protect_load_lower_N`、`tare_before`、`cycles_before`、`cycles_after`、`cycles_delta`、`sine_done`、`sine_guard`、`sine_rc`、`sine_tan`、`sine_wall_s`、`sine_samples`、`hold_samples`、`sine_F_min_N`、`sine_F_max_N`、`sine_stopped_by_user`、`sine_shutdown`、`sine_error`、`sine_state`。

其中 `protect_pos_upper_mm` / `protect_pos_lower_mm`（单位 mm）与 `protect_load_upper_N` / `protect_load_lower_N`（单位 N）取自 `start_sine` 时回读的保护限位，`analysis/analyze_sine.py` 会读取这四个字段；mock 会话的 `sine_meta.json` 也写入同名同单位的字段（另有 `mock: true` 标记，且不产生 100 Hz CSV）。

> mock 的 `sine_meta.json` 带 `"mock": true`，字段名略有不同（如 `sine_session_id`、`sine_state`、`protect_pos_upper_m`、`sine_completed_cycles` 等），不含 100 Hz 采样数据。分析脚本 `analysis/analyze_sine.py` 依据真实桥接的字段工作；详见脚本与 README。

## 附录 C：错误码与常见原因

| 错误码 / 现象 | 含义 | 常见原因与处理 |
|---|---|---|
| `MOTION_DISABLED` | 动作被软件门禁拒绝 | `LF5504_MCP_ENABLE_MOTION` 未设为 `1`（MCP 层，不启动桥接），或桥接未以 `--allow-motion` 启动（桥接层）。现场确认安全后设置环境变量并重启 MCP 服务器 |
| `CONFIRM_REQUIRED` | 动作工具缺少 `confirm: true` | 动作类工具的 `confirm` 必须显式为布尔 `true`；不会启动桥接或调用动作 |
| `INVALID_ARGUMENT` | 参数非法/缺失/多余 | 对照本文档参数表修正类型、必填项与允许值；不要传未声明字段。MCP 层会先校验：`capture.seconds` 为 1..60 的数字；`move_zero.speed`（load ≤500 N/s、position ≤6000 mm/min）与 `timeout_s`（≤300 s）；`set_protect_limits` 的限位顺序/跨 0/±75 mm/±55000 N；`start_sine` 的幅值、频率、周期、斜坡、保持时间、`|mean|+amp ≤ 50000`、`guard_n` 范围与缺省公式值 ≤ 60000 等。超界在此阶段即被拒绝，不会启动桥接 |
| `BAD_REQUEST` | 桥接参数非法 | 如速度、超时、限位超范围、`reaction` 非法、`sine_meta` 参数越界等；对照工具说明修正 |
| `BUSY` | 正弦运行中或桥接忙 | 正弦运行中只允许 `status`、`get_protect_limits`（缓存值）、`sine_status`、`stop_motion`、`safe_shutdown`、`ping`；等待完成，或先停止/关断；`disconnect` 在正弦运行中会 `BUSY` |
| `PRECONDITION` | 前置条件不满足 | 如未 ON、无高压位、`ActiveCtrl != 2`、`|F| > 20 N`、限位非 `ACTION`/不覆盖波形/当前读数超限、`destination_n` 越界、`on` 前非安全空闲、`move_zero` 前未 ON/HIGH 等；按错误文本与 README 标准流程逐步修正 |
| `DOPE_ERROR` | DoPE API 调用失败 | 查看 `bridge_log.txt`、`bridge_calls.jsonl`；可能是连接/初始化、状态位确认失败、限位回读不一致（已尝试回滚）等；不要盲目重试动作 |
| `TIMEOUT` | `move_zero` 或桥接请求超时 | `move_zero` 超时可能因无实际油压/载荷不响应/阈值过紧；桥接已尝试 StopMotion + LOW→OFF；先检查泵站油压与状态再决定。桥接请求超时（MCP 侧 `TIMEOUT`）说明命令可能仍在桥接内执行，先查询 `status`/`sine_status` |
| `GUARD` | `move_zero` 的保护阈值或报警触发 | 载荷/位移/报警越限；桥接已尝试 StopMotion + LOW→OFF；查看错误中的 F/S 与 `state_text`；检查试样/限位/油压 |
| `NOT_CONNECTED` | 桥接未连接/未运行 | `stop_motion` 在桥接未运行时返回；或桥接尚未连接。先 `lf5504_connect` 或 `lf5504_status`；`safe_shutdown`/`disconnect` 在未运行时返回成功（无动作） |
| `BRIDGE_EXITED` | 桥接进程此前已意外退出 | 现场状态未知：立即现场确认设备状态并使用实体急停；检查后调用 `lf5504_connect` 重连，查看 `bridge_log.txt` |
| `BRIDGE_NOT_FOUND` / `BRIDGE_START_FAILED` | 找不到/无法启动桥接 exe | 先构建（`bridge/build.ps1`）或设置 `LF5504_BRIDGE_EXE`；检查 exe 路径与权限；或使用 `LF5504_MOCK=1` 演示 |
| `ANALYZER_MISSING` / `ANALYZER_FAILED` / `ANALYZER_TIMEOUT` | 分析脚本缺失/失败/超时 | 确认 `analysis/analyze_sine.py` 存在；用运行服务器的同一 Python 安装 `numpy Pillow`；mock 会话没有采样 CSV，无法出图；查看错误 `details` 中的 `stdout_tail`/`stderr_tail`；脚本超时为 300 s |
| 分析工具返回成功但没有图表 | 会话缺少 `05_sine` 段或未观察到 `CYCLES_ACTIVE` | 脚本以退出码 0 结束且不生成文件；检查返回的 `stdout`（`NO SINUSOIDAL SEGMENT` / `NO ACTIVE CYCLES`）与 `files` |
| `CONFIG_ERROR` / `INTERNAL` | 工作目录无法创建/内部异常 | 检查 `LF5504_WORKDIR` 是否可写、日志与桥接日志；必要时重启 MCP 服务器 |

更多故障现象（泵站无油压、COM1、DLL 缺失、桥接未构建、Python 版本、网线不在位等）见 [README.md 的“故障排查”](../README.md#故障排查)。
