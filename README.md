# RASBot

RASBot 是一个运行在 Windows 本机的精度测试工作台。选择算子后，OpenCode 按 PrecisionTesting 的流程生成用例、提交 ATK 真机测试并生成精度报告。工作台也可以用同一套流程评测候选改动，决定是否用于后续任务。

## 启动工作台

准备 Python 3.10+、已配置模型的 OpenCode v2 和本地 PrecisionTesting 仓库。以下命令在 RASBot 仓库根目录执行，假设 PrecisionTesting 位于同级目录。

```powershell
python -m venv .venv
.\.venv\Scripts\python -m pip install -e .
.\.venv\Scripts\python -m pip install -r requirements-tools.txt --target .rasbot/tool-deps
.\.venv\Scripts\python -m rasbot serve --repo ..\PrecisionTesting-main --port 8765
```

打开 [本地工作台](http://127.0.0.1:8765)。任务、报告和演进记录默认保存在 `.rasbot/`。

## 运行精度测试

先在「平台设置 → 精度测试环境」连接三台设备，执行「环境配置」，确认队列部署后可单独启动「用例冒烟」。普通精度任务和演进任务共用该队列连接。在工作台选择算子并创建任务时，RASBot 绑定当前采用的版本。尚无晋升版本时绑定初始基线。RASBot 为每个任务组装执行目录：演进范围内的文件取自采用版本，范围外的源码和任务资产取自本机原仓库。

OpenCode 在本机按该版本的 Skill 和脚本生成用例，通过远端 ATK 队列执行真机测试，再将结果和报告写回 RASBot 任务工作区。完成后可从工作台打开 PrecisionTesting 的原始报告。[硬件配置与运行产物](docs/precision-runtime.md)

## 评测候选改动

在「自主演进」中选择一个诊断算子，从算子目录选择评测任务。诊断结果用于开发候选。基线和候选分别完成独立任务，平台保存配对证据。

候选晋升后，新建普通任务使用晋升版，后续演进也以它作为对照基线。[完整评分与晋升条件](docs/evaluation.md)

## 开发与文档

在仓库根目录运行测试：

```powershell
.\.venv\Scripts\python -m unittest discover -s tests -v
```

[安装与迁移](docs/portability.md) · [候选开发与自主演进](docs/evolution.md) · [文档目录](docs/README.md) · [MIT 许可证](LICENSE)
