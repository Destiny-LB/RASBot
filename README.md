# RASBot

RASBot 是面向可靠性测试的 Agent 执行与演进平台。平台通过领域适配器接入测试任务，通过所选执行引擎运行任务并保存任务证据。演进分为候选开发和评测验收两个阶段。执行引擎先围绕本轮改进目标诊断所选历史任务、开发候选，平台验收并登记候选，再执行基线与候选的对照任务，按领域规则自动判定是否采用候选。

当前接入的首个测试领域是算子精度测试。

## 启动工作台

准备 Python 3.10+、至少一种已配置模型的执行引擎。平台默认优先使用 DeepSeek Harness（DSH），也支持 OpenCode、Claude Code、Codex 和 Antigravity，详情见 [执行引擎配置](docs/execution-engines.md)。另需本地 PrecisionTesting 仓库。

在 RASBot 仓库根目录使用当前的 Python 环境即可启动。若希望隔离依赖，可自行创建并激活虚拟环境，再执行相同命令。前两条命令用于首次安装依赖，示例假设 PrecisionTesting 位于 RASBot 的同级目录。

```powershell
python -m pip install -e .
python -m pip install -r requirements-tools.txt --target .rasbot/tool-deps
python -m rasbot serve --repo ..\PrecisionTesting-main --port 8765
```

打开 [本地工作台](http://127.0.0.1:8765)。任务、报告和演进记录默认保存在 `.rasbot/`。

## 运行精度测试

先在「平台设置 → 精度测试环境」连接 NPU 和 GPU，按需勾选跳板机，执行「环境配置」确认队列。配置完成后可单独启动「用例冒烟」。普通精度任务和演进试验共用这套精度测试环境。

创建普通任务时，RASBot 将算子绑定到当前采用的 Agent 版本，尚无晋升版本时使用初始基线。组装执行目录时，可演进的文件取自绑定版本的快照，其余所需源码和该算子的任务资产取自本机 PrecisionTesting 工作副本。

所选执行引擎按该版本的 Skill 和脚本生成用例、通过远端 ATK 队列执行测试，并将产物写入任务工作区。工作台的“任务成功”表示本次执行成功结束。算子精度结论见 PrecisionTesting 的原始报告，报告生成后可从任务详情打开。[硬件配置与运行产物](docs/precision-runtime.md)

## 运行精度测试Agent演进

在「自主演进」中填写改进目标，选择要诊断的历史任务和独立验证算子。执行引擎分析所选任务的实际运行证据，在基线源码副本上开发并检查候选版本。

开发收尾时，平台收集一次交付源码，检查其与引擎声明的审查版本一致，并与基线比较。有实际改动时，平台在同一事务中登记候选版本和评测状态。下一次调度按登记的版本启动对照任务。基线和候选分别在两个固定验证算子及本轮选定的独立验证算子上执行精度测试。基线和候选自行决定用例设计和数量。每项任务完成后核验证据，全部完成后进行 benchmark 评分和晋升决策。[候选开发与交付](docs/candidate-development.md)

候选晋升后，新建普通任务使用晋升版，后续演进也以它作为对照基线。[完整评分与晋升条件](docs/evaluation.md)

## 开发与文档

在仓库根目录运行测试：

```powershell
python -m unittest discover -s tests -v
```

[安装与迁移](docs/portability.md) · [候选开发与自主演进](docs/evolution.md) · [文档目录](docs/README.md) · [MIT 许可证](LICENSE)
