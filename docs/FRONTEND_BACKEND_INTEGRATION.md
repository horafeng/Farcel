# Frontend / Backend Integration Contract

本文档定义 Farcel GUI 应依赖的后端公共边界。它描述当前已经实现的同步 API，不是 GUI 实现方案，也不引入 PyQt、线程框架或新的运行时抽象。

## 1. Backend Capabilities

当前默认后端提供三组工作流：

### Single-FMU workflow

- inspect：读取 FMI 2.0 / 3.0 元数据，并区分“可解析”与“Farcel 当前可执行”。
- validate：在实例化前验证时间、执行能力、参数覆盖和所选输出。
- run：同步执行单个 FMI 2.0 Co-Simulation、FMI 2.0 Model Exchange 或 FMI 3.0 Co-Simulation FMU，返回 canonical `SimulationResult`；FMI 3 Event Mode、Early Return，以及按默认或有效尺寸解析的数组按当前 capability 与 metadata 支持。
- export：将已经完成的 `SimulationResult` 导出为 CSV，不重新运行 FMU。

### SimulationGraph workflow

- `validate_graph`：验证 public `SimulationGraph` 与 `GraphSimulationConfig`；
- `run_graph`：统一的同步 multi-FMU graph public API。没有
  `execution_plan`、使用 empty plan 或 LOCAL-only plan 时走既有本机路径；包含
  WORKER placement 时通过预先启动的 localhost Worker 执行。local、mixed 与
  two-Worker graph 都返回同一个 nested `GraphSimulationResult`，并复用全局
  `RunControl` / `RunProgress`。Coordinator 保有 routing、逻辑时间、progress、
  result 与 checkpoint commit。
- `export_graph_result`：将既有 canonical `GraphSimulationResult` 导出为稳定 CSV，
  不重新执行 graph 或读取 FMU。

### SimulationProject workflow

- `save_project` / `open_project` / `open_project_with_revision`：结构化 `project.json` persistence；
- `validate_project`：显式 project semantic validation；
- `run_project_case`：执行一个 `SimulationCase`、保存 artifact，并返回更新后的
  project history；当前仅走 local graph path，不持久化或接受 distributed
  `ExecutionPlan`；
- `run_project_cases`：按 caller-specified order 严格串行执行多个 case，并为每项
  复用既有 persistent one-case workflow；
- `load_project_run`：按 `run_id` 恢复 immutable historical provenance/result。
- `compare_project_runs`：只比较 caller 已加载的 immutable historical artifacts，
  不读取当前 project、FMU 或 persistence JSON，也不重新仿真。

FMI 2 Model Exchange 可在 metadata capability 允许时运行；FMI 3 Model Exchange 与 Scheduled Execution 可以 inspect，但当前不能 run。

## 2. Allowed Frontend Dependencies

GUI 只能从以下公共模块导入：

```python
from farcel import FarcelEngine, create_backend
from farcel.contracts import (
    EngineError,
    ErrorCode,
    ExportReport,
    Connection,
    ExecutionPlan,
    GraphSimulationConfig,
    GraphSimulationResult,
    InputUpdate,
    InterfaceType,
    ModelMetadata,
    ModelNode,
    ModelNodeConfig,
    NodePlacement,
    PlacementKind,
    PortReference,
    ResultChunk,
    RunControl,
    RunProgress,
    ModelAsset,
    ModelicaEnvironmentInfo,
    ModelicaEnvironmentStatus,
    ModelicaCompileRequest,
    ModelicaCompileResult,
    SimulationCase,
    SimulationProject,
    ProjectRunRecord,
    ProjectRunArtifact,
    ProjectAssetSnapshot,
    ProjectRunComparison,
    ProjectRunSignalComparison,
    ProjectRunSignalSeries,
    SignalStatistics,
    SignalStatisticsStatus,
    SimulationConfig,
    SimulationGraph,
    SimulationResult,
    ValidationReport,
    WorkerDescriptor,
    WorkerEndpoint,
)
```

页面代码通常只需 `create_backend`、`SimulationConfig` 和 `EngineError`。`FarcelEngine` 主要用于类型标注；GUI 不应自行调用其构造函数组装 adapter。

## 3. Forbidden Frontend Dependencies

GUI 不得导入或依赖：

- `farcel.infrastructure` 或其任何子模块；
- `fmpy`、FMPy model description、FMU instance、native handle 或 value reference；
- `farcel.cli`、CLI 参数解析器、CLI 输出文本；
- application 的内部 validator 或 session registry；
- `WorkerRpcClient`、`TcpWorkerClient`、`RemoteNodeRuntime`、socket 或 subprocess
  handle；
- NumPy 专有对象作为公共数据模型。

CLI 是另一个消费者，不是 GUI API。GUI 不得启动 CLI 子进程或解析其 stdout。

## 4. Composition Entry Point

支持本机与 pre-existing localhost Worker graph execution 的默认后端由唯一公开装配函数创建：

```python
from farcel import create_backend

backend = create_backend()
```

该函数封装当前 importer、session factory、CSV exporter、local Project
repositories 与 run-scoped distributed graph executor 的选择。未来替换 FMPy
backend 时，GUI 工作流无需了解具体实现。

## 5. Inspect Workflow

```python
metadata = backend.load_fmu(path)
```

输入为 `str | pathlib.Path`，成功时返回 `ModelMetadata`。GUI 可稳定使用：

- `model_name`、`description`、`fmi_version`；
- `interface_types` 与 `executable_interface`；
- `default_experiment`、`platforms`、`capabilities`；
- `variables` 中的 `name`、`data_type`、`causality`、`variability`、`shape`、`start`、`minimum`、`maximum` 和 `unit`；
- `diagnostics` 作为只读诊断文本。

`executable_interface is None` 表示 FMU 可成功解析，但不满足当前执行策略。`VariableMetadata.value_reference` 是 runtime 映射信息；GUI 不应读取或保存它。

失败时抛出 `EngineError`，常见 code 为 `IMPORT_ERROR`、`VALIDATION_ERROR`、`UNSUPPORTED_FMI` 或 `PLATFORM_BINARY_MISSING`。

## 6. Validation Workflow

```python
config = SimulationConfig(
    start_time=0.0,
    stop_time=2.0,
    communication_step=0.01,
    parameters={"mu": 2.0},
    selected_outputs=("x0",),
)
report = backend.validate_config(metadata, config)
```

`initial_inputs={"name": value}` is optional and is written during
initialization. Time-varying step inputs use the additive, optional
`input_schedule=(InputUpdate(time, values), ...)` field. Update times align with
communication points, are strictly increasing, and values are held until the
next update. Existing `SimulationConfig` calls that omit both fields retain the
same behavior.

`execution_interface` 是可选的 additive 字段。GUI 可继续使用默认 `None`：双接口
FMU 保持 Co-Simulation 优先；若 Co-Simulation 不可执行而 FMI 2 Model Exchange
可执行，则选择 Model Exchange。显式 `InterfaceType.CO_SIMULATION` 或
`InterfaceType.MODEL_EXCHANGE` 都不会静默回退；后者仅支持 FMI 2、已声明、无需
外部 execution tool 且具备当前平台对应接口二进制的 FMU。FMI 3 Model Exchange 与
`SCHEDULED_EXECUTION` 在 native session 创建前稳定返回 `CONFIG_ERROR` /
`UNSUPPORTED_INTERFACE`。前端暂不暴露 solver 配置。

成功返回 `ValidationReport`，且 `report.is_valid` 为 `True`。失败抛出 code 为 `CONFIG_ERROR` 的 `EngineError`；GUI 可读取 `error.details["issues"]`，其中每项包含稳定字段 `field`、`code`、`message`，用于定位控件和显示信息：

```python
try:
    backend.validate_config(metadata, config)
except EngineError as error:
    if error.code is ErrorCode.CONFIG_ERROR:
        for issue in error.details.get("issues", ()):
            show_field_error(issue["field"], issue["message"])
```

不要通过解析 `str(error)` 或 CLI 文本恢复字段错误。

对于 FMI 3 数组，参数、initial input 和每项 `InputUpdate.values` 接受严格匹配
有效 shape 的 nested Python sequence（list/tuple；字符串和 bytes 不视为 array
sequence）。无结构参数覆盖时，有效 shape 等于 `VariableMetadata.shape`；带 dimension
value reference 的数组在标量整型或枚举型 `structuralParameter` 覆盖后，按覆盖值解析。
值在公共边界以 nested tuple 表示；shape、元素类型和元素范围错误仍以稳定的
CONFIG_ERROR issue 返回。结构参数数组、Reconfiguration Mode、运行中结构参数改变
仍不在当前范围。

FMI 3 Binary 与 Clock 变量可以显示在 metadata 中，但当前不能作为运行时数据通道。向
Binary input 提交值会返回 `UNSUPPORTED_INPUT_TYPE`；选择 Binary 或 Clock output 会返回
`UNSUPPORTED_OUTPUT_TYPE`，二者都发生在 validation 阶段，不会调用 FMPy getter/setter。
只声明 Scheduled Execution 的 FMU 同样可 inspect，但 `run_fmu` 会在创建 native session 前
返回 `CONFIG_ERROR` / `UNSUPPORTED_INTERFACE`。

## 7. Sampling Semantics

For Co-Simulation, `communication_step` is the FMU `doStep()` communication
interval. For Model Exchange, it is Farcel's outer checkpoint/control/input-event
grid: it does not call FMU `doStep`, and the solver advances continuously
between checkpoints. The optional `output_interval` independently controls when
Farcel records a `SimulationResult` sample. When omitted (`None`), it resolves
to `communication_step` for backward compatibility. An explicit interval must
be a positive, finite integer multiple of `communication_step`; this Phase 2.0A
rule guarantees every sample lies on an actual outer communication point or
checkpoint, and Farcel does not interpolate values.

For Co-Simulation, `completed_steps` is the number of successfully completed
Farcel outer communication targets / communication steps. For Model Exchange,
it is the number of successfully and completely reached Farcel outer
checkpoints. CVode internal steps, state/root events, time events, input events,
`completedIntegratorStep()`, Event Mode discrete iterations, and solver resets
do not increment it. `sample_count` is the number of stored result samples, so
the two metrics do not have a fixed relationship. Farcel records the initial
state and, after a successful run, appends the final state if that outer point
was not already sampled. Empty `selected_outputs` still produces this sampled
timeline, but keeps `outputs` empty. Input schedules remain applied on the
configured outer communication/checkpoint grid, independently of result
sampling.

For FMI 3 Co-Simulation, `supports_event_mode` and `supports_early_return` in
the existing capability metadata determine whether Farcel enables the respective
native lifecycle flag. Event Mode is handled inside the infrastructure adapter.
An Early Return may make `RunProgress.current_time` temporarily fall between
configured communication points, but Farcel resumes the same configured target.
It does not add a normal output sample, change `completed_steps`, skip an
`input_schedule` update, or independently emit a `ResultChunk` until that target
is reached. Intermediate Update remains unsupported as a public callback API.

## 8. Controlled Run and Progress

The high-level call remains synchronous and blocking, with backward-compatible
keyword-only controls:

```python
result = backend.run_fmu(path, config, control=control, on_progress=callback)
```

`RunControl.request_stop()` is thread-safe and may be called from another
caller-owned thread. It is cooperative and non-preemptive: Farcel checks it
around outer Co-Simulation communication progression and outer Model Exchange
checkpoint/event progression. It cannot hard-kill an active native call. A
Co-Simulation request is observed after the current native `doStep()` returns;
a Model Exchange request is observed after the current native CVode / solver
`integrate_to()` advance returns, including after an event boundary. The maximum
response delay is therefore the active native call. Farcel itself creates no
threads, event loop, or GUI integration.

`on_progress` receives a lightweight `RunProgress` after initialization, during
successful outer communication/checkpoint progression, and once in a terminal
state. Its fraction is the clamped real-time ratio `(current_time - start_time)
/ (stop_time - start_time)`. The callback executes on the same thread that
invoked `run_fmu`; GUI callers must marshal it to the UI thread themselves. A
callback exception is converted to `INTERNAL_ERROR` and does not skip
terminate/close cleanup.

A stop requested before loading raises `CANCELLED` without creating an FMU
session. After initialization, a user stop returns `SimulationResult` with
`completion_state=STOPPED` rather than an engine error. The final stopped state
is appended when it was not an output sample, and a stopped result remains
exportable through `export_result()`.

### Result chunk streaming

The same keyword-only API also accepts `on_result_chunk` and
`result_chunk_size` (default `256`):

```python
result = backend.run_fmu(
    path,
    config,
    control=control,
    on_progress=on_progress,
    on_result_chunk=on_result_chunk,
    result_chunk_size=256,
)
```

`result_chunk_size` must be an integer greater than zero (not `bool`). Invalid
values fail before FMU loading with `CONFIG_ERROR` and an issue whose stable
`field` is `result_chunk_size` and `code` is `INVALID_RESULT_CHUNK_SIZE`.

`on_result_chunk` receives `ResultChunk(run_id, sequence, time, columns,
final_chunk)`. `time` and each selected output column contain the same,
contiguous canonical result samples that will appear in `SimulationResult`;
they are not communication-step events and do not trigger extra output reads.
The initial sample is included. With no selected outputs, `columns == {}` but
the sampled time axis still streams. Every run uses a fresh UUID `run_id` and
zero-based contiguous sequence values.

Farcel holds a full `SimulationResult` as before; streaming is not a
bounded-memory execution mode. A completed or cooperatively stopped run emits
exactly one non-empty `final_chunk=True` only after successful FMU termination,
and before terminal progress. A runtime or termination engine error emits no
extra final chunk.
The chunk callback uses the `run_fmu` thread. Its exception is converted to
`INTERNAL_ERROR` with diagnostic key `chunk_callback_diagnostic` and does not
skip cleanup; GUI code must marshal callback data to the UI thread itself.

An FMI 3 array output remains one public column keyed by its declared variable
name. Each item in that column is a nested tuple with the declared shape;
concatenating chunks reproduces `SimulationResult.outputs[name]` exactly.

## 9. Run Workflow

```python
result = backend.run_fmu(path, config)
```

`run_fmu` 会重新加载 metadata、复用 application validation、解析执行接口、初始化对应 runtime，并仅在结果采样时读取选择的输出和清理资源。Co-Simulation 由 session `doStep()` 推进；Model Exchange 由其独立 session、checkpoint/event coordinator 与 solver 推进。成功返回 `SimulationResult`；GUI 不需要也不应直接管理 session 生命周期。

当前公开高层运行 API 是同步、阻塞调用。GUI 必须在自己的调度边界之外调用它（例如 GUI 框架认可的后台任务），绝不能在 UI event-loop 线程直接运行长仿真。只有 `RunControl.request_stop()` 可安全从另一个线程调用；FarcelEngine 整体并不声明 thread-safe，也不提供 asyncio 或 timeout hard-kill。`on_progress` 与 `on_result_chunk` 均在 run 调用线程执行。

## 10. Consuming SimulationResult

`SimulationResult` 是纯 Farcel / Python 数据：

- `timestamps`：记录的、严格递增的实际 outer points（Co-Simulation communication points 或 Model Exchange checkpoints）；首项为 `start_time`，完成或停止时末项为 `final_time`；
- `outputs`：变量名到同长度 tuple 的映射，只包含 `selected_outputs`；
- `start_time`、`stop_time`、`step_size`、`final_time`；
- `completed_steps`、`sample_count`、`completion_state` 和 `successful`。

每个输出序列与 `timestamps` 等长，首项是初始化后的 start-time 样本。无所选输出时，`outputs` 为空，但时间轴和执行摘要仍按 `output_interval` 存在。GUI 可按索引将 `timestamps[i]` 与每个 `outputs[name][i]` 配对；不应重新推导时间轴。

FMI 3 array output 仍只占一个 `outputs[name]` key；其每个样本是 immutable-friendly nested tuple，而不是拆分成 `name[0]` 等 output key。带结构参数覆盖的运行中，GUI 应按同一次运行所提交配置导出的有效 shape 展示或绘图，而不是把导入 metadata 的默认 `shape` 当作运行时 shape。

## 11. Export Workflow

```python
report = backend.export_result(result, destination)
```

输入是完成或停止后的 `SimulationResult` 与 `str | Path` 目标；返回 `ExportReport(destination, row_count)`。当前 exporter 写 UTF-8 CSV、创建父目录并覆盖同名文件。标量 output 保持单列；array output 展开为稳定的零基 indexed columns（例如 `y[0]`、`A[0,0]`），且 `row_count` 始终等于 sample_count。导出不会重新执行 FMU，`STOPPED` partial result 也可导出。未配置 exporter 或写文件失败时抛 `EXPORT_ERROR`。

`export_result()` 只接受 single-model `SimulationResult`。Graph result 使用独立入口：

```python
graph_result = backend.run_graph(graph, graph_config)
report = backend.export_graph_result(graph_result, "graph.csv")
```

`export_graph_result()` 只接受 canonical `GraphSimulationResult`。它按原始
`timestamps` 写 `time` 列；signal header 使用可逆的
`node/<node-id>/<variable-name>` JSON Pointer segment escaping（`~` 到 `~0`，
`/` 到 `~1`）。node ID、variable name 按 Unicode code-point 排序，array 按 row-major
zero-based `[i,j,...]` 展开，因此 mapping insertion order 不改变 CSV schema。它同样
创建父目录、覆盖指定目标、不会自动添加扩展名，并支持只含已记录 samples 的 `STOPPED`
result。

## 12. Error Contract

所有面向 GUI 的后端失败均使用：

```python
EngineError(code: ErrorCode, message: str, details: Mapping[str, Any])
```

`code` 供程序分支，`message` 供用户阅读，`details` 供诊断。除 validation 的 `details["issues"]` schema 外，其他 details 应视为可扩展诊断信息，不要用具体底层异常文本驱动 UI 状态。

当前相关错误类别包括：

- 导入/能力：`IMPORT_ERROR`、`VALIDATION_ERROR`、`UNSUPPORTED_FMI`、`UNSUPPORTED_INTERFACE`、`PLATFORM_BINARY_MISSING`；
- 配置：`CONFIG_ERROR`；
- runtime：`INSTANTIATION_ERROR`、`INITIALIZATION_ERROR`、`PARAMETER_SET_ERROR`、`INPUT_SET_ERROR`、`STEP_ERROR`、`OUTPUT_READ_ERROR`、`TERMINATION_ERROR`、`CLEANUP_ERROR`、`FMI_RUNTIME_ERROR`；
- 导出/通用：`EXPORT_ERROR`、`INTERNAL_ERROR`、`NOT_IMPLEMENTED`。

`CANCELLED` 表示 RunControl 在运行开始前已经请求停止；初始化后请求的用户 Stop 返回 `STOPPED` result。`TIMEOUT` 仍未实现，Farcel 不会强制终止 native FMU。

## 13. FMI Version Transparency

GUI 对 FMI 2.0 与 FMI 3.0 Co-Simulation 使用同一组调用和 DTO：`load_fmu`、`validate_config`、`run_fmu`、`export_result`。版本差异通过 `ModelMetadata.fmi_version`、interfaces 和 capabilities 展示；不要根据版本选择 FMPy class 或调用不同 getter。

Farcel 处理 capability-enabled FMI 3 Event Mode 与 Early Return，并支持默认或由标量整型/枚举型结构参数覆盖解析的 FMI 3 arrays；对存在这类覆盖的运行使用一次 Configuration Mode。它不提供 Intermediate Update 数据回调、结构参数数组、Reconfiguration Mode、运行中结构参数改变、Binary 或 Clock。未声明相应 capability 的 FMU 不会被强制启用高级模式；其他不支持的 FMI 3 条件仍返回稳定的 `EngineError`，不会暴露 FMPy status。

## 14. End-to-End Example

仓库中的 `examples/backend_api_example.py` 演示完整公共工作流：

```powershell
.\.venv\Scripts\python.exe .\examples\backend_api_example.py
.\.venv\Scripts\python.exe .\examples\backend_api_example.py .\examples\fmus\VanDerPol-fmi3.fmu
```

示例仅导入 `farcel`、`farcel.contracts` 和标准库，并依次完成 inspect、config、validate、run、result consumption 与 CSV export。

## 15. Contract Freeze Recommendation

进入 GUI 集成时建议冻结以下 v1 消费面：

- `create_backend()`；
- 高层方法 `load_fmu`、`validate_config`、`run_fmu`、`export_result`、`validate_graph`、`run_graph`、`export_graph_result`、`save_project`、`open_project`、`open_project_with_revision`、`validate_project`、`run_project_case`、`run_project_cases`、`load_project_run`、`compare_project_runs`；
- 本文列出的 `ModelMetadata`、`SimulationConfig`、`SimulationGraph`、`GraphSimulationConfig`、`GraphSimulationResult`、`ValidationReport`、`SimulationResult`、`ResultChunk`、`RunControl`、`RunProgress`、`ExportReport` 字段；
- `EngineError.code/message/details`，以及 CONFIG_ERROR 的 issue `field/code/message` schema；
- FMI 2/3 对同一高层工作流透明的原则。

以下部分应继续演进而不作为 GUI v1 依赖：低层 session/step 方法、session handle、FMI 3 advanced flags、`RunSummary`、未实现配置项的运行语义、基础设施类、diagnostic details 的自由文本和 `value_reference`。新增字段和错误码应保持向后兼容；删除或改义冻结字段时再提升 contract schema / major version。

## 16. Graph Workflow

### Standard Block Library 对接

前端通过 application 层的 `StandardBlockCatalogLoader` 获取标准模块目录，不能维护
第二份模块库存或按照 `block_id` 硬编码模块参数：

```python
from farcel.application import StandardBlockCatalogLoader, StandardBlockFactory

catalog = StandardBlockCatalogLoader().load()
categories = catalog.list_categories()
blocks = catalog.list_blocks()
descriptor = catalog.get_block("farcel.math.gain")
```

前端以 descriptor metadata 构建模块库与属性编辑器，读取 `block_id`、
`category_id`/`category_display_name`、`display_name`、`description`、输入/输出 ports、parameters 与
`display_on_block`。`display_on_block=True` 表示该参数可显示在模块方框上；其余
布局、坐标和控件选择仍是前端自己的表现层职责。

FMU 对前端始终是黑盒。前端不得直接解析 FMU、调用 FMPy，或从 FMU 推导另一套模块
metadata。用户修改参数时，前端使用既有 `parameter_overrides` 创建对应的现有
`ModelNode`：

```python
factory = StandardBlockFactory(catalog)
node = factory.create_model_node(
    descriptor.block_id,
    "gain-1",
    parameter_overrides={"gain": 2.0},
)
```

随后前端按正常图工作流组合 `ModelNode` 与 `Connection`，构建
`SimulationGraph`，并调用 `backend.validate_graph()` 后再调用
`backend.run_graph()`。标准模块不拥有独立的 Graph 或 simulator 路径。现有 runtime
的 explicit-Jacobi checkpoint routing 仍适用：连接使用上一个 checkpoint 的源输出，
前端不得尝试自行改变或消除该传播延迟。

GUI may inspect each FMU with `backend.load_fmu(path)` to build its port and
parameter UI, then construct public `ModelNode`, `SimulationGraph` and
`GraphSimulationConfig` values. It must call `backend.validate_graph(graph,
config)` before `backend.run_graph(graph, config)`. GUI must not import the
application `GraphValidator`, `GraphRuntimeBindingsFactory`, scheduler, or any
FMPy class.

`GraphSimulationConfig.start_time`, `stop_time`, `communication_step` and
`output_interval` are graph-global. `ModelNodeConfig` deliberately has no
global timing fields. The graph duration must be an integer multiple of
`communication_step`; there is no partial final macro-step.

Graph v1 uses explicit Jacobi previous-checkpoint ZOH: `A(t_k)` drives B over
`[t_k, t_(k+1)]`; A's newly computed `t_(k+1)` output never drives B in that
same macro-step. Feedback and self-loops are legal but one-checkpoint delayed;
Farcel does not perform algebraic-loop, strong, fixed-point, or Newton coupling.
All nodes initialize before the initial snapshot. A connected target may use
`initial_inputs` as a t0/feedback guess, but the first routed source value then
overrides that held input for the first interval. A connected input cannot also
have an `input_schedule` driver.

`ModelNodeConfig.selected_outputs` controls only `GraphSimulationResult`
recording. The backend automatically reads a connection source dependency even
when it is not selected, but it does not add that dependency to the result.
GUI must not mutate `selected_outputs` merely to support routing. Node interface
selection reuses `InterfaceType` and metadata capabilities: FMI2 dual-interface
defaults to Co-Simulation; FMI2 ME may be explicitly selected; FMI3 ME remains
unsupported. There is no public solver selector.

`run_graph()` is synchronous and blocking. A pre-start stop raises `CANCELLED`;
after initialization a stop is observed only at a complete global checkpoint,
so all nodes have the same final time in a `STOPPED` result. `RunProgress` is
global graph progress, not per-node/solver progress, and its callback executes
on the `run_graph()` caller thread; Qt callers must marshal it themselves.

`GraphSimulationResult.node_outputs` has the stable nested form
`node_id -> variable_name -> tuple(samples)`. Its samples have the same length
as `timestamps`; a node with no selected outputs has `{}`. Validation failures
are `CONFIG_ERROR` with issue `field` / `code` / `message` entries such as
`nodes[i]`, `connections[i]` or `communication_step`. Runtime errors preserve
the existing `ErrorCode` model and may add node, connection, phase, time or
cleanup diagnostics. GUI should use `code` and `details`, never parse messages.

Graph runs currently have no `on_result_chunk`, `GraphResultChunk`, or graph CLI.
Existing `ResultChunk` and `export_result()` apply only to single-model
`SimulationResult`; GUI must use `export_graph_result()` for a
`GraphSimulationResult`.

### Historical Phase 7.0 design boundary

The preceding Phase 7.0 design-freeze text described the pre-implementation
baseline. It is superseded by the delivered public distributed boundary in
[Phase 7 distributed execution additions](#18-phase-7-distributed-execution-additions).
Frontend code uses the public `ExecutionPlan` DTOs from `farcel.contracts`, but
must never manage sockets, Worker processes, FMU transfer, FMPy objects, or
native handles. `RunProgress`, `RunControl`, routing, and the explicit-Jacobi
checkpoint barrier remain Coordinator-owned for local, mixed, and multi-Worker
graphs.

## 17. SimulationProject Workflow

The Project workflow is the public boundary for engineering-management state.
GUI code constructs and edits immutable-style `ModelAsset`, `SimulationCase`,
and `SimulationProject` DTOs, then uses only the backend facade:

```python
from dataclasses import replace
from farcel import create_backend
from farcel.contracts import ProjectRevision

backend = create_backend()
# For a new project, use state = backend.save_project(project_root, project).
state: ProjectRevision = backend.open_project_with_revision(project_root)
edited = replace(state.project, name="Plant study")
state = backend.save_project(
    project_root, edited, expected_revision=state.document_sha256,
)
backend.validate_project(project_root, state.project)
project, record, result = backend.run_project_case(
    project_root, state.project, case_id,
    expected_revision=state.document_sha256,
    control=control, on_progress=on_progress,
)
state = backend.open_project_with_revision(project_root)
artifact = backend.load_project_run(project_root, state.project, record.run_id)
```

`open_project` and `save_project` are structural persistence operations. They
do not automatically require a current FMU, checksum, or executable graph, so
the GUI can open a damaged project and present repair UI. The GUI explicitly
uses `validate_project`; its `CONFIG_ERROR` issue entries retain the stable
`field`, `code`, `message` shape and must not be reconstructed from error text.

The project root is runtime storage context, not a serialized DTO field:

```text
MyProject/
├── project.json
├── models/
│   └── plant.fmu
└── results/
    └── <run_id>.json
```

Model paths stored by `ModelAsset` and `SimulationCase.graph` are canonical
project-relative paths. GUI code may select/copy an FMU, calculate its SHA-256,
and construct a `ModelAsset`, but this release does not provide asset-import,
project-creation, or case-CRUD convenience APIs.

GUI must not read/write `project.json` or `results/*.json`, calculate result
paths, or construct repository adapters. It must not import application,
infrastructure, FMPy, or a JSON codec.

### Running, stopping, and updating state

Keep **one active editor per project** as a GUI workflow rule. Store the
absolute project directory, the whole `ProjectRevision` and a separate editable
form together. The facade anchors a relative directory once per operation,
including the entire batch. It cannot pin a relative name across separate calls.
No backend instance tracks object identity or a last-opened revision.

- `open_project_with_revision` returns the project and the SHA-256 of the
  original document bytes from the same read. Keep that digest with the form
  through copies, undo and reconstruction. The GUI never computes it.
- `save_project` returns the committed `ProjectRevision` (previously `None`).
  Save, run and batch accept keyword-only `expected_revision` as a digest
  string. Unsaved edits can be run with the form's original digest. Use the
  returned pair after save. Runs still return their original tuple or batch
  result. Reopen the **whole pair** after a run before editing again. A later
  writer may already have changed the document.
- Legacy `open_project` still returns a DTO. Without a digest the default
  backend allows initial creation, a first run with no document, or content
  matching the existing document after typed JSON normalization. A changed
  existing form needs its original digest. Always supply it for existing
  projects, including unchanged ones, to detect deletion or byte-only changes.
- On `PROJECT_CONFLICT`, stop. Keep the unsaved form separately, reopen the
  full current state and let the user reapply intended changes to that state.
  Never attach a refreshed token to the old DTO or automatically retry.
  Unreadable or unsupported documents require separate recovery.
- Preserve project ID, schema, complete history, Modelica provenance and
  registered FMU paths and hashes. Normal names, cases, settings, ordinary
  assets and registered asset display names remain editable. History removal,
  repair of managed fields and full Save As are outside this workflow.
- After explicit migration or Modelica registration, discard stale panel
  state and reopen with `open_project_with_revision`. For either `ADOPTED`
  or `ALREADY_REGISTERED`, use the verified `response.project` and
  `response.document_sha256` together or reopen the whole pair. Keep the
  separate preview and confirmation protocol for adoption.

Cooperating local Farcel writers use a short-lived `.farcel-project.lock`
directory during the final check and replacement. No lock is held during
simulation. A busy lock fails immediately with `PROJECT_CONFLICT` and
`stage=write_lock`. After an abnormal exit a lock can remain. Only after
checking that all writers have exited may an operator remove the empty lock
directory and reopen the project. The GUI must never break the lock itself.
External tools ignoring the lock, older versions, and network filesystems
are outside this guarantee. Result files and the project document are
separate writes.

`run_project_case` is synchronous and blocking, just like `run_fmu` and
`run_graph`. The backend creates no GUI worker and is not declared thread-safe.
The GUI owns worker scheduling: run it outside the UI thread and marshal the
same-thread `on_progress` callback back to the UI thread. Use one `RunControl`
per run and call `control.request_stop()` from the Stop action. Stop is
cooperative and non-preemptive; a returned `STOPPED` `GraphSimulationResult` is
still persisted as a valid history item.

The input `SimulationProject` is unchanged. On success both the result and
history have been written. Refresh all panels from the newly opened pair.
If the artifact was saved but publication failed, inspect `EngineError.details`.
With `write_state="NOT_WRITTEN"` the error identifies `run_id`,
`orphan_result_path` and `history_committed=False`. With `write_state="UNKNOWN"`
it gives `run_id` and `result_path`. Reopen and check the history by ID.
Do not assume a failed write, delete the result or automatically retry.

### Serial batch execution

`run_project_cases()` is the public local, synchronous serial batch entry point:

```python
batch = backend.run_project_cases(
    project_root,
    state.project,
    ("baseline", "high_gain", "low_gain"),
    expected_revision=state.document_sha256,
    control=control,
    on_progress=on_batch_progress,
)
state = backend.open_project_with_revision(project_root)
```

The caller order is the execution and `batch.items` order. Each item delegates
to the existing `run_project_case()` workflow and therefore owns an independent
run ID, artifact, result file, and `ProjectRunRecord`; there is no `batch.json`,
batch persistence record, transaction, or rollback. The next item uses the
previous item's committed project and the digest of the bytes actually written.
It never refreshes the digest from disk between items.

The request is preflight-validated before the first case starts: an empty,
duplicate, or unknown case ID raises `CONFIG_ERROR` and creates no artifact.
If an item fails, its original `EngineError` code/details are retained with batch
context; earlier committed items remain available and the GUI may call
`open_project_with_revision(project_root)` to reload the full state. A pre-start stop raises
`CANCELLED`; a stopped item is retained in `batch.items`, sets `batch.stopped`,
and prevents the next item from starting. A stop between items returns the
already committed partial batch rather than discarding it.

`ProjectBatchProgress` wraps the original `RunProgress` unchanged with only
`case_id`, one-based `case_number`, and `case_count`. GUI callers own worker
thread scheduling and may display that batch identity with the nested progress;
they must not loop `run_project_case()` themselves, run cases in parallel, or
read/write `project.json` or result artifact JSON directly.

Plot `GraphSimulationResult` directly from `result.timestamps` and
`result.node_outputs[node_id][variable_name]`; do not reconstruct a timeline or
flatten persistence JSON. Historical graph CSV uses the same public exporter:

```python
artifact = backend.load_project_run(project_root, project, run_id)
report = backend.export_graph_result(artifact.result, "historical.csv")
```

GUI must not read `project.json` or a result artifact JSON to export history;
`load_project_run()` restores immutable provenance and `artifact.result` is the
only export input.

### Historical results and frontend mapping

For a selected record, load history with `load_project_run`. Historical displays
must use `artifact.case_snapshot`, `artifact.asset_snapshots`, and
`artifact.result`, not the current case/assets: current FMUs may be missing or
changed after a run. `UNKNOWN_RUN_ID`/`DUPLICATE_RUN_ID` are `CONFIG_ERROR`;
missing artifact reads are `PROJECT_IO_ERROR`; artifact/history inconsistency is
`PROJECT_FORMAT_ERROR`.

Suggested MATLAB Simulate-like presentation mapping is:

```text
Project / Model browser  → SimulationProject assets and cases
Model / parameter editor → ModelNodeConfig and GraphSimulationConfig
Graph canvas             → SimulationGraph / ModelNode / Connection
Run / Stop               → run_project_case / RunControl.request_stop()
Progress bar             → RunProgress
Result plots             → GraphSimulationResult
Run History              → SimulationProject.run_history
Historical viewer        → load_project_run
```

These are presentation responsibilities. FMI lifecycle, CVode, graph routing,
graph scheduling, project JSON, and artifact persistence remain backend-owned.

### Historical run comparison and basic scalar post-processing

Load each selected historical run first, then pass the immutable artifacts to
the comparison API. The comparison itself has no project-root, project, or run-ID
lookup parameters:

```python
artifact_a = backend.load_project_run(project_root, project, run_id_a)
artifact_b = backend.load_project_run(project_root, project, run_id_b)
comparison = backend.compare_project_runs((artifact_a, artifact_b))
```

`comparison.sources` preserves the supplied `ProjectRunArtifact` values and
their caller order as immutable provenance. Frontend display names, case
snapshots, asset snapshots, completion state, final time, and original graph
configuration must come from these artifacts rather than from the current
project. A stopped source contains only its recorded historical samples.

Each `ProjectRunSignalComparison` is identified structurally by `node_id` and
`variable_name`; comparisons are deterministically ordered by those fields.
Its series remain in caller artifact order and each `ProjectRunSignalSeries`
keeps its own native `timestamps` and raw `samples`. Frontends may overlay
different native x axes, but must not interpolate, resample, pad, align to a
common grid, or claim a frontend-derived curve is a backend result.

The backend emits a series for every run in the signal union. When a signal is
absent, its series has empty timestamps/samples and `MISSING_SIGNAL` statistics.
Only numeric scalar samples (excluding `bool`) have `AVAILABLE`
min/max/arithmetic-mean/final statistics. Arrays are retained as raw nested
samples with `ARRAY_SIGNAL` and are not expanded; strings, bools, and mixed
nonnumeric values use `NON_NUMERIC_SIGNAL`. Frontends can present these statuses
as N/A reasons, but must not replace the backend statistic definition, re-read
`results/*.json`, or re-run historical models.

### Final Phase 6 frontend handoff

The complete synchronous public handoff is:

```python
batch = backend.run_project_cases(
    project_root, state.project, case_ids, expected_revision=state.document_sha256,
)
state = backend.open_project_with_revision(project_root)
artifacts = tuple(
    backend.load_project_run(project_root, batch.updated_project, item.record.run_id)
    for item in batch.items
)
backend.export_graph_result(artifacts[0].result, export_path)
comparison = backend.compare_project_runs(artifacts)
```

Frontend code may call these synchronous APIs from its own worker thread, use
`ProjectBatchProgress` to present serial batch progress, overlay different
native timestamp axes, and display the backend-provided scalar statistics. It
must not parse `project.json` or result artifact JSON directly, invent batch
persistence, import infrastructure/FMPy, or interpolate frontend curves and
present them as canonical comparison results.

## 18. Phase 7 distributed execution additions

Phase 7 adds deployment selection without changing the public composition
boundary. GUI code continues to obtain `backend = create_backend()` and imports
`ExecutionPlan`, `WorkerDescriptor`, `WorkerEndpoint`, `NodePlacement`, and
`PlacementKind` only from `farcel.contracts`.

```python
backend.validate_graph(graph, graph_config)
backend.validate_execution_plan(graph, execution_plan)
result = backend.run_graph(
    graph,
    graph_config,
    execution_plan=execution_plan,
    on_progress=on_progress,
)
```

`execution_plan` is keyword-only. It answers where a graph node executes:
LOCAL keeps the existing local runtime path; WORKER names a declared
`worker_id` whose endpoint identifies an already-running localhost Worker.
Absent placement defaults logically to LOCAL. Frontends must validate both the
graph and the execution plan before starting a placed run, and display the
stable `EngineError` details if either validation or execution fails.

The GUI still owns its own worker thread and UI-thread signal marshaling.
`RunProgress` remains Coordinator-owned committed logical-time progress, and
`GraphSimulationResult` remains the only result source for plots. The GUI must
not access `WorkerRpcClient`, `TcpWorkerClient`, `RemoteNodeRuntime`, FMPy,
sockets, subprocesses, or any infrastructure module; it must not route signals
or connect Workers directly. The Coordinator preserves the normal explicit
Jacobi previous-checkpoint semantics for local, mixed, and multi-Worker graphs.

The supported deployment is pre-existing localhost Workers. Cloud Workers,
automatic discovery/start/restart/reconnect, cluster scheduling, and TLS/auth
are not frontend capabilities in this release. See
`FRONTEND_DISTRIBUTED_EXECUTION_GUIDE.md` for the focused handoff and
`DISTRIBUTED_EXECUTION_USER_GUIDE.md` for Worker operational setup.

## 19. Modelica 编译器环境查询

GUI 可通过默认 backend 查询 OpenModelica 是否已安装且可实际启动；它只能使用
Farcel-owned contract，不能扫描安装目录或调用 OMC：

```python
environment = backend.get_modelica_environment(
    compiler_path="D:/OpenModelica/bin/omc.exe"
)
if environment.is_available:
    show_compiler_version(environment.compiler_version)
else:
    show_environment_diagnostic(environment.diagnostic_message)
```

`ModelicaEnvironmentInfo.status` 为 `AVAILABLE`、`NOT_FOUND` 或 `UNUSABLE`，并带有
简体中文 `diagnostic_message`。显式路径是严格选择：无效路径返回 `NOT_FOUND`，不会静默
回退到其他位置。未传路径时，Farcel 依次检查 `OPENMODELICAHOME`、PATH 和常见 Windows
目录，并仅以一次 `omc --version` 的成功结果判定可用。

GUI 不得导入 `farcel.infrastructure.openmodelica`、调用 subprocess，或依赖 OMC/FMPy
对象。

## 20. Modelica 公共编译 API

默认 backend 提供同步的 `.mo` → FMI 2.0 Co-Simulation FMU 编译入口。前端先检测环境，
由用户选择或配置输出目录；目录必须在调用前已经存在：

```python
from pathlib import Path

from farcel import create_backend
from farcel.contracts import EngineError, ModelicaCompileRequest

backend = create_backend()
environment = backend.get_modelica_environment(
    compiler_path="D:/OpenModelica/bin/omc.exe"
)
if not environment.is_available:
    show_environment_diagnostic(environment.diagnostic_message)
else:
    request = ModelicaCompileRequest(
        source_path=Path("examples/modelica/FarcelFirstOrder.mo"),
        model_name="FarcelFirstOrder",
        output_directory=Path("artifacts/modelica-api"),
        compiler_path=Path("D:/OpenModelica/bin/omc.exe"),
    )
    try:
        compiled = backend.compile_modelica(request)
    except EngineError as error:
        show_compile_error(error.code, error.message, error.details)
    else:
        metadata = backend.load_fmu(compiled.fmu_path)
```

`compile_modelica(request)` 返回 `ModelicaCompileResult`，其中 `fmu_path` 是当前运行时
产物位置，`compiler_version` 是已验证 OMC 版本，`sha256` 是发布后文件的摘要。编译不会
自动运行 FMU；前端如需仿真，继续使用既有 `load_fmu()`、`validate_config()`、`run_fmu()`
与 `export_result()` 工作流。

同名 FMU 已存在时，后端返回 `MODELICA_OUTPUT_CONFLICT`，不会覆盖原文件。无效请求返回
带字段级 issues 的 `CONFIG_ERROR`；其他失败继续使用 Farcel 的稳定 `ErrorCode`。前端不
需要、也不得直接调用 `omc.exe`、生成 `.mos` 或解析 OMC stdout/stderr。

该调用是同步且可能耗时。PySide6 前端必须从自己的工作线程调用它，不能阻塞 GUI 主线程；
本后端不创建 Qt 工作线程，也不在本阶段提供异步编译 API。

## 21. Modelica Project 编译与来源登记

需要把编译结果纳入 Project 时，GUI 只能调用 backend 的 Project API，不能自行复制源文件、
修改 `project.json`、调用 OMC 或扫描构建目录。该工作流只支持已持久化的 schema `1.1` Project：

```python
from pathlib import Path

from farcel import create_backend
from farcel.contracts import EngineError, ModelicaAssetStagingRequest

backend = create_backend()
project = backend.open_project(project_root)
if project.schema_version == "1.0":
    # 这必须由用户确认后明确调用，绝不自动迁移。
    backend.migrate_project_schema(project_root)
    project = backend.open_project_with_revision(project_root).project

request = ModelicaAssetStagingRequest(
    project_root=project_root,
    source_path=Path("examples/modelica/FarcelFirstOrder.mo"),
    model_name="FarcelFirstOrder",
    compiler_path=Path("D:/OpenModelica/bin/omc.exe"),
)
try:
    registration = backend.compile_project_modelica(project, request)
except EngineError as error:
    show_compile_error(error.code, error.message, error.details)
else:
    project = registration.project
    asset = registration.staged_build.model_asset
    provenance = registration.staged_build.provenance
    assert provenance.fmu_asset_id == asset.asset_id
    state = backend.open_project_with_revision(project_root)
```

`compile_project_modelica(project, request)` 会先确认调用者持有的 Project 与磁盘内容一致，
再使用受控源快照编译和暂存 FMU，验证完整更新后的 Project，最后条件保存。成功返回的
`ProjectModelicaCompilation` 同时包含更新后的 `SimulationProject` 和本次已登记的
`ModelicaStagedBuild`。生成的 `ModelAsset` 可由后续前端模块库或 Graph 使用；本调用不会
自动创建 SimulationCase 或修改 Graph。

当 `project.json` 在编译期间被修改，后端返回 `PROJECT_CONFLICT`，GUI 应重新打开 Project，
不能盲目重试覆盖。若构建包已发布但 `pre_persist` 验证或登记保存失败，错误 details 中的
`unregistered_build` 会标识保留的 `build_id` 与 FMU 相对路径；GUI 不得自行删除它。
`backend.list_project_modelica_builds(project)` 可只读返回 provenance 元组，不扫描目录、
不重新编译，也不需要 OMC。

这两个编译 API 均是同步、可能耗时的调用。PySide6 GUI 必须在工作线程调用；GUI 不导入
infrastructure，不解析 OMC 日志，也不直接写 Project JSON。
