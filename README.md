# RASBot

RASBot 是面向可靠性测试的 Agent 执行与演进平台。平台通过领域适配器接入测试任务，通过所选执行引擎运行任务并保存任务证据。在演进过程中，平台基于诊断结果开发候选版本，将候选与当前采用的版本进行配对评测，按领域规则决定是否将候选用于后续任务。

当前接入的首个测试领域是算子精度测试。

## 启动工作台

准备 Python 3.10+、至少一种已配置模型的执行引擎。平台默认优先使用 DeepSeek Harness（DSH），也支持 OpenCode、Claude Code 和 Codex，详情见 [执行引擎配置](docs/execution-engines.md)。另需本地 PrecisionTesting 仓库。

在 RASBot 仓库根目录使用当前的 Python 环境即可启动。若希望隔离依赖，可自行创建并激活虚拟环境，再执行相同命令。前两条命令用于首次安装依赖，示例假设 PrecisionTesting 位于 RASBot 的同级目录。

```powershell
python -m pip install -e .
python -m pip install -r requirements-tools.txt --target .rasbot/tool-deps
python -m rasbot serve --repo ..\PrecisionTesting-main --port 8765
```

打开 [本地工作台](http://127.0.0.1:8765)。任务、报告和演进记录默认保存在 `.rasbot/`。

## 运行精度测试

先在「平台设置 → 精度测试环境」连接跳板机、NPU 和 GPU，执行「环境配置」确认队列。配置完成后可单独启动「用例冒烟」。普通精度任务和演进试验共用这套硬件环境。

创建普通任务时，RASBot 将算子绑定到当前采用的 Harness 版本，尚无晋升版本时使用初始基线。组装执行目录时，可演进的文件取自绑定版本的快照，其余所需源码和该算子的任务资产取自本机 PrecisionTesting 工作副本。

所选执行引擎按该版本的 Skill 和脚本生成用例、通过远端 ATK 队列执行测试，并将产物写入任务工作区。工作台的“任务成功”表示本次执行成功结束。算子精度结论见 PrecisionTesting 的原始报告，报告生成后可从任务详情打开。[硬件配置与运行产物](docs/precision-runtime.md)

## 运行精度测试Agent演进

在「自主演进」中选择一个诊断算子和至少一个不同的独立评测算子。平台先冻结当前任务各算子的固定输入，在诊断算子上运行对照基线，再根据这次运行的证据开发候选 Harness。候选可以修改允许范围内的 Skill、执行脚本等文件。

诊断算子的首次基线结果保留用于配对，候选在同一算子上执行。随后，每个独立评测算子分别运行基线和候选，两侧使用各自的 Harness 版本，自行决定用例设计与数量。评测绑定同一算子及可信执行器。独立评价器核验报告、真机回执和实际执行输入，平台据此作出晋升决定。

候选晋升后，新建普通任务使用晋升版，后续演进也以它作为对照基线。[完整评分与晋升条件](docs/evaluation.md)

## 开发与文档

在仓库根目录运行测试：

```powershell
python -m unittest discover -s tests -v
```

[安装与迁移](docs/portability.md) · [候选开发与自主演进](docs/evolution.md) · [文档目录](docs/README.md) · [MIT 许可证](LICENSE)
