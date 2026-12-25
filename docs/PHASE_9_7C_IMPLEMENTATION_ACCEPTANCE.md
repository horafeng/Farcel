# Phase 9.7C — Manifest 与显式采纳实施验收

**交付范围**　对已发布但登记失败的 Project 构建包，用户可以按 ID 预览，在了解来源风险后明确确认登记。
整个采纳流程不重编译、不运行 FMU、不删除包。运行是登记后单独发起的操作。
前端接入请按[公共工作流](PHASE_9_FRONTEND_HANDOFF.md)执行。[设计冻结稿](PHASE_9_7C_MANIFEST_AND_RECOVERY_DESIGN.md)保留历史约束。

## 实施记录

| 阶段与提交 | 交付和验收边界 |
| --- | --- |
| [C1](https://github.com/horafeng/Farcel/commit/91ba9ec46db35e4a353272be01461a19c9ea0a81) | 定义 Manifest schema 1.0 及暂存清单生成，记录构建 ID、模型、源与 FMU 相对路径和散列、编译器声明及 FMI 目标。 |
| [C2](https://github.com/horafeng/Farcel/commit/cec7f0b8efbb027b433bc4a60a4b941a5186a88a) | 兼容旧三项包和新四项包。新发布默认包含归属标记、清单、源目录和模型目录。缺清单的旧包仍能检查，不能采纳。 |
| [C3](https://github.com/horafeng/Farcel/commit/b89facbba6f4b21108cdf460d37b897c38a118e6) | 只读预览，校验当前项目及候选登记，绑定证据，确认后复检、条件保存并回读。严格匹配的重复请求不重复登记。 |
| [C4A](https://github.com/horafeng/Farcel/commit/290928861627f706e25d58777b82f4c673c066ff) | 接入 `create_backend()`，公开 Preview、Adopt 及对应合同。 |
| [C4B](https://github.com/horafeng/Farcel/commit/dcab2c15e9f9b970cef0d0adb01d6307e0c0cc9a) | CLI 增加 `modelica project preview-adoption` 和 `adopt --confirm-adopt`，通过标准输入传递原预览 JSON。 |
| [C5](https://github.com/horafeng/Farcel/commit/4e7ea6148a69f2674bc8be0252a956158c10c74c) | 在已安装 CLI 上验证真实编译、发布、采纳、重放和运行。仅扩展集成测试和可选 CI，没有修改生产代码。 |

## C5 真实 OpenModelica 验收

提交 `4e7ea6148a69f2674bc8be0252a956158c10c74c` 的
[GitHub Actions #10](https://github.com/horafeng/Farcel/actions/runs/51698987843) 和
[real-openmodelica 作业](https://github.com/horafeng/Farcel/actions/runs/51698987843/job/159815526431) 均成功。
Runner 已校验 OMC 版本、构建安装 wheel 并核对 Farcel 从 `site-packages` 加载。

| 指标 | 本机完整真实测试组 | GitHub Runner |
| --- | --- | --- |
| 平台 | Windows x64 | Windows NT 10.0.26100.0 x64 |
| Python / FMPy | 3.13.15 / 0.3.31 | 3.13.17 / 0.3.31 |
| OpenModelica | 1.26.3 64 位 | 1.26.3 64 位 |
| 实际路径 | `D:\OpenModelica\bin\omc.exe` | `C:\Program Files\OpenModelica1.26.3-64bit\bin\omc.exe` |
| 通过 / 总数 | 32/32 | 32/32 |
| 失败 / 跳过 | 0 / 0 | 0 / 0 |
| 测试耗时 | 132.836 秒 | 274.901 秒 |

32 项为真实 OMC 工作流所选 9 个模块的测试总数，其中逐名核验的 17 个真实 OMC 用例均实际通过。
该数字不代表 32 次独立编译。C5 的新增用例为
[test_installed_cli_recovers_real_omc_unregistered_build](../tests/integration/test_modelica_project_cli_real.py)。

### 故障注入和恢复证据

1. 在临时 schema 1.1 Project 中用 OMC 编译 [FarcelFirstOrder.mo](../examples/modelica/FarcelFirstOrder.mo)，
   生成 FMI 2.0 CS FMU 并发布四项包。唯一模拟点是首次登记的 `save_if_unchanged` 抛出
   `PROJECT_CONFLICT`。`conditional_save` 诊断保留构建 ID 和 FMU 相对路径，原 `project.json` 字节不变。
2. 检查结果为 `PUBLISHED_UNREGISTERED`。CLI 预览返回 `CONSISTENT`、`ELIGIBLE`、八字段证据和
   `MANIFEST_ORIGIN_UNVERIFIED`。清单与当前文件一致，编译来源仍未经独立认证。预览未改变项目或包。
3. 首次确认将原预览输出送入已安装的 CLI，返回 `ADOPTED`。重开得到预期项目，文档 SHA-256 符合证据，
   仅有一对关联资产与来源记录。项目验证通过，检查为 `REGISTERED`。
4. 从已登记相对路径运行 FMU。`T=0.5`、`u=1.0`，从 0 到 2 秒，通信步长 0.01 秒。
   两端均为 `COMPLETED`，201 个采样时间逐点校验，输出有限。
   相对解析解 `y(t) = 1 - exp(-t / 0.5)` 的最大绝对误差均为 **0.0037097610843254136**，低于上限 0.03。
5. 独立 CLI 进程重放首次预览的原始输出，返回 `ALREADY_REGISTERED`。文档字节和文件 ID 未变。
   最终预览也是 `ALREADY_REGISTERED`，`evidence=null`。包内文件身份、修改时间和散列保持不变。

### 两次独立构建的实测散列

本机列取自 C5 验收报告中的完整真实测试组。Runner 列可在上述作业日志搜索 `C5 {` 逐项核对。

| 字段 | 本机 | GitHub Runner |
| --- | --- | --- |
| 构建 ID | `d1dce3e1683143569952cac9e69206d1` | `45f1e0faff274bcf84b85515cf90b9b7` |
| Manifest SHA-256 | `01267ea92f4b59d26b4b791fd411ebd798edd272d5a75fb32d8c42f7a41fcf7b` | `daba2e1d03edb9532e8c119313a5b6863dcb5e5afa15f042de580ad5edc23db2` |
| FMU SHA-256 | `cdceacf28ad8859e288afe4eedcda761215beb768856b452be183a956aa0a0f7` | `073b59522983d451334470dde6d7be518f5e7b110a2d27ff6e1bfcb4c64f48e1` |
| 源快照 SHA-256 | `259c7e20c001e593a7b19153ace4bcd31935660fb783deedf278cf21cee5d7a9` | `259c7e20c001e593a7b19153ace4bcd31935660fb783deedf278cf21cee5d7a9` |

两次源快照相同，构建 ID、FMU 和清单散列不同。这些值用于追溯各自构建，不作为跨环境逐字节复现的承诺。

## 前端交接回归

[公共消费者测试](../tests/integration/test_modelica_frontend_public_workflow.py) 在临时项目中将
`VanDerPol.fmu` 与测试声明组成合成包。它只通过公共 Backend 和 contracts 执行检查、预览、拒绝未确认请求、
确认采纳、更新项目、跨实例重开和幂等重放。它不依赖 OMC 或 PySide6，未验收 GUI 窗口和线程交互。

在已安装项目依赖的环境中执行以下命令。全量命令分别在 Python 3.10 和 3.13 下运行，默认关闭真实 OMC 开关。

```powershell
python -m unittest -v tests.integration.test_modelica_frontend_public_workflow
python -m unittest -v tests.integration.test_modelica_adoption_public_api
python -m unittest discover -s tests -v
git diff --check
```

本次本机实测前两组分别通过 6/6 和 9/9。Python 3.10.22 和 3.13.15 全量各 1087 项，
1060 通过、0 失败、27 跳过（17 项未启用 OMC，10 项 Windows 符号链接权限不足）。
相比 C5 的 1086 项各增加 1 项通过。差异检查应无空白错误。本次沿用 C5 的真实 OMC 证据，未重新执行该工作流。
