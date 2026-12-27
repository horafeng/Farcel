# Phase 9 — 前端交付说明

**从这里开始**　接入已有构建包时，先读下方“从未登记构建包到项目资产”，再运行
[公共工作流测试](../tests/integration/test_modelica_frontend_public_workflow.py) 中的
`test_frontend_can_preview_confirm_adopt_and_reopen_modelica_build`。
该用例用仓库 FMU 构造合成包。独立的真实编译证据见 [9.7C 实施验收](PHASE_9_7C_IMPLEMENTATION_ACCEPTANCE.md)。

| 集成任务 | 参考资料 |
| --- | --- |
| 旧 `feat/frontend` 兼容性和 PySide6 工作项 | [9.6A 联调准备](PHASE_9_6A_FRONTEND_INTEGRATION_READINESS.md)、[集成指南](FRONTEND_BACKEND_INTEGRATION.md)第 17、19–21 节。GUI 仍待独立联调和验收。 |
| 编译和登记 | [独立编译](PHASE_9_1D_MODELICA_PUBLIC_API.md)、[Project 编译](PHASE_9_2D_MODELICA_PROJECT_PUBLIC_API.md)、[后端范围](PHASE_9_BACKEND_FINAL_ACCEPTANCE.md) |
| 参数与输入 | [参数边界](PHASE_9_4A_MODELICA_PARAMETER_BOUNDARY.md)、[编辑器合同](PHASE_9_4B_PARAMETER_EDITOR_CONTRACT.md) |
| 手工验证 | [独立 CLI](PHASE_9_3A_MODELICA_CLI.md)、[Project CLI](PHASE_9_3B_MODELICA_PROJECT_CLI.md) |

## 边界与 DTO

前端只使用 `create_backend()`、`farcel.contracts` 和 `EngineError`。不得导入
`farcel.infrastructure`、运行 OMC、生成 `.mos`、解析 OMC 日志或直接修改 `project.json`。

使用 `ModelicaEnvironmentInfo` / `ModelicaEnvironmentStatus` 查询环境，
`ModelicaCompileRequest` / `ModelicaCompileResult` 完成独立编译，
`ModelicaAssetStagingRequest` / `ProjectModelicaCompilation` 完成 Project 登记。
来源展示使用 `ModelicaSourceSnapshot`、`ModelicaBuildProvenance`、`ModelicaStagedBuild` 和
`ModelAsset`。

## 编译和仿真

1. 调用 `backend.get_modelica_environment(compiler_path=omc_path)` 显示 `AVAILABLE`、`NOT_FOUND` 或
   `UNUSABLE` 的中文诊断。无可用 OMC 时保留已有 FMU 的导入、仿真以及构建包检查和采纳入口。
   `omc_path` 为用户选择的路径或 `None`。两种编译请求均传入同一设置。
2. 独立编译时构造 `request = ModelicaCompileRequest(source_path, model_name, output_dir, compiler_path=omc_path)`，
   将 `backend.compile_modelica(request).fmu_path` 交给既有导入流程。
3. Project 工作流先 `project = backend.open_project(project_root)`。若 schema 是 1.0，必须得到用户确认后
   显式调用 `project = backend.migrate_project_schema(project_root).project`。取消时保留原项目。
4. 构造 `request = ModelicaAssetStagingRequest(project_root, source_path, model_name, compiler_path=omc_path)`，
   调用 `registration = backend.compile_project_modelica(project, request)`。执行
   `project = registration.project` 更新 GUI，以 `registration.staged_build.model_asset` 更新模型库。
5. 用 `backend.list_project_modelica_builds(project)` 只读展示来源，并用
   `provenance.fmu_asset_id` 关联 `project.model_assets` 中的 `asset_id`。此方法仅列出传入对象中已登记的记录，无磁盘扫描。
6. 新 `ModelAsset` 可像普通 FMU 一样供用户加入模块库和 Graph；不会自动创建 Case 或连接。

用户选择运行后，依次调用 `load_fmu`、`validate_config`、`run_fmu`，将结果交给图表或 `export_result`。
`SimulationConfig.parameters` 仅用于初始化覆盖。输入分为 `initial_inputs` 和通信点上的 `input_schedule`。
以 `validate_config` 的字段级诊断为准。参数编辑、模型框、端口、Graph 连接和图表由前端实现。

## 从未登记构建包到项目资产

```text
打开 Project → 按 ID 检查构建包 → Preview Adoption
  → 展示项目、构建信息、散列、Manifest 和风险
  → 用户明确确认 → Adopt → 用 result.project 更新 GUI → 再检查 REGISTERED
```

### 1. 只读检查

`project_root` 取用户打开的本地项目目录。`build_id` 为 32 位小写十六进制，可由用户提供，
或从发布后登记失败的 `error.details["unregistered_build"]["build_id"]` 取得（该字段存在时）。
同时保留 `details["stage"]` 和 `details["unregistered_build"]["fmu_relative_path"]` 便于定位。
前端不扫描目录、不修补清单、不推断删除权限。以下片段使用同一个项目和 ID。

```python
from farcel import create_backend
from farcel.contracts import ModelicaAdoptionEligibility, ModelicaAdoptionRequest

backend = create_backend()
project = backend.open_project(project_root)
inspection = backend.inspect_project_modelica_build(project_root, build_id)
```

检查是同步磁盘 I/O，必须放在工作线程。返回 `ModelicaBuildInspection`。
下表使用 `ModelicaBuildStatus` 的成员名，Python 中直接比较枚举成员。

| `inspection.status` | 含义和界面操作 |
| --- | --- |
| `NOT_FOUND` | 未找到该 ID 的包和登记。核对项目与 ID。 |
| `STAGING` | 只有暂存包，可能仍在编译。保留并等待。 |
| `PUBLISHED_UNREGISTERED` | 正式包已发布且尚未登记。可发起只读预览，暂不允许写入。 |
| `REGISTERED` | 包与登记匹配。展示关联资产和来源，不重复追加。 |
| `CORRUPTED` | 必要文件、散列或 FMU 等校验失败。展示诊断并保留现场。 |
| `CONFLICTED` | 关联冲突、位置重复或检查期间发生变化。重新打开项目核对。 |
| `UNKNOWN` | 无法安全确认归属或读取状态。停止操作并展示原因。 |

`source_sha256` 和 `fmu_sha256` 是本次读数，`historical_source_sha256` 和 `historical_fmu_sha256` 来自登记。
按 `source_hash_status`、`fmu_hash_status` 区分匹配、失配、不可验证和未检查。`None` 表示无可用值。
`fmi2_cs` 与 `current_platform_cs_executable` 分别描述接口和本机执行能力。登记本身不保证可以运行。
路径限制见[只读检查说明](PHASE_9_7B_MODELICA_BUILD_INSPECTION.md)。

### 2. 预览并展示风险

```python
preview = backend.preview_project_modelica_adoption(project_root, build_id)
can_confirm = (
    preview.eligibility is ModelicaAdoptionEligibility.ELIGIBLE
    and preview.evidence is not None
)
```

`ModelicaAdoptionPreview` 包含本次复查的 `inspection`。以这次结果渲染确认页。
`ManifestStatus` 读取自 `preview.manifest_status`。`CONSISTENT` 表示清单与当前文件一致。
其余为 `ABSENT`（历史包缺清单）、`INVALID`、`UNSUPPORTED`、`UNSAFE` 或 `NOT_CHECKED`，均不能采纳。
Project 需为 schema 1.1。历史三项包可以检查，即使已登记，缺清单也不具备采纳资格。

| `ModelicaAdoptionEligibility` | 界面 |
| --- | --- |
| `ELIGIBLE` | 展示 `candidate_asset`、`candidate_provenance` 和全部 `issues`，允许用户选择确认或取消。 |
| `INELIGIBLE` | 无候选和证据，禁用确认。展示阻止采纳的原因。 |
| `ALREADY_REGISTERED` | 显示已登记的资产和来源，`evidence is None`，不再提交。 |

确认页列出项目根目录、`project_name`、`project_id`、构建 ID、相对路径、模型类名、编译器声明、
FMI 目标、源与 FMU 散列、清单状态以及可用时的 `preview.evidence.manifest_sha256`。
**必须显示 `MANIFEST_ORIGIN_UNVERIFIED`**。可提示用户“清单与当前文件一致，编译来源未经独立认证。请只采纳你信任的构建包。”
这一风险提示可以与 `ELIGIBLE` 同时出现。其他工具、模型名称或平台警告也应保留。

`ModelicaAdoptionEvidence` 绑定本次项目文档、构建包、引用、审核内容和预期写入结果。
仅保留当前预览返回的原对象，禁止自行构造、拼接、刷新或跨项目复用。

### 3. 仅在用户点击确认后提交

取消或关闭确认框时不调用 Adopt。只有 `can_confirm` 为真且用户已核对并明确点击确认，才在工作线程执行下段。
提交期间禁用重复点击。检查、预览和采纳均无需 OMC，采纳不重新编译或运行 FMU。

```python
request = ModelicaAdoptionRequest(
    project_root=project_root,
    evidence=preview.evidence,
    confirmed=True,
)
result = backend.adopt_project_modelica_build(request)
```

`ModelicaAdoptionResult.outcome` 为 `ModelicaAdoptionOutcome.ADOPTED` 时已完成条件保存和回读。
原证据严格匹配已登记结果时重放返回 `ALREADY_REGISTERED`，不会重复写入。两种成功结果都带有
`result.inspection`、`result.document_sha256`、`result.issues` 和最新的 `result.project`。

主线程收到结果后核对仍是同一项目和请求，执行 `project = result.project`，刷新资产和来源视图。
不要手工追加记录，也不要再次 `save_project`。随后在工作线程重新调用
`backend.inspect_project_modelica_build(project_root, build_id)`，检查 `ModelicaBuildStatus.REGISTERED`。
若状态有变，提示用户重新打开核对，禁止自动重试或回滚。

## 错误和线程

**工作线程**负责环境检测、独立或 Project 编译、项目打开与迁移、构建包检查、Preview、Adopt、
FMU 加载和运行、结果导出。**GUI 主线程**只做交互、确认、状态更新和显示，通过信号接收结果。
不要在主线程同步编译或做耗时磁盘操作。

捕获 `EngineError`，展示 `message`，根据 `code` 和 `details` 分流，不解析日志或 traceback。
检查、预览和采纳结果中的 `issues` 是 `ValidationIssue` 对象，读取 `issue.field`、`issue.code`、
`issue.message`。异常中的 `details.get("issues", ())` 则逐条按字典读取。

| 顶层 `ErrorCode` | 处理方式 |
| --- | --- |
| `CONFIG_ERROR` | 提示修正字段。旧项目需单独确认迁移。 |
| `PROJECT_CONFLICT` | 停止保存，重开项目核对关联。证据失效时重新预览，再由用户确认。 |
| `PROJECT_IO_ERROR` | 核对目录、权限、文件可读性和写入状态，保留构建包。 |
| `PROJECT_FORMAT_ERROR` | 项目文档格式异常，停止写入，提示检查原文档或备份。 |
| `MODELICA_COMPILER_NOT_FOUND` / `MODELICA_COMPILER_UNUSABLE` | 提示选择可用 OMC。 |
| `MODELICA_OUTPUT_CONFLICT` | 请用户更换输出，不覆盖原文件。 |

| 诊断 `issue.code`（不作为顶层错误码比较） | 界面动作 |
| --- | --- |
| `ADOPTION_CONFIRMATION_REQUIRED` | 缺少明确确认。`confirmed=False` 会返回 `CONFIG_ERROR` 和 `NOT_WRITTEN`。 |
| `MANIFEST_HASH_MISMATCH` | 清单与文件散列不符。阻止采纳，禁止自行改写清单。 |
| `BUILD_ASSOCIATION_CONFLICT` | 资产或来源关联冲突。展示冲突并请求人工核对。 |
| `POST_SAVE_UNVERIFIED` | 保存后未能验证，`stage=post_verify`。不得显示成功或假定未写入。 |

采纳失败优先查看 `details.get("write_state")`。`NOT_WRITTEN` 表示本次未写入。
`UNKNOWN` 表示写入结果未知，`WRITTEN_UNVERIFIED` 表示已执行保存但未验证。
后两者先重开项目并按 ID 复查，禁止盲目重试、覆盖、清理或自动回滚。缺少字段也不能推断未写入。

用户提供的绝对 OMC 路径只用于当前机器，不会作为 Project provenance 保存。

## 当前未提供

没有 GUI 源码编辑器、多文件 Modelica Package 编译、FMI 1/3 或 Model Exchange 编译、自动迁移、
构建包自动恢复/删除/重编译、后台队列 API 或 Project JSON 直接编辑。
