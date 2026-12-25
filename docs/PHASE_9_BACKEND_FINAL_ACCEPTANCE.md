# Phase 9 — Modelica 后端最终验收

## 验收范围

Phase 9 建立了单个 Modelica `.mo` 文件经 OpenModelica 编译为 FMI 2.0 Co-Simulation FMU，
再由既有 Farcel 运行时加载、验证、仿真和导出的完整后端链路。本文件描述已实现能力，
不表示 main 已合并或 PySide6 GUI 已实现。

## 分阶段成果

| 阶段 | 已完成成果 |
| --- | --- |
| 9.0 | 真实 OMC → FMU → Farcel 可行性、数值和 CSV 验证。 |
| 9.1A–D | 环境检测、编译合同、受控 OMC adapter 和独立编译公共 API。 |
| 9.2A–D | 来源合同、源快照/构建包、schema 1.1、显式迁移、持久化和 Project 登记。 |
| 9.3A–B | 独立和 Project Modelica CLI。 |
| 9.3C | CLI 退出码、未登记构建包诊断、全链路回归和交付审计。 |
| 9.4 | [参数和输入边界](PHASE_9_4B_PARAMETER_EDITOR_CONTRACT.md)。初始化参数覆盖、初始输入、通信点更新及提前或延迟一步的回归检测。 |
| 9.5A–B | [兼容性矩阵](PHASE_9_5A_MODELICA_COMPATIBILITY_MATRIX.md)覆盖一阶、二阶和纯代数模型。[可选真实 OMC CI](PHASE_9_5B_OPTIONAL_OPENMODELICA_CI.md)固定 1.26.3。 |
| 9.6A | [前端集成准备](PHASE_9_6A_FRONTEND_INTEGRATION_READINESS.md)和公共消费者测试。9.6B 的 PySide6 联调仍待前端验收。 |
| 9.7A | [构建包生命周期设计](PHASE_9_7A_MODELICA_BUILD_LIFECYCLE_DESIGN.md)，明确发布、登记与保留边界。 |
| 9.7B / FIX | [按 ID 只读检查](PHASE_9_7B_MODELICA_BUILD_INSPECTION.md)，验证路径、文件身份、散列和资产关联。 |
| 9.7C1–C2 | Manifest 合同、暂存写入、双布局检查，新构建默认发布四项。 |
| 9.7C3–C4 | 显式采纳服务、公共 Backend API、CLI 预览与确认登记。 |
| 9.7C5 | [真实 OMC 端到端验收](PHASE_9_7C_IMPLEMENTATION_ACCEPTANCE.md)，验证发布后冲突、采纳、幂等重放及仿真。 |

## 支持范围和公共 API

支持单个 `.mo`、一个普通或点分限定类名、FMI `2.0`、Co-Simulation `cs`、本地同步编译。
不会自动运行 FMU。公开调用为：

```python
from farcel import create_backend
from farcel.contracts import ModelicaAssetStagingRequest, ModelicaCompileRequest

backend = create_backend()
environment = backend.get_modelica_environment(compiler_path=None)
compiled = backend.compile_modelica(ModelicaCompileRequest(source_path, model_name, output_dir))

# Project 编译是另一条入口。旧项目未确认迁移时停留在原版本。
project = backend.open_project(project_root)
if project.schema_version == "1.0" and user_confirmed_migration:
    project = backend.migrate_project_schema(project_root).project
if project.schema_version == "1.1":
    request = ModelicaAssetStagingRequest(project_root, source_path, model_name)
    registration = backend.compile_project_modelica(project, request)
    builds = backend.list_project_modelica_builds(registration.project)
```

独立编译使用 `ModelicaCompileRequest`；Project 编译使用
`ModelicaAssetStagingRequest`。contracts、结果和错误不会泄露 OMC、subprocess、FMPy 或 Qt。
创建 Backend、查询来源和采纳现有包均不启动 OMC。环境探测可调用版本命令，编译需可用的 OMC。

环境检测优先接受显式 OMC 路径；否则依次检查 `OPENMODELICAHOME`、PATH 和常见 Windows
目录，并以真实 `omc --version` 判定可用性。显式无效路径不回退。

## Project 与数据安全

Project 1.0 可读、可保存、可运行，普通打开/保存绝不自动升级。用户必须明确调用迁移才能得到
1.1 和由迁移服务命名的备份。schema 1.1 可持久化 `modelica_build_provenance`。
`ModelAsset.sha256` 是 FMU 散列唯一权威；`ModelicaSourceSnapshot.sha256` 标识保存的源快照。

Project schema `1.1` 定义项目资产及来源登记，Manifest schema `1.0` 定义单个包的清单。
两套版本独立演进。C2 起，新发布的 Project 构建包根目录有四项，临时 `compiler-output/` 不发布。

```text
modelica-builds/
  build-<build_id>/
    .farcel-modelica-staging
    manifest.json
    source/
      model.mo
    model/
      model.fmu
```

源快照和 FMU 路径相对 Project，整体移动后可复验。历史三项包仍可检查，缺少清单时不能采纳。

Project 登记是乐观条件保存：编译前记录 project.json 散列，保存前再次检查。陈旧对象或并发
修改返回 `PROJECT_CONFLICT`，不默默覆盖。最终散列检查与 `os.replace()` 之间仍有有限的
跨进程 TOCTOU 窗口；它不是数据库事务或全局文件锁。

若构建包已发布但 `pre_persist` 验证或条件保存失败，保留错误码和已有详情（包括 `conditional_save` 等阶段）。
原错误未标注阶段时使用 `project_persistence`。前端可读取以下诊断字段。

```text
details.stage
details.unregistered_build.build_id
details.unregistered_build.fmu_relative_path
```

## 已发布构建包的显式采纳

1. 用诊断中的 ID 调用 `inspect_project_modelica_build`。`PUBLISHED_UNREGISTERED` 表示已发布但未登记。
2. `preview_project_modelica_adoption` 只读复核。`ManifestStatus.CONSISTENT` 仅表示清单与当前文件一致。
   `MANIFEST_ORIGIN_UNVERIFIED` 提醒用户编译来源未经独立认证。以 `ELIGIBLE` 和返回的证据决定能否请求确认。
3. 用户核对并确认后，`adopt_project_modelica_build` 复检原证据，条件追加资产和来源并回读。
   `ADOPTED` 表示登记成功，检查状态为 `REGISTERED`。使用 `result.project` 刷新界面。
4. 已登记且复核通过的包再次预览返回 `ALREADY_REGISTERED`，无新证据。与原证据严格匹配的重放也返回
   `ALREADY_REGISTERED`，不追加第二份记录。发生变化时重新预览并确认，禁止自动重试。

详细调用顺序和保存结果不确定时的处理见[前端交接](PHASE_9_FRONTEND_HANDOFF.md)。

## CLI

```text
farcel modelica env [--omc PATH] [--json]
farcel modelica compile SOURCE_MO --model NAME --output-dir PATH [--omc PATH] [--timeout SECONDS] [--json]
farcel modelica project migrate --project-root PATH [--json]
farcel modelica project compile --project-root PATH --source PATH --model NAME [--omc PATH] [--timeout SECONDS] [--json]
farcel modelica project list --project-root PATH [--json]
farcel modelica project preview-adoption --project-root PATH --build-id ID [--json]
farcel modelica project adopt --project-root PATH --confirm-adopt [--json]
```

先核对 `preview-adoption --json` 的结果和风险。确认后将该次完整 JSON 原样送入 `adopt` 的标准输入。
预览命令成功只说明完成查询，仍须检查 `eligibility`。使用 `--json` 时，成功结果写入 stdout，
`EngineError` 错误 JSON 写入 stderr。运行时错误
退出码为 1；argparse 参数错误或缺失子命令为 2。`env` 的 `NOT_FOUND` / `UNUSABLE` 是完成的
环境查询摘要，仍返回 1。

## 最终真实验证

本机 OpenModelica 1.26.3 已验证：安装后的 CLI 检测 OMC、编译 `FarcelFirstOrder.mo`、检查和
运行 FMU；第二次同名编译由 `MODELICA_OUTPUT_CONFLICT` 拒绝且原 SHA-256 不变。临时 Project
1.0 显式迁移到 1.1、检查备份、CLI 编译登记、重开和查询 provenance、复制 Project 后的相对
路径和散列复验均通过。T=0.5、u=1、0–2 s、步长 0.01 的 `y` 对解析解
`1 - exp(-t / 0.5)` 最大绝对误差不超过 0.03。

默认 Windows CI 在 Python 3.10/3.13 执行后端回归，不安装 OMC。独立的
[C5 真实 OMC 工作流](https://github.com/horafeng/Farcel/actions/runs/51698987843)
在 Windows x64、Python 3.13、OpenModelica 1.26.3 下通过 32/32 项，零跳过。
采纳后一阶模型的 201 个样本最大绝对误差约 0.00371。

9.3C 历史记录中，本机 Python 3.13 显式开启真实 OMC 集成，855 项测试通过、6 项条件跳过、0 失败。
安装后的 CLI 也实际验证了根/嵌套帮助退出码为 0，`farcel modelica` 与
`farcel modelica project` 缺失子命令退出码为 2。

## 边界

**已完成**　编译、来源追溯、资产登记、按 ID 检查、显式采纳、CLI 和 FMI 2 CS 运行链路。

**编译范围**　仅单文件、单模型、FMI 2.0 Co-Simulation。来源追溯不保证跨工具链逐字节复现 FMU。

**未提供**　多文件 Package 依赖、FMI 1/3 或 Model Exchange 编译、GUI 源码编辑器、异步编译、
构建包自动扫描、自动采纳、自动删除、自动重编译、自动缓存和 Project 自动迁移。

**本次后端验收不含**　新 FMU runtime、FMPy/CVode 替换、Graph/Worker 协议改造、数据库/云服务、
PySide6 GUI、PR 或 main 合并。
