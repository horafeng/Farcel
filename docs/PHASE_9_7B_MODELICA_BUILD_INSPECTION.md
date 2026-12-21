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

## 状态与证据

优先级为：检查期间 Project revision 或文件观察变化、Project 关联冲突或正式/暂存同时存在为
`CONFLICTED`；文件或 Project 状态无法安全确认时为 `UNKNOWN`；缺失的已登记包、文件缺失、
历史散列失配或解析失败为 `CORRUPTED`；未登记且路径不存在为 `NOT_FOUND`；仅有带匹配 marker
的暂存目录为 `STAGING`，不表示编译完成；正式包经布局和 FMI 2 CS 检查通过而无登记关系为
`PUBLISHED_UNREGISTERED`；唯一登记关系、历史散列与 FMI 2 CS 检查均通过为 `REGISTERED`。
Project 无法读取时保留原 `PROJECT_IO_ERROR` / `PROJECT_FORMAT_ERROR`，不当作未登记。

散列状态 `MATCH`、`MISMATCH`、`NOT_VERIFIABLE`、`NOT_CHECKED` 分别表示与有效历史值一致、
不一致、没有可用历史值、尚未读取。历史未登记包可计算当前 SHA-256，但缺少历史对照和完整
provenance；其状态不证明文件原始性或可恢复性。schema 1.0 仅检查，不迁移；schema 1.1 的
历史值来自既有 `ModelAsset` 和 provenance。

检查验证 build ID、各受控路径组件、文件类型、marker 内容、严格目录白名单及文件 SHA-256，
检查前后复核身份与 Project revision。拒绝 symlink 和 Windows reparse point；不同平台与文件系统
对文件 ID/时间戳的支持不尽相同。路径检查与后续文件打开之间仍有 TOCTOU，不是抵抗任意恶意
本地进程的事务保证；marker 也不是防篡改证明。

FMU 元数据由既有 importer 读取，检查 `fmi_version` 和具体 Co-Simulation capability。
当前平台不可执行不等于 FMU 损坏；元数据检查也不等于加载 DLL、执行仿真或数值验收。
GUI 应展示状态、issues 以及当前和历史散列的区别，不自行扫描目录、推测恢复资格或执行清理。

## 验证与后续

本阶段新增文件系统单元、application 状态及使用仓库真实 FMI 2 CS fixture 的公开 API 测试；
该 fixture 是检查用途，不能宣称它来自真实 OMC 编译。普通测试不要求 OMC 或 PySide6。
实现提交 `5425f8827ba34606ab6dcbd6e3185d1f9229734a` 的
[Windows 默认 CI](https://github.com/horafeng/Farcel/actions/runs/50755120496) 在 Python 3.10
和 3.13 各运行 894 项、16 项跳过，均成功；同一提交的
[真实 OMC CI](https://github.com/horafeng/Farcel/actions/runs/50755120494) 使用
OpenModelica 1.26.3，31 项真实门禁测试全部通过、0 项跳过，并上传诊断日志。后续补充测试
未更改生产代码。

下一阶段候选是单独审查 manifest 的可信来源和显式、幂等恢复登记；本阶段没有实现这些功能。
