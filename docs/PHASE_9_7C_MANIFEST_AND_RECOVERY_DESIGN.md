# Phase 9.7C-PLAN — Modelica 构建清单信任模型与显式恢复登记

> **历史设计说明**　下文保留 9.7B-FIX 基线上的设计冻结稿，文中的“当前”和“未来”均指设计时点。
> C1–C5 已完成清单生成、双布局检查、显式采纳及真实 OMC 验证。现行行为和证据见
> [实施验收记录](PHASE_9_7C_IMPLEMENTATION_ACCEPTANCE.md)，公共调用见[前端交接](PHASE_9_FRONTEND_HANDOFF.md)。

**待架构评审的设计冻结稿** · 审计基线 `0cd08b717dafe171ee36931a14ba6843f9778ccc`（9.7B-FIX）

本文只交付设计。第 1 节描述已实现的行为，其余章节规定未来实现的约束和验收条件。当前版本没有生成清单、采纳构建包或修复 Project 的能力。文中的新名称均为合同草案，不能直接调用。

## 1. 当前实现审计

### 1.1 布局与发布顺序

下图中的 `<id>` 是 `uuid.uuid4().hex` 生成的 32 位小写十六进制字符串。左右两种位置表示同一工作区在发布前后的形态，正常情况下不会同时存在。

```text
<project-root>/
├── project.json
├── .farcel-modelica-staging/
│   └── build-<id>/
│       ├── .farcel-modelica-staging    内容恰为 <id>
│       ├── source/model.mo
│       ├── compiler-output/            编译器输出，仅暂存期存在
│       └── model/model.fmu             发布准备时才复制到此处
└── modelica-builds/
    └── build-<id>/
        ├── .farcel-modelica-staging    发布后仍保留
        ├── source/model.mo
        └── model/model.fmu
```

```mermaid
flowchart TD
    A["compile_project_modelica"] --> B["读 revision，要求 schema 1.1 和调用者 Project 一致"]
    B --> C["ProjectValidator 预检"]
    C --> D["创建工作区和 marker，复制并校验源快照"]
    D --> E["编译快照，复核源与编译结果"]
    E --> F["在内存构造 ModelAsset 和 provenance，校验关联"]
    F --> G["核对编译输出，排他复制 FMU，复算散列，移除临时输出"]
    G --> H["严格检查布局，确认目标未占用，rename 发布"]
    H --> I{"发布后资产复核"}
    I -->|失败| J["现有逻辑尝试撤销本次发布"]
    I -->|通过| K["返回 ModelicaStagedBuild，追加两条记录"]
    K --> L["pre_persist 校验和条件保存"]
    L -->|失败| M["保留正式包，返回定位信息"]
    L -->|成功| N["返回 ProjectModelicaCompilation"]
```

- [ProjectModelicaService.compile_and_register](../src/farcel/application/project_modelica_service.py) 在编译前取 revision。[ModelicaAssetStagingService.stage](../src/farcel/application/modelica_asset_staging.py) 在发布前已构造两个值对象，发布后才把它们交回登记服务。这里以源码校正 [9.7A](PHASE_9_7A_MODELICA_BUILD_LIFECYCLE_DESIGN.md) 流程简图中的构造顺序。
- [LocalModelicaAssetStore](../src/farcel/infrastructure/project/modelica_asset_store.py) 比较原文件复制前后及快照的 SHA-256。编译前后再次核对快照。[OpenModelicaCompiler](../src/farcel/infrastructure/openmodelica/compiler.py) 检查 ZIP、XML、FMI 2.0、CS 标识及相应 Windows x64 DLL 条目。Store 校验输出位置和散列，再复制到固定文件名。发布前失败时，现有流程尽力清理自有暂存资源。
- 发布后的 `ProjectAssetValidator.check` 失败与后续登记失败处理不同。前者尝试 `discard_published_build`，后者保留包及原错误码，附带 `details.stage`、`details.unregistered_build.build_id` 和 `details.unregistered_build.fmu_relative_path`。这些字段只能定位候选包。当前编译登记成功后直接返回内存结果，没有执行下文设计的保存后复检。
- 独立 `compile_modelica` 只生成独立 FMU。它不经过上述 Project 发布流程，清单方案也不改变该入口。

### 1.2 已有合同和能力缺口

| 已有实现 | 可以复用 | 仍需补齐 |
|---|---|---|
| [来源合同](../src/farcel/contracts/modelica_provenance.py) 和 [Project 合同](../src/farcel/contracts/project.py) | `ModelicaBuildProvenance` 保存 `build_id`、`source_snapshot(relative_path, sha256)`、`model_name`、`compiler_name`、`compiler_version`、`fmi_version`、`fmu_type`、`fmu_asset_id`。通过最后一项关联 `ModelAsset(asset_id, display_name, relative_path, sha256)` | 未登记包缺少独立留存的类名和编译器声明。Project 内 FMU 散列仍只存于资产 |
| [检查合同](../src/farcel/contracts/modelica_inspection.py) 和 [检查服务](../src/farcel/application/modelica_build_inspection.py) | `ModelicaBuildInspection` 提供七种状态、ID、schema、包相对路径、文件存在性、当前与历史散列及比较状态、关联对象、元数据、FMI 2 CS 和本机可执行性、issues。七种状态见第 4 节 | 未提供清单检查、确认时的 revision、文件身份摘要或写入资格。内部 `ModelicaBuildFiles.identity` 不能直接当作公共授权 |
| [检查 Store](../src/farcel/infrastructure/project/modelica_build_inspection_store.py) | 固定根、文档身份、文件读取前后检查、引用别名检测、严格布局。检查服务复读文档和包 | 目前多出 `manifest.json` 会触发 `UNKNOWN`。发布端也会拒绝第四项。需要两套精确布局、限长读取、清单和链接数复查 |
| [JSON Repository](../src/farcel/infrastructure/project/json_repository.py) | `load_with_revision` 读取原始字节并返回 `ProjectRevision(project, document_sha256)`。`save_if_unchanged` 编码时检查 1.1 关联，写同目录临时文件、flush、fsync，复读当前文档比较 SHA-256，最后 `os.replace` | 不一致报 `PROJECT_CONFLICT`。常规读取检查字段结构，不能代替语义验证。最终比较与替换是两个操作，未提供跨进程事务 |
| [端口](../src/farcel/contracts/ports.py)、[装配](../src/farcel/backend.py) 和 [Engine](../src/farcel/application/engine.py) | `create_backend()` 注入 Repository、Store、Importer 和服务。检查直接调用 `ModelImporter.load`，避开 `load_fmu` 对模型缓存的写入。`list_project_modelica_builds(project)` 仅返回已有记录 | 需要共享一次完整观察的内部实现、只读预览和显式写入服务。列表无法发现丢失记录 |

## 2. 设计决策与不可妥协的安全原则

1. **只允许采纳当前包（Adopt）。** 用户针对一个 Project 和一个已发布构建，确认将当前内容及包内声明写入登记表。不得宣称恢复了丢失的原始记录、证明编译器身份或确认 FMU 安全可执行。
2. **先支持读取，再启用生成。** 新包只在暂存区生成一次清单，随目录发布。已发布包只读。旧包不补写。已存在但无效的清单不得按缺失处理。
3. **路径由后端推导。** 只接受 Project 根和构建 ID。清单中的路径只供等值校验。检查、预览和采纳均不扫描其他构建目录，不执行 OMC、仿真、实例化、删除、移动、修补或缓存。
4. **无确认、无完整证据、有关联歧义或观察变化时均禁止新增登记。** 用户确认不能越过技术校验。任何调用都要从磁盘重新取证。永久有效的确认票据和强制覆盖选项均不提供。
5. **只向可安全读取且有效的 schema 1.1 追加一对记录。** 保留既有资产、来源、Case 和运行记录。文档损坏时先由独立流程恢复有效 Project，再重新预览。不能根据一个包重建整个 Project，也不能把读取失败解释为零条记录。
6. **只有复读验证完成才报告登记成功。** 写入后无法确认时明确报告写入阶段，不盲目重试、不回滚、不清理。按本地单写者场景设计，不承诺多个任意写入者之间的强一致性。

## 3. Manifest v1 的文件合同

### 3.1 内容与映射

文件固定为 `modelica-builds/build-<id>/manifest.json`。示例中的 ID 和散列仅演示格式，不代表任何真实编译结果。

```json
{
  "manifest_schema_version": "1.0",
  "build_id": "0123456789abcdef0123456789abcdef",
  "model_name": "FarcelFirstOrder",
  "source": {
    "relative_path": "modelica-builds/build-0123456789abcdef0123456789abcdef/source/model.mo",
    "sha256": "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"
  },
  "fmu": {
    "relative_path": "modelica-builds/build-0123456789abcdef0123456789abcdef/model/model.fmu",
    "sha256": "bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb"
  },
  "compiler": {
    "name": "OpenModelica",
    "version": "1.26.3"
  },
  "fmi": {
    "version": "2.0",
    "interface_type": "cs"
  }
}
```

| 字段 | v1 约束与来源 |
|---|---|
| `manifest_schema_version` | 字符串 `"1.0"`，独立于 Project schema。未知版本停止解释 |
| `build_id` | 严格匹配 `[0-9a-f]{32}`，与请求、实际目录名后缀和 marker 原始内容一致，无换行 |
| `model_name` | 编译请求的 Modelica 类名，复用 `is_supported_modelica_model_name`，与 provenance 同名字段逐字一致 |
| `source` | 对应 `ModelicaSourceSnapshot`。只允许上例以实际 ID 替换得到的路径和快照原始字节 SHA-256 |
| `fmu` | 对应 `ModelAsset.relative_path` 和 `sha256`。只允许固定 FMU 路径和打包副本原始字节 SHA-256 |
| `compiler` | 来源于 `ModelicaCompiler.compiler_name` 与 `ModelicaCompileResult.compiler_version`，映射到来源记录同义字段。产品名和版本各为 1～128 个 ASCII 字符，首字符为字母或数字，后续仅字母、数字、点、下划线、加减号。使用已提取的版本值，禁止原样记录进程输出 |
| `fmi` | `version="2.0"`、`interface_type="cs"`，分别映射到 `fmi_version`、`fmu_type`。检查元数据时映射到 `InterfaceType.CO_SIMULATION`，其枚举值为 `co_simulation` |

两个 SHA-256 均为 64 位小写十六进制。清单不携带资产 ID、显示名、Project 根、原始源路径、编译器路径、时间戳、用户名、环境变量、命令行、日志、令牌或密码。资产 ID 是 Project 的关联决策。清单不绑定原 Project，复制进另一项目的同布局包仍须明确选择目标项目，无法证明原归属。

### 3.2 编码、定位与读取

- 文件限 **64 KiB**，含尾部换行。写入使用无 BOM 的 UTF-8、固定字段顺序、两空格缩进和末尾 LF。读取限制为上限加一字节，拒绝超限、非法编码、BOM、尾随第二个值、非对象根、错误类型、缺项和未知字段。所有叶子均为字符串。拒绝数组、非有限数、过深嵌套和任意层解码后重名的键。先检查重复键和版本，再按该版本严格检查字段集合。不得依赖默认 JSON 同名键覆盖行为。
- 先按 [9.7B-FIX](PHASE_9_7B_MODELICA_BUILD_INSPECTION.md) 拒绝原始 `..`、不安全 Windows 路径、祖先和根的 symlink、junction、reparse point。只固定一次绝对根。文件定位一律由根、合法 ID 和常量拼接。对清单路径先执行 `project_relative_path_issue()`，再逐字符比较固定项目相对路径。大小写、分隔符或别名不同即拒绝，绝不按清单内容打开另一个文件。
- 目录及文件逐级 `lstat`。清单须是有稳定文件 ID、链接数为 1 的普通文件。打开前后和读完后核对路径及句柄身份，复用现有 Windows `fstat` 与 `lstat` 可比字段规则。校验和解析使用同一份受限字节。把清单存在性、文件身份、链接数和原始字节 SHA-256 纳入复检，格式化变化也会使旧确认失效。清单不存自身散列。
- 仅接受旧根集合 `{.farcel-modelica-staging, source, model}` 或该集合精确增加 `manifest.json`。两个子目录仍分别只含 `model.mo`、`model.fmu`。目录枚举与固定位置探测必须一致。大小写变体、悬空链接、读取失败或多余项均不得降级为旧布局。暂存区即使已有清单也不得采纳。

### 3.3 生成时点和发布失败

在 `stage()` 完成来源合同验证后，由 Application 从同一对候选对象构造清单值。交给 `publish_verified_build`，在 Store **核对打包副本、复核源、移除 compiler-output 之后，检查发布布局和 rename 之前** 排他创建。写入前对原始根和工作区采用检查器同等级的路径保护，不能仅依赖暂存器已有的 `resolve(strict=True)`。文件写入后 flush、fsync、关闭、按同一读取合同复读，与候选对象及重新计算的两项散列比较。拒绝已有同名项或目录冲突。新发布路径必须有且仅有四项。

任何写入、复读、身份、布局或散列失败都中止发布和登记，不回退到无清单发布。涉及归属不明的工作区须保留并报告，不扩大原有清理范围。发布后追加登记前再核对正式清单与同一候选对象，专门的清单复核失败应保留正式包和定位诊断，不进入删除分支。独立编译器、运行器和用户历史目录不参与清单生成。

## 4. 信任模型和状态判定

### 4.1 三种证据分开显示

| 问题 | 比较依据 | 能给出的结论 |
|---|---|---|
| 当前文件完整性 | 从固定文件重算源和 FMU 散列，对比清单 | 观察时内容与声明一致。文件与清单被一起替换时仍可能相符 |
| 来源记录一致性 | 另与 Project 中的来源、资产、路径、ID 关联及历史散列比较 | 可发现两处记录分歧。两份本地可写文件不构成独立认证 |
| 来源真实性 | v1 没有外部信任根 | 无法证明谁编译、使用哪个真实编译器、此 FMU 由该源码生成或包从未被更改。用户确认也不增加这些证明 |

**A．已登记。** 对记录逐项比较第 3 节映射，检查唯一 build ID、唯一关联、两项历史散列、两项清单散列与两份实物。既有 `display_name` 允许用户自定义。Importer 返回的 `fmi_version` 必须为 `2.0`，`interface_types` 必须包含 CS，同时包含其他接口不构成失败。清单与来源声明不一致时不得报告 `REGISTERED`，也不得选择其中一份覆盖另一份。

**B．未登记且有清单。** 只有包内一致性。即使所有数值都和清单吻合，`historical_source_sha256`、`historical_fmu_sha256` 仍为空，两项历史比较仍为 `NOT_VERIFIABLE`。允许预览当前候选，不自动登记。显示“来源未经独立认证”。确认表示愿意采纳当前文件和声明，不能当作后续加载原生代码的安全许可。

**C．历史包无清单。** 沿用原七态检查。已登记且符合原合同的包可继续为 `REGISTERED`，包括自定义资产 ID。未登记且满足旧检查的包仍为 `PUBLISHED_UNREGISTERED`，禁止 Adopt。保留普通 `load_fmu` 能力，不推测类名、不伪造版本、不补清单。用户可另行从受信源码发起新编译，产生新 ID。

**降级边界。** schema 1.1 没有“此包原本必须有清单”的字段。跨进程删除清单后，精确旧布局和历史包可能无法区分。所有无清单包一律标明“缺少清单，未验证清单历史”，永远不能据此新增登记。同一次预览到提交期间消失则拒绝。旧版 9.7B 检查器遇到四项包会报告 `UNKNOWN`，只能承诺新版读旧包。不得建议用户删除清单来适配旧客户端。

Modelica 类名、FMU 的 `ModelMetadata.model_name`、`generation_tool` 分别展示。现有合同未保证限定类名和导出名称逐字一致，工具字段也可缺失或自报。差异必须提示，不能从这些字段反推或替换编译来源。v1 要求类名符合合同且与已有 provenance 一致，强制验证实际 FMI 版本与 CS 接口。当前平台 CS 不可执行单独提示，不据此将文件判损，也不把登记视为运行验收。

### 4.2 检查和采纳决策表

保留 `ModelicaBuildStatus`。下表按优先级裁决，初始根或文档无法安全读取时先抛出既有稳定错误。独立列出拟新增的 `manifest_status`。在安全路径未确认时停止读盘。采纳资格还须通过第 5 节的 Project 和确认检查。

| 首个适用条件 | 检查结果 | 清单结论或诊断 | 写入 |
|---|---|---|---|
| 复检检测文档、包、清单、引用或 revision 变化 | `CONFLICTED` | `INSPECTION_CHANGED` | 禁止 |
| 正式和暂存并存、ID 重复、部分登记、错误关联、路径或物理身份冲突 | `CONFLICTED` | `DUPLICATE_PACKAGE` 或 `BUILD_ASSOCIATION_CONFLICT` | 禁止 |
| marker 不匹配、布局多项、不安全路径、文件不可读或身份不确定 | `UNKNOWN` | 无法安全检查 | 禁止 |
| 无正式包且有登记，含仅有合法暂存目录 | `CORRUPTED` | `REGISTERED_PACKAGE_MISSING` | 禁止 |
| 无登记且无正式包 | 仅有合法暂存为 `STAGING`，两处均无为 `NOT_FOUND` | 未检查 | 禁止 |
| 正式包缺必要文件、可判定的 JSON 或已支持版本清单格式非法、ID 或固定路径不符 | `CORRUPTED` | 缺项或清单无效 | 禁止 |
| 清单版本未知或超出大小限制 | `UNKNOWN` | 不支持或超限 | 禁止 |
| 实物与清单或 Project 散列不符、历史记录无效、清单与来源字段不同 | `CORRUPTED` | 保留具体失配字段 | 禁止 |
| FMU 解析失败、可解析但版本或接口不符 | `CORRUPTED` | 沿用现有 Importer 对 `UNSUPPORTED_FMI` 或未分类异常的 `UNKNOWN` 分支 | 禁止 |
| 精确旧布局，既有检查通过 | 有登记为 `REGISTERED`，否则为 `PUBLISHED_UNREGISTERED` | `ABSENT` | 禁止 |
| 四项包通过，合法唯一登记 | `REGISTERED` | `CONSISTENT` | 最多只读幂等返回 |
| 四项包通过，完全无登记或其他引用 | `PUBLISHED_UNREGISTERED` | `CONSISTENT` | 可申请显式采纳 |

观察失效时清空旧 metadata、能力、关联及散列观察，比较回到 `NOT_CHECKED`。稳定关联冲突也不得保留误导性的 `MATCH` 或可执行结论。稳定的历史比较只说明该项与 Project 的关系，不能替代清单状态。任何冲突均不发放新增登记的确认摘要。

## 5. 显式采纳、幂等与失败处理

### 5.1 两次独立检查和一次条件保存

```mermaid
sequenceDiagram
    actor U as 用户
    participant G as GUI 或 CLI
    participant A as 采纳服务
    participant I as 检查服务及 Store
    participant R as Project 仓库
    G->>A: 预览目标根和构建 ID
    A->>I: 完整观察，含 Project revision 和关联
    I-->>A: 当前证据、清单和状态
    A-->>G: 资格、拟登记内容、风险、确认摘要
    G->>U: 展示目标及未经认证的声明
    alt 取消或不具资格
        G-->>U: 结束，不写盘
    else 明确确认
        U->>G: 采纳指定构建
        G->>A: 原确认摘要及显式确认
        A->>I: 从磁盘重新检查全部证据
        alt 已证实相同登记
            A-->>G: ALREADY_REGISTERED，零写入
        else 失效、冲突或不合格
            A-->>G: 拒绝，要求重新检查
        else 仍为同一合格候选
            A->>A: 只追加两项并校验完整 Project
            A->>I: 保存前再次核对证据和 revision
            A->>R: save_if_unchanged
            alt 条件保存失败或结果不明
                A-->>G: 保留包，报告写入阶段
            else 保存已返回成功
                A->>I: 复读新 Project，重新检查登记和包
                alt 内容、状态和预期一致
                    A-->>G: ADOPTED，返回复读结果
                else 复检失败
                    A-->>G: 已写入但未确认，禁止自动重试
                end
            end
        end
    end
```

**预览。** 调用者提供已知 ID，例如登记失败错误中的 ID。后端固定根并安全读取 Project，将 revision、文档身份、包观察和引用检查绑定在同一轮内。严格检查清单、重新计算两份文件的 SHA-256，通过 `ModelImporter.load` 检查 FMU。重复 9.7B-FIX 的 ID、资产、其他快照、Case 节点和运行记录检查，并纳入清单和 marker 身份。只按已声明的引用做比较，不读取未知外部文件内容。合法 Case 精确复用已登记资产路径不产生额外冲突。

**资格。** 新增登记必须是安全、完整、唯一、无登记的 v1 正式包，并且当前 Project 为 1.1。先按检查器的路径规则验证所有将访问的声明路径，再对当前 Project 及拟追加后的对象运行 `ProjectValidator.validate` 和来源合同验证。该验证器可能读取其他已登记资产并解析 Case 的 FMU，成本高于单包检查，应放在工作线程。不能以 `open_project` 成功代替验证。现有 Repository 用常规 JSON 解码，采纳路径须额外对同一 revision 的原始文档拒绝任意层重复键，防止重新编码时静默丢失记录。读取失败、无效项目或悬空引用只给诊断。

**确认范围。** 后端生成以下仅用于比较的 SHA-256 摘要。使用带版本及用途标记、顺序固定、字段有明确长度和类型的编码，缺失与空值分开。摘要不包含密钥，不作授权或来源认证。前端只原样传回。

- `package_fingerprint` 绑定目标绝对根及其设备和文件 ID、Project ID、构建 ID、包和子目录身份、marker、清单及两份文件的身份和内容摘要、实际 FMI/接口、拟使用的资产 ID 和来源字段。根仅比较路径及稳定身份，不纳入因写临时文件而自然变化的根目录时间戳。包移动、同内容换文件、清单仅改空白均要求重新确认。
- `references_fingerprint` 对预览时已有的 Project 引用按记录类型、记录位置和路径排序，绑定其路径、存在性和物理身份。写后或只读重放时只排除本次追加的唯一资产与唯一来源，再与原摘要比较。所有新旧引用仍参加冲突检测。
- `review_fingerprint` 在上项基础上绑定原 `project.json` 身份、原始字节 revision、`references_fingerprint`、`expected_project_sha256`、拟写入登记对和操作类型。不得用调用者传入的 Project、资产、文件路径或散列替代磁盘事实。跨重启不依赖缓存。变更检测不能证明请求来自某个用户，显式确认由调用方交互负责。

**执行。** 要求明确确认，重新固定根、重新读 Project 和完整包并重复资格校验，包括重新导入元数据。安全失败立即停止。先处理第 5.2 节的只读幂等分支。其余必须仍是同一个可新增候选，预览证据的每个字段与后端重新计算的值全部匹配。由后端按下列映射生成新对象，在最新读取的 `SimulationProject` 末尾各追加一次。

| 对象 | 构造规则 |
|---|---|
| `ModelAsset` | `asset_id = "modelica-build-" + build_id`，`display_name = model_name`，固定 FMU 相对路径，实测且与清单一致的 FMU 散列 |
| `ModelicaBuildProvenance` | 取已校验的 ID、类名、编译器声明和 FMI 形状，以固定源路径及实测散列构造 `ModelicaSourceSnapshot`，`fmu_asset_id` 引用新资产 |
| `SimulationProject` | 仅替换 `model_assets` 和 `modelica_build_provenance` 两个元组，保持所有旧项内容、顺序与其余字段 |

**提交和复核。** 校验完整候选，临近保存重新执行相同证据比较，任何变化中止。对最初确认的 revision 仅调用一次 `save_if_unchanged`，不改用普通保存。保存成功后预期文档身份和 revision 会更新，须按新身份建立稳定观察。复读 revision 必须等于 `expected_project_sha256`，复读对象必须等于完整候选，登记对唯一，包摘要不变，所有原有引用不变且只新增预期引用，复检为 `REGISTERED`，清单仍一致。不得拿原文档身份要求新文件相同。仅在全部成立后返回成功。

### 5.2 幂等性及优先级

**同一构建**要求同一个目标 Project、同一 ID、同一物理包和内容、同一受支持清单、相同的全部来源字段、唯一 FMU 资产关联及相同路径和散列。先做安全和完整性检查，再判断是否已经登记，最后才考虑是否允许新增。

| 复查结果 | 处理 |
|---|---|
| 首次合法采纳且用户确认仍有效 | 一次条件保存，复检通过返回 `ADOPTED` |
| 当前预览已显示完全一致的登记 | `ALREADY_REGISTERED`，可直接结束，绝不创建第二项 |
| 首次请求成功但响应丢失，或另一进程已完成同一登记 | 仅当包摘要、原有引用摘要均匹配且能证明当前 Project 就是原先预览的预期写入结果时，允许只读返回 `ALREADY_REGISTERED`。不得以此绕过任何写入条件 |
| 其他 revision 或文档身份变化，包括另有编辑 | 拒绝旧请求，刷新预览。若新预览确认已登记，则无需再写 |
| 同 ID 不同源、不同 FMU、来源字段不同、重复 ID、孤立资产或孤立 provenance | 拒绝。不合并残缺记录，不覆盖，不换 ID 重试 |
| 生成式资产 ID 已被占用、其他资产或来源指向同一物理文件 | 拒绝，即便显示名或路径大小写不同 |
| 已有唯一合法自定义资产 ID | 按真实 `fmu_asset_id` 校验，保留 ID 和显示名。刷新后可确认为已登记，不新增生成式 ID |
| 清单缺失、版本不支持、格式或散列错误、FMU 导入失败、版本或接口不符 | 禁止采纳。旧包仍按旧检查合同展示 |
| 用户确认后包、清单、源、FMU 或引用身份发生可检测变化 | 拒绝当前请求，即使文件内容相同也须刷新 |

为区分“登记刚刚完成”和“Project 另有编辑”，新增候选的预览另返回 `expected_project_sha256`，由 Repository 用与条件保存完全相同的编码对候选文档字节计算。用于确认绑定、保存后复核和只读重放，不能作为保存前置 revision。重放还须重新验证登记对、原有引用身份和包摘要。无法证明等同则返回冲突，重新预览。并发竞争若已触发条件保存冲突，本次直接报告冲突，不在异常处理内二次写入。

### 5.3 错误处理表

沿用 [EngineError 和 ErrorCode](../src/farcel/contracts/errors.py)。下表大写诊断名为 issue 码，除已有同名项外均为提案。只读检查优先返回状态和 `ValidationIssue(field, code, message)`，无法建立安全 Project 上下文时抛出错误。写入拒绝使用稳定错误码，`details` 附 `stage`、`build_id`、`write_state`、`issues`，安全时可附固定相对路径。不得依赖 traceback 或 stderr。

| 阶段与失败 | 写操作错误码 / issue | 后端与用户处理 |
|---|---|---|
| `request` 无效 ID、缺确认或确认字段不完整 | `CONFIG_ERROR` / `ADOPTION_CONFIRMATION_REQUIRED` 等 | 不写，用户取消时界面根本不发起提交 |
| `project_read` 根、文档不安全、缺失、权限不足 | `PROJECT_IO_ERROR` | 禁止继续访问包，先恢复可安全读取的文档 |
| `project_read` Project 格式错误或重复键 | `PROJECT_FORMAT_ERROR` | 不生成空项目，不自动修复 |
| `eligibility` schema 1.0 或现有项目无效 | `CONFIG_ERROR` / `PROJECT_SCHEMA_REQUIRED` 或原验证 issues | 单独确认迁移或修复项目，再重新预览 |
| `manifest` 缺失、非法、版本未知 | `CONFIG_ERROR` / `MANIFEST_MISSING`、`MANIFEST_INVALID`、`MANIFEST_VERSION_UNSUPPORTED` | 禁止采纳。字段定位到如 `manifest.source.sha256` |
| `package` 路径、marker 或身份无法安全确认 | `PROJECT_IO_ERROR` / `UNSAFE_BUILD_REFERENCE` 或具体路径诊断 | 停止读取不安全对象，保留包 |
| `package` 实测散列失配或元数据不符合合同 | `CONFIG_ERROR` / `MANIFEST_HASH_MISMATCH`，或 `MODELICA_FMU_INVALID` / `FMU_INSPECTION_FAILED`、`UNEXPECTED_INTERFACE` | 保留原 Importer 错误码作为诊断，不启动 Runtime |
| `association` 重复、外部引用冲突或与已有来源矛盾 | `PROJECT_CONFLICT` / `BUILD_ASSOCIATION_CONFLICT`、`MANIFEST_PROJECT_MISMATCH` | 保留记录和包，人工核对 |
| `recheck` 预览失效或检查中发生变化 | `PROJECT_CONFLICT` / `INSPECTION_CHANGED` | 清除旧确认，要求重新检查 |
| `pre_persist` 完整候选校验失败 | `CONFIG_ERROR` 和原验证 issues | 不保存，展示字段级问题 |
| `conditional_save` revision 失配、编码或 I/O 错误 | 保留 `PROJECT_CONFLICT`、`PROJECT_FORMAT_ERROR` 或 `PROJECT_IO_ERROR` | 明确未替换时为 `NOT_WRITTEN`，不能断定时为 `UNKNOWN`，重新读取后再决定 |
| `post_verify` 保存已返回成功，重读失败或与预期不符 | 读取失败保留原错误码，不一致用 `PROJECT_CONFLICT`，附 `POST_SAVE_UNVERIFIED` | `WRITTEN_UNVERIFIED`，显示“已执行保存，当前登记状态未确认，请重新打开并检查”。不得声称仍未登记，也不得回滚 |

保存前拒绝统一为 `NOT_WRITTEN`。若同一轮已确认发生变化，优先报告冲突。首次观察就有错误时保留具体原因。对 `UNKNOWN` 和 `WRITTEN_UNVERIFIED` 都禁止自动重试。进程在替换后崩溃可能没有任何返回值，重启后按新预览处理。

## 6. Backend 与前端合同草案

### 6.1 调用面和 DTO

现有 `backend.inspect_project_modelica_build(project_root, build_id) -> ModelicaBuildInspection` 保持签名、返回类型和七态。C2 以后在原方法内验证清单，沿用 `issues` 表达失败。保留 `list_project_modelica_builds(project)` 的纯读取语义。新增操作仅有以下两个，均通过 Backend 调用，名称尚未实现。

```text
backend.preview_project_modelica_adoption(project_root, build_id)
    -> ModelicaAdoptionPreview

backend.adopt_project_modelica_build(request: ModelicaAdoptionRequest)
    -> ModelicaAdoptionResult
```

预览与检查共享后端验证实现，不接受调用方提供的清单路径或手填 provenance。以下拟新增值对象均为不可变 Farcel 类型。问号表示可空。

| 拟新增类型 | 字段和语义 |
|---|---|
| `ModelicaBuildManifest` | 内部类型，按第 3 节七个顶层键建模。复用 `ModelicaSourceSnapshot`，其余嵌套对象使用固定字段的值类型，避免向 GUI 传递原始 JSON |
| `ModelicaAdoptionEvidence` | `project_id: str`、`build_id: str`、`document_sha256: str`、`manifest_sha256: str`、`package_fingerprint: str`、`references_fingerprint: str`、`review_fingerprint: str`、`expected_project_sha256: str`。仅可新增时返回，摘要规则见第 5 节 |
| `ModelicaAdoptionPreview` | `inspection: ModelicaBuildInspection`、`project_id: str`、`project_name: str`、`manifest_status`、`eligibility`、`candidate_asset: ModelAsset?`、`candidate_provenance: ModelicaBuildProvenance?`、`evidence: ModelicaAdoptionEvidence?`、`issues: tuple[ValidationIssue, ...]`。候选仅供展示，已有登记读 inspection 的真实关联 |
| `ModelicaAdoptionRequest` | `project_root: str 或 Path`、`evidence: ModelicaAdoptionEvidence`、`confirmed: bool`。ID 取自 evidence，不另设第二个 ID。仅接受明确的布尔真值，不提供默认同意 |
| `ModelicaAdoptionResult` | `outcome: ADOPTED 或 ALREADY_REGISTERED`、`project: SimulationProject`、`document_sha256: str`、`inspection: ModelicaBuildInspection`、`issues: tuple[ValidationIssue, ...]`。返回经复查的当前值，失败抛出第 5.3 节的错误 |

拟新增的 `manifest_status` 取 `NOT_CHECKED`（未完成或观察失效）、`ABSENT`（旧布局）、`INVALID`（格式或内容失配）、`UNSUPPORTED`（版本或大小超限）、`UNSAFE`（路径、身份或读取不安全）、`CONSISTENT`。最后一项仅表示清单与包内文件和 FMI 形状一致，仍可能与 Project 冲突。拟新增的 `eligibility` 取 `ELIGIBLE`、`ALREADY_REGISTERED`、`INELIGIBLE`。旧包已登记可显示已登记，但无提交凭据。只有 `ELIGIBLE` 附候选和证据。预览的 `issues` 汇总安全检查范围内已取得的包及资格诊断。任何结果都不提供“来源已认证”标志。

### 6.2 分层和 Port

| 层 | 冻结方案 |
|---|---|
| contracts | 保留旧公共数据结构。拟为 `ModelicaAssetStore.publish_verified_build` 新增仅限关键字的清单值参数，过渡期允许旧调用，切换后新发布必须传值。为内部 `ModelicaBuildFiles` 增加有默认值的清单观察和链接信息，兼容现有构造。无新增公共文件句柄或 FMPy 对象 |
| infrastructure/project | 发布 Store 排他写清单。检查 Store 复用 `project_root`、`document_identity`、`inspect`、`reference_identities`，采集身份和限长字节并严格解码。拟新增窄端口 `ProjectAdoptionRepository`，继承 `ProjectRevisionRepository`，增加 `load_adoption_revision(root) -> ProjectRevision` 和 `encoded_document_sha256(project) -> str`。由 `LocalJsonProjectRepository` 复用既有编解码，前者对同一份字节额外拒绝重复键，后者为纯编码摘要。保留既有读写方法语义 |
| application | 检查服务共享内部观察结果，包含原 revision、身份、引用及证据，不用多个彼此独立的公开 DTO 拼接授权。新增 `ModelicaAdoptionService` 编排预览、确认、幂等、候选验证、条件保存和复检。无编译器、清理器、会话工厂依赖 |
| Backend | C4 在 `SimulationEngine` 和 `FarcelEngine` 增加两方法，由 `create_backend` 注入默认服务。保留旧构造方式，未注入时显式 `NOT_IMPLEMENTED`。具体适配器留在装配层 |

**保持 Project schema 1.1。** 两条既有记录足以表达当前采纳的内容和声明，旧 JSON 严格校验字段集合，直接添加必填或可选字段都会影响旧读者。代价是 Project 重开后不能可靠区分直接编译与事后采纳，也无法审计谁在何时确认。不得把采纳信息塞进编译器版本、显示名或 ID。界面统一称为“登记的来源声明”。若产品要求持久化采纳方式、强制清单存在性或独立认证，须另行评审新 schema 或独立可信记录。

### 6.3 前端与 CLI

GUI 以已知 ID 在工作线程调用预览，展示目标 Project 名称和根路径、Project ID、构建 ID、来源类名和实际 FMU 名、编译器声明、FMI/CS、本机能力、两个相对路径、实测与历史散列、清单状态、候选资产 ID 和诊断。对未保存的本地编辑，先由用户处理，不能覆盖当前编辑会话。确认框默认取消，建议文案如下。

> 将把此包的当前文件和清单声明登记到所选项目。文件与清单相符，编译来源未经独立认证。登记不会编译或运行 FMU。是否采纳此构建包？

只在用户确认后原样回传证据。冲突或不确定时刷新 Project 与预览，成功后使用返回的 Project 更新展示。GUI 不扫描目录、不直接访问 `project.json`、不自行计算散列或拼装来源、不解析原始错误文本。用户另行决定是否运行 FMU。

C4 建议增加 `modelica project preview-adoption` 与 `modelica project adopt` 两个子命令。前者接受 `--project-root`、`--build-id` 和 `--json`，后者接受目标根、前次预览输出的完整证据（标准输入）及必填 `--confirm-adopt`。不接受裸 ID 加确认直接写入，不在命令内刷新证据后代替用户确认。调用同一 Backend，输出结构化状态和错误，拒绝、冲突和未确认写入均非零退出。现有 migrate、compile、list 不变。

## 7. 并发、安全和信任边界

| 风险 | 9.7B-FIX 已有缓解 | 9.7C 拟增加及剩余限制 |
|---|---|---|
| 路径检查与打开之间替换源、FMU 或目录 | 逐级检查，哈希读取前后比较路径和打开文件，结束时复查 | 预览后、提交前、保存后重新取证。Importer 和 Repository 仍按路径重新打开，短时替换再还原可能逃过检查 |
| 替换清单或同时替换三个文件 | 旧版只识别三项布局 | 清单原始字节、身份和实物摘要与确认绑定。首次预览前已经同时篡改且内部自洽时，无法确认历史真实性 |
| 硬链接、大小写别名、文件 ID 复用 | 真实文件系统的设备号及文件 ID，原有资产、来源、Case、运行记录交叉比较 | v1 要求 marker、清单、源和 FMU 身份互异。采纳时四者链接数均须为 1，无法确认则拒绝。已知别名报冲突，其他多链接情况不允许新增登记。保留旧包原只读规则。文件 ID、时间戳和内容组合仍可能被复用 |
| 检查到保存之间的 Project 变化 | 原始字节 revision、文档身份及保存前散列比较 | 确认绑定 revision，写前复核。最终比较到 replace 之间仍可能丢失并发编辑，复读也无法发现已被完全覆盖的中间版本 |
| 两个进程同时采纳 | 无进程间互斥 | 同一候选使用确定性 ID，顺序重试不追加。两个进程仍可能均通过最后检查并写入，不能保证只有一次物理写入或唯一成功响应。不同 ID 并发也可能互相覆盖 |
| 保存后权限改变、Windows 文件占用、进程崩溃 | 同目录临时文件、fsync 和替换，错误使用稳定错误码 | 分开报告未写、结果未知和写后未确认。重新打开并检查，不承诺断电下多文件原子性 |

**首版并发约束。** 同一客户端应在写入期间禁用重复提交，要求使用者避免并行编辑。不得承诺对不协作进程的隔离。若要支持并发写入，需先让普通保存、迁移、编译登记与采纳等所有写入者共同使用项目级互斥，从最终复查覆盖至保存及复读。仅给单个 build ID 加锁无法保护同一份 JSON。更强的路径安全需要评估基于目录句柄的受控打开，崩溃后跨文件恢复另需事务记录。以上均不在 C1～C4 内。

**后续认证选择。** 对跨组织分发、受监管审计或自动执行场景，应另评估受信构建者签名、独立保存的发布摘要及可信密钥分发和撤销。可信依据必须位于可被一起替换的包之外。签名也只能支持其覆盖范围内的声明，不能保证原生代码运行安全。当前本地场景不引入密钥管理、外部服务、数据库或自动执行。

## 8. 验收测试矩阵

以下是未来测试计划。已有测试用于定位基线行为，本次文档提交不代表新增场景已经通过。全部文件故障注入仅使用测试所有的临时目录。普通 CI 无需 OMC，真实编译保留独立 opt-in 门禁。

| 编号 | 试验与故障注入 | 必须观察到的结果 |
|---|---|---|
| T01 | 同一候选生成清单，UTF-8 往返，目标项目移动 | 值逐项一致，不含绝对路径或本机信息，移动后重新预览成功 |
| T02 | 写入失败、同名文件、复读不符、复制后源或 FMU 变化、发布目录已存在 | 不发布残缺包，不登记，不覆盖既有项，不降级 |
| T03 | 新旧布局、有无登记四种组合，附加文件、大小写变体、清单读失败 | 只接受两种精确布局，历史包继续检查和普通导入，缺清单无采纳资格 |
| T04 | 非法 UTF-8、BOM、额外 JSON、嵌套重复键、转义同名键、缺项、未知项、错误类型、深嵌套、64 KiB 及超一字节、未知版本 | 精确边界内的合法内容可读，异常均有字段级诊断，未知版本不降级 |
| T05 | ID、目录、marker、固定路径任一不同，绝对路径、反斜杠、上级组件、Windows 设备名和数据流 | 不打开声明指向的其他文件。非法根或文档先于 Repository 和 Importer 拒绝 |
| T06 | 清单、祖先和文档的 symlink、junction、reparse point、目录冒充文件、硬链接、不可用 ID | 保留原安全门禁。权限不足时仍有不依赖链接权限的确定性测试 |
| T07 | 单改源、FMU、类名、编译器名或版本、FMI 声明，另测三文件同时改且自洽 | 已登记失配不能返回登记成功。未登记自洽最多允许确认，历史散列不可验证，真实性始终未认证 |
| T08 | 可导入 CS、双接口、无本机二进制、ME 单接口、错误版本、损坏 FMU | CS 能力单列，错误接口或解析失败不得采纳，不实例化 |
| T09 | ID 占用、重复 provenance、只有资产或只有来源、合法自定义 ID、合法 Case 复用及悬空引用、真实 Windows 大小写和硬链接、同内容独立副本 | 只拒绝冲突和无法确认的候选，保留已有合法 ID 和显示名 |
| T10 | schema 1.0、文档缺失或重复键、无效 Case、有效 1.1、用户取消、确认缺失或跨项目回传 | 仅已确认、有效且目标相符的 1.1 可写，绝不自动迁移或丢失旧字段 |
| T11 | 首次提交、重放、并发已登记、同 ID 不同内容、另有 Project 编辑 | 首次仅追加一对。相同结果只读返回，其他变化拒绝。保存 spy 核对调用次数和原 revision |
| T12 | 预览后替换同内容清单、源或 FMU，导入中改变引用，保存前替换同字节文档、只改 JSON 空白 | 检测到变化即拒绝，旧摘要失效，清除旧 metadata 和比较结论 |
| T13 | 条件保存冲突、临时写入或替换失败、替换后模拟异常、复读失败、复读内容不同 | 区分三种写入状态，绝不回滚或重复保存。重新预览可判定当前事实 |
| T14 | 两个进程在最终检查前交错，同 ID 和不同 ID 分别测试 | 断言可检测的陈旧请求被拒绝，单份候选无重复记录。单独记录比较和替换间的竞争窗口，不虚报强事务 |
| T15 | 各拒绝路径和成功路径设置 spy，快照比较项目树、内容和缓存 | 预览和未写失败零业务写入。成功仅允许 Repository 条件保存及其私有临时文件。无 OMC、会话、清理、包变化或模型缓存变化 |
| T16 | 真实 OMC 编译生成四项包、模拟登记冲突、关闭编译器后采纳、重开、搬迁、显式运行和 CLI | 同一包完成登记，不重编译，普通 FMU、参数时序与数值门禁保持，CLI 与 Backend 判定一致 |

基线测试索引，供逐阶段回归使用。

- [发布 Store](../tests/unit/test_modelica_asset_store.py) 的 `test_snapshots_source_and_publishes_verified_fmu_as_one_build_directory` 和 [真实暂存](../tests/integration/test_modelica_asset_staging.py) 的 `test_real_snapshot_compile_stage_relocation_and_run` 都断言旧的三项精确集合。启用生成时必须更新新包断言并保留独立旧包样本，不能放松为子集比较。
- [暂存服务](../tests/application/test_modelica_asset_staging.py) 覆盖快照、失败和不同 ID。[登记服务](../tests/application/test_project_modelica_service.py) 的 `test_post_staging_validation_failure_preserves_issues_and_build_identification` 等覆盖发布后失败定位。[schema 1.1](../tests/unit/test_project_schema_1_1.py) 的 `test_conditional_save_rejects_stale_revision_without_overwriting` 覆盖陈旧写入。
- 保留 [Store](../tests/unit/test_modelica_build_inspection_store.py)、[Application](../tests/application/test_modelica_build_inspection.py) 和 [公共检查 API](../tests/integration/test_modelica_build_inspection_public_api.py) 的 54 项检查器基线。重点复用 `test_identical_document_replaced_during_final_read`、`test_registered_plus_hard_link_to_fmu`、`test_other_provenance_hard_link_to_source` 和 `test_registered_staging_only_reports_missing_formal_package`。
- [真实公共编译链路](../tests/integration/test_modelica_compile_public_api.py) 已覆盖编译登记、重开、运行和移动。普通检查器测试使用现有 FMU 样本，不能代替真实 OMC 生成证据。

## 9. 后续开发拆分与批准边界

以下每步均须单独授权、独立提交、单独验收。只有前一步获批才可开始下一步。共同禁止修改 Project schema、GUI、Graph/Worker、FMU Runtime、OMC 编译语义和已有数值阈值，禁止扫描、自动修复、清理和缓存。下列路径相对 `src/farcel/`，测试另在 `tests/` 下。

### 9.7C1 · 合同与暂存生成能力

- **范围**。拟新增 `contracts/modelica_manifest.py`、`infrastructure/project/modelica_manifest.py`，局部扩展 `contracts/ports.py`、`infrastructure/project/modelica_asset_store.py` 和暂存候选映射。只在受控内部测试中显式传入新值，默认编译仍发布三项包。
- **验收**。T01、T02、T04 及 T05 生成端。验证排他写入、复读、字段映射和失败阻断，旧发布与检查套件照常通过。禁止默认生成、改检查状态、Project 写入逻辑或公共入口。前端无变化。

### 9.7C2 · 双布局检查与生成启用

- **范围**。局部修改 `contracts/modelica_inspection.py` 的内部观察、`infrastructure/project/modelica_build_inspection_store.py`、`application/modelica_build_inspection.py`，在双布局测试通过后同一阶段切换 `application/modelica_asset_staging.py` 与发布 Store 的默认行为，在 `application/project_modelica_service.py` 加入发布后清单复核。新发布强制四项，旧包只读走三项。
- **验收**。T01～T09、T12 和 T15 的检查部分。更新精确发布布局断言并保留旧样本，真实 OMC 暂存、登记、重开和迁移路径通过。禁止新增采纳写入、改变旧公共 DTO 或 CLI。前端可继续读旧七态和 issues，无采纳按钮依赖。

### 9.7C3 · 显式采纳 Application Service

- **范围**。拟新增 `contracts/modelica_adoption.py`、`application/modelica_adoption.py`，局部扩展 `contracts/ports.py`、`infrastructure/project/json_repository.py` 和内部检查观察。复用原条件保存与项目校验，不修改普通 Repository 读写语义。
- **验收**。T07～T15，使用 Fake 端口和临时目录真实 JSON 仓库，覆盖摘要绑定、只读重放、原字节冲突、写后未确认和并发限制。禁止接入公共 Engine、CLI 或增加删除回滚。前端仅评审 DTO 草案，不依赖未发布实现。

### 9.7C4 · 公共 API、CLI 与端到端验收

- **范围**。仅在 `contracts/__init__.py`、`contracts/ports.py`、`application/engine.py`、`backend.py`、`cli.py` 公开并装配已验收能力，补消费者、CLI、真实集成测试和交接说明。
- **验收**。T01～T16 全部适用场景、架构边界、全量 unittest、Windows 双 Python 和真实 OMC 门禁。核实实际测试 ID 和跳过数。若新增真实用例影响固定清单，须另行批准同步门禁，原有用例与阈值保留。禁止在 CLI 复制验证逻辑、隐式确认或开发 GUI。前端仅依赖两个新增方法及稳定 DTO，实际 GUI 联调须独立验收。

**停止点**。本次只申请审查文档。未实现 C1～C4，未改变任何现有构建包、API、测试或工作流。
