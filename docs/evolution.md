# 自主演进

每次启动创建一个演进任务，以当前采用版本为基线，开发并独立评测一个候选。

内部的 `run` 表示一次演进任务执行，`evolution_runs` 保存任务记录；不存在额外的轮次计数或轮次管理层。同一任务内的开发、检查和修复往返属于开发过程，不创建新的演进任务。保留现有表名、任务 ID 和接口字段以兼容历史记录。

## 入口、样本与调度

配置硬件后，在工作台“自主演进”页选择诊断算子和评测任务。至少选择两个不同算子，首个用于诊断，其余用于独立评测。可选任务来自算子目录；推荐操作只填充选择，点击启动后才创建演进任务。

服务端每 5 秒推进，关闭页面不停止演进任务，重启后继续观察已有会话。启动前固定基线版本、模型、任务资产、评价政策及源码摘要；固定资产发生变化会使实验失效。修改平台代码前应结束活动演进任务。

## 候选修改范围

当前范围为 `precision-generation-toolchain`：13 个核心文件与受限辅助目录。核心文件可修改、不可删除：

- `docs/decorated_atk_operator_schema__yaml.md`
- `docs/simplified_atk_test_rules__json.md`
- `docs/trigger_library.md`
- `openskill/00_prepare_task.md`
- `openskill/01_generate_test_rules.md`
- `openskill/02_run_atk_verification.md`
- `openskill/03_analyze_precision_report.md`
- `prompts/generate_prompt__repo_version_DS_aclnnName.py`
- `prompts/prompt_template.md`
- `scripts/create_workspace.py`
- `scripts/prepare_atk_submission.py`
- `scripts/verify_schema.py`
- `scripts/verify_trigger_coverage.py`

可新增、修改和删除的辅助模块：

- `scripts/generation/**`：.json, .py
- `scripts/common/**`：.json, .py
- `prompts/fragments/**`：.md, .txt
- `docs/generation/**`：.json, .md
- `tests/generation/**`：.json, .py

不开放 atk_queue、固定任务、逐算子提示词、ops/offline、ground truth 和 verify_precision_report.py。Precision 的行为变更写入绑定版本的 Skill、提示词或脚本。开发结束时与当前任务基线比较源码，内容完全相同则结束当前任务，不登记候选、不启动候选评测。正式配对使用当前任务冻结的采用版作为基线。

四个 Skill 随 Harness 源码冻结。候选开发使用当前任务基线及本次提案已修改的文件准备诊断工作区，并在其中自选与改动相关的本地检查。正式评测执行 ATK 并核对分析报告与逐例硬件回执。

普通任务、基线和候选共用一条任务指令。RASBot 向执行引擎指定算子目录，通过 `task-context.md` 提供工作区、队列入口和适用的用例预算。算子提示词的来源和使用方式由绑定的 Precision Harness 决定。

## 源码版本与执行流程

1. 演进任务冻结基线的源码与执行文件。采用记录和评测结果共同引用实际参与比较的 Harness。
2. 改进器同时收到执行证据、基线版本的源文件全文。演进任务的文件提案可以包含 `file_changes`，键为相对路径，值为修改后的完整文件内容；开启开发会话时可省略改动，直接评测须提交相对基线的实际文件改动，null 可删除辅助文件但不可删除核心入口。提案阶段仅允许在提供的诊断资料范围内使用只读检索工具，平台在候选注册时保存源码快照。
3. 平台检查路径、文件类型、大小和 Python 编译语法，将变更合并为完整 `execution_files` 快照。所有内容参与版本哈希。语法检查不代表功能正确。
4. 基线和候选使用普通精度任务执行器。每个子任务按绑定版本组装本机 execution/，创建私有 workspace/，在独立执行引擎会话中执行 Skill，并提交到远端 ATK 队列。同一算子共享演进任务开始时冻结的固定输入。
5. 普通任务收尾后，演进评价核对冻结的文件、远端正式作业及其输入摘要、ATK 逐例记录和本机报告。额外的聚焦诊断不计入正式用例统计。证据不足会记录在演进结果中。
6. 晋升后，新建普通任务绑定该采用版本；下次手动启动演进时，以该版本为基线。原 PrecisionTesting 仓库不会被发布覆盖。回滚恢复晋升前的采用记录；若此前没有显式采用记录，则恢复使用默认基线。
7. 版本观测展示 Skill、脚本的逐文件 diff；演进记录展示候选源文件。

## 决策

`precision/benchmark/scoring.py` 生成配对成绩单，`precision/promotion.py` 作出领域晋升决定，详见[精度评价与轨迹分析](evaluation.md)。

## 配对评测与版本采用

每轮一个候选，基线与候选在所选诊断和评测算子上分别执行原生任务。每版 Harness 自行决定用例设计与执行数量。质量分差、输入域变化和实际用量记录在 `decision.pairs`。采用和回滚作用于 Precision 的默认版本。

## 评价与提案

评价证据的核验流程见[评价与轨迹分析](evaluation.md)。提案的 `meta_evaluation` 字段供记录评价局限和建议。

提案使用简体中文撰写诊断、源码改进方案和元评价建议；JSON 键、代码、路径与命令保持原文。初始提案通过结构化 JSON 提交；随后默认开启候选开发会话，允许修改、试跑和修复，见 [候选开发](candidate-development.md)。

执行文件包是版本副本隔离，不是操作系统沙箱。脚本继承执行引擎执行环境权限；文件完整性不能证明某脚本被调用，需结合工具轨迹检查。RASBot 按会话策略自动答复工具权限请求。候选方案规划阶段只允许在指定诊断目录内读取和检索。

## 持久化、接口与恢复

- `evolution_runs` 保存协议、模型、证据、候选、试验、决策及时间线。
- `versions` 保存内容寻址版本及父子关系；`champions` 按 Agent 保存采用版本。
- 每个任务保存指令、会话轨迹、验证日志和产物摘要；版本观测展示源码 diff、关联评测与当前采用状态。
- `POST /api/evolution/start` 启动，精度任务通过 `slugs` 指定诊断和评测算子，以及可选的模型和 Agent。未传模型时，平台从偏好设置或执行引擎配置解析模型并固定到当前任务。
- `GET /api/evolution` 查询，`POST /api/evolution/tick` 单步推进，`POST /api/evolution/cancel` 请求停止，POST 均使用平台请求令牌。
- `POST /api/evolution/rollback` 传入已晋升演进任务 `id`；当前采用版本仍为该候选时才能回退，历史任务不改绑。

网络不确定时不重发提案；`proposal_starting` / `proposal_unknown` 需要核查会话后处理。取消保持 `cancelling` 直到确认引擎终态。
