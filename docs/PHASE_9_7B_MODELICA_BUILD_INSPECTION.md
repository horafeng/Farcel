# Phase 9.7B：Modelica 构建包只读检查

## 公共调用

```python
from farcel import create_backend

backend = create_backend()
inspection = backend.inspect_project_modelica_build(project_root, build_id)
```

`build_id` 必须是 32 位小写十六进制。此方法同步读取磁盘，GUI 应在工作线程调用；不调用 OMC、
仿真或 Project 保存，不修改 Backend 的模型缓存。它仅检查指定 ID，不扫描所有构建包，也不授权
恢复或删除。`list_project_modelica_builds(project)` 仍是无 I/O 的 provenance 元组读取。

`ModelicaBuildInspection` 包含 `build_id`、`status`、`project_schema_version`、
`package_relative_path`、`source_exists` / `fmu_exists`（`None` 表示无法确认）、当前与历史
`source_sha256` / `fmu_sha256`、各自 `source_hash_status` / `fmu_hash_status`、
`model_asset`、`provenance`、`metadata`、`fmi2_cs`、`current_platform_cs_executable` 和
`issues`。`metadata` 是 Farcel-owned DTO。无法检查时相关字段为 `None`。

## 9.7B-FIX 的读取边界

1. 检查器接受普通本地绝对路径和相对路径。任何位置出现独立的 `..` 组件都拒绝，包括
   `link/..` 和 `missing/..`。不先调用 `abspath()` 或 `resolve()` 消除它们。相对路径只拼接
   一次当前工作目录。Windows 下拒绝盘符相对路径、无盘符的根路径、UNC、设备路径、
   保留名、带冒号的文件名和以点或空格结尾的组件。
2. Store 逐级用 `lstat` 检查根目录及其祖先，拒绝符号链接、junction 和带重解析点属性的组件。
   Repository、构建包检查、Importer 和复检共用通过检查的绝对根路径。Importer 仅收到该根下的
   固定 FMU 路径。入口的根目录或文档检查失败时，不调用 Repository 和 Importer。
3. `project.json` 必须是根目录下的普通文件，有可用的文件 ID，且只有一个硬链接。
   两次 `load_with_revision()` 前后及最终复检均核对根目录身份和文档身份，包括设备号、文件 ID、
   类型、大小、时间戳和属性。另比较两次读取的原始字节 SHA-256，以识别内容变化。
   即使换入相同内容的普通文件，文件 ID 变化也会使结果失效。检查器没有改变普通 Project 读写规则。
4. 仅检查指定构建的正式和暂存位置。正式包要求 marker、固定布局、源快照和 FMU 满足既有检查。
   检查前后比较文件观察值。只读查询不会编译、运行、保存、移动或清理构建包。

## 资产关联和 Windows 别名

唯一 provenance 必须通过 `fmu_asset_id` 指向唯一资产，源和 FMU 相对路径须与该 ID 的固定布局
一致。允许旧版自定义资产 ID。其他记录占用 `modelica-build-<build_id>`、重复使用已关联的
资产，或另有记录直接指向这两个路径，都会触发关联冲突。Case 节点正常使用已登记资产的
精确路径不冲突。

正式包完整时，检查器对其他 ModelAsset、来源快照、Case 节点和运行记录声明的路径去重。
先应用 `project_relative_path_issue()` 和本地路径限制，再从根开始逐级检查目录及文件类型。
只比较文件系统返回的设备号和文件 ID，不打开这些引用文件读取内容，也不遍历其他构建目录。
大小写别名遵循实际文件系统查找结果，硬链接共享身份，内容相同的独立副本不冲突。缺失的其他
路径当前没有物理文件可匹配。越界、链接、权限不足或身份不可用时，返回 `UNKNOWN` 和
`UNSAFE_BUILD_REFERENCE`。成功取得的引用身份在结束时再次比较，包括原先缺失的路径。

## 状态与证据

无效构建 ID 抛出 `CONFIG_ERROR`。根或文档不安全、缺失、无法读取时抛出 `PROJECT_IO_ERROR`，
格式错误保留 `PROJECT_FORMAT_ERROR`。这些错误中止调用，不能推断登记情况。
其余按下表从上到下判定，高优先级的变化或冲突覆盖正常状态。

| 观察 | Project 记录 | 结果和诊断 |
|---|---|---|
| 复检发现文档身份、revision、包或引用身份变化 | 任意 | `CONFLICTED`，`INSPECTION_CHANGED` |
| 正式和暂存目录同时存在，或登记关联有歧义、物理别名重合 | 任意 | `CONFLICTED`，`DUPLICATE_PACKAGE` 或 `BUILD_ASSOCIATION_CONFLICT` |
| 归属标记不符、路径或引用安全性无法确认、读取包出错 | 任意 | `UNKNOWN` |
| 没有正式包，暂存目录缺失或只有合法暂存目录 | 已登记 | `CORRUPTED`，`REGISTERED_PACKAGE_MISSING` |
| 两处都不存在 | 无登记 | `NOT_FOUND` |
| 只有合法暂存目录 | 无登记 | `STAGING`，可能仍在编译 |
| 缺少必要文件、来源合同无效、历史散列无效或失配 | 视情况 | `CORRUPTED` |
| 元数据无法解析或缺少预期的 FMI 2 CS 接口 | 任意 | `CORRUPTED`，Importer 报 `UNSUPPORTED_FMI` 或未分类异常时为 `UNKNOWN` |
| 正式包、引用检查和 FMI 2 CS 检查通过 | 无登记 | `PUBLISHED_UNREGISTERED` |
| 同上且两项历史散列均匹配 | 唯一合法登记 | `REGISTERED` |

当前 SHA-256 来自本次读取的源快照和 FMU。历史值分别来自 schema 1.1 的
`source_snapshot.sha256` 和 `ModelAsset.sha256`。schema 1.0 只读，不迁移。
`MATCH` 和 `MISMATCH` 表示与有效历史值一致或不一致。未登记包的当前散列没有历史依据，
标为 `NOT_VERIFIABLE`，不能证明原始性或恢复资格。未读取或比较失效时用 `NOT_CHECKED`。
关联冲突不展示元数据或匹配结论。观察变化时还清空存在性、散列值和关联对象，调用方应重新检查。

文件检查和按路径打开仍有时间差（TOCTOU）。并发替换再还原、复检后修改、底层文件 ID 复用
或时间戳精度受限可能逃过检测。没有跨进程锁、事务快照或防篡改保证，marker 仅用于归属检查。

FMU 元数据由既有 importer 读取，检查 `fmi_version` 和具体 Co-Simulation capability。
当前平台不可执行不等于 FMU 损坏；元数据检查也不等于加载 DLL、执行仿真或数值验收。
GUI 应展示状态、issues 以及当前和历史散列的区别，不自行扫描目录、推测恢复资格或执行清理。

## 验证与后续

9.7B-FIX 保留 26 项原测试，增加 28 项。Windows 本机用同一组 54 项测试对照
`9adb0d00112fc7e6b1df63a277dd52bb27a6d3b3`，修复前 22 项失败，修复后 50 项通过、
4 项真实符号链接测试因权限跳过。无需链接权限的路径检查、重解析点模拟、真实大小写别名
和硬链接测试均通过。可用以下命令复查。

```powershell
python -m unittest tests.unit.test_modelica_build_inspection_store tests.application.test_modelica_build_inspection tests.integration.test_modelica_build_inspection_public_api
```

以下为原 9.7B 的历史证据。原阶段新增文件系统单元、application 状态及使用仓库真实 FMI 2 CS fixture 的公开 API 测试；
该 fixture 是检查用途，不能宣称它来自真实 OMC 编译。普通测试不要求 OMC 或 PySide6。
实现提交 `5425f8827ba34606ab6dcbd6e3185d1f9229734a` 的
[Windows 默认 CI](https://github.com/horafeng/Farcel/actions/runs/50755120496) 在 Python 3.10
和 3.13 各运行 894 项、16 项跳过，均成功；同一提交的
[真实 OMC CI](https://github.com/horafeng/Farcel/actions/runs/50755120494) 使用
OpenModelica 1.26.3，31 项真实门禁测试全部通过、0 项跳过，并上传诊断日志。后续补充测试
未更改生产代码。

下一阶段候选是单独审查 manifest 的可信来源和显式、幂等恢复登记；本阶段没有实现这些功能。
