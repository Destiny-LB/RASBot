# 自主演进

平台以 LLM 引导的单轮候选引擎为基础，并支持按轮数推进的长期目标：依次探索执行指令、Skill 和脚本假设，可从被拒绝的历史候选继续开发，但始终与当前采用版本做独立配对比较。它是串行的有限多候选探索，不是并行种群搜索，也不会无限自动启动下一轮。

## 多轮候选提案

长期目标创建下一轮时，从目标内同基线、可比较且未经人工干预的历史候选中选择开发父代。精度 benchmark 要求父代具备平均正收益、新增输入域或已记录的效率收益；无合格候选时使用当前采用版。历史诊断绑定父代来源轮次，最近轮次单独记录。正式晋级仍与本轮冻结的采用版比较。

长期目标中的每轮提案必须提交开发计划，写明观察、原因假设、拟修改组件、预期和反证条件。OpenCode 在开发副本中实施改动并试跑诊断任务，经独立开发验收后冻结候选。单独启动一轮时，提案可直接提交文件改动；是否再进入开发会话由该轮的 development 设置决定。

## 入口、样本与调度

配置硬件后，在工作台“自主演进”页选择诊断算子和评测任务。至少选择两个不同算子，首个用于诊断，其余用于独立评测。可选任务来自算子目录；推荐操作只填充选择，点击启动后才创建轮次。

服务端每 5 秒推进，关闭页面不停止轮次，重启后继续观察已有会话。启动前固定父版本、模型、任务资产、评价政策及源码摘要；固定资产发生变化会使实验失效。修改平台代码前应结束活动轮次。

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

不开放 atk_queue、固定任务、逐算子提示词、ops/offline、ground truth 和 verify_precision_report.py。执行指令 `agent_instructions` 也可修改。

四个 Skill 随 Harness 源码冻结。候选开发阶段可在诊断工作区验证生成产物；正式评测执行 ATK 并核对分析报告与逐例硬件回执。

普通任务和演进子任务共用简短启动指令：针对对应 tasks/ 算子目录，按 openskill 从 Step 1 开始生成测试用例、执行并分析。本轮运行配置由 task-context.md 提供。

## 源码版本与执行流程

1. 轮次冻结基线的源码与执行文件。采用记录和评测结果共同引用实际参与比较的 Harness。
2. 改进器同时收到执行证据、父版本指令和源文件全文。多轮提案返回开发计划，源码改动在开发副本中实施。单轮文件提案可以包含 `file_changes`，键为相对路径，值为修改后的完整文件内容；省略或空对象表示不改文件，null 可删除辅助文件但不可删除核心入口。提案阶段禁止改进会话直接调用工具，平台在候选注册时保存源码快照。
3. 平台检查路径、文件类型、大小和 Python 编译语法，将变更合并为完整 `execution_files` 快照。所有内容参与版本哈希。语法检查不代表功能正确。
4. 基线和候选使用普通精度任务执行器。每个子任务按绑定版本组装本机 execution/，创建私有 workspace/，在独立 OpenCode 会话中执行 Skill，并提交到远端 ATK 队列。同一算子共享轮次开始时冻结的固定输入。
5. 普通任务收尾后，演进评价核对冻结的文件、远端正式作业及其输入摘要、ATK 逐例记录和本机报告。额外的聚焦诊断不计入正式用例统计。证据不足会记录在演进结果中。
6. 晋升后新建普通任务和后续演进使用该候选作为采用版本。原 PrecisionTesting 仓库不会被发布覆盖。回滚恢复晋升前的采用记录；若此前没有显式采用记录，则恢复使用默认基线。
7. 版本观测展示 Skill、脚本的逐文件 diff；演进记录展示候选源文件。

## 决策

正式精度裁决由 `precision_bench.py` 执行，详见[精度评价与轨迹分析](evaluation.md)。

## 配对用例上限与版本采用

每轮一个候选，基线与候选在所选诊断和评测算子上分别执行原生任务。每个独立算子的两版共享用例上限。质量分差、输入域变化和实际用量记录在 `decision.pairs`。采用和回滚作用于 Precision 的默认版本。

## 评价与提案

评价证据的核验流程见[评价与轨迹分析](evaluation.md)。提案的 `meta_evaluation` 字段供记录评价局限和建议。

提案使用简体中文撰写诊断、执行指令和元评价建议；JSON 键、代码、路径与命令保持原文。初始提案通过结构化 JSON 提交；随后默认开启候选开发会话，允许修改、试跑和修复，见 [候选开发](candidate-development.md)。

执行文件包是版本副本隔离，不是操作系统沙箱。脚本继承 OpenCode 执行环境权限；文件完整性不能证明某脚本被调用，需结合工具轨迹检查。权限请求不会被平台自动批准。

## 持久化、接口与恢复

- `evolution_runs` 保存协议、模型、证据、候选、试验、决策及时间线。
- `versions` 保存内容寻址版本及父子关系；`champions` 按 Agent 保存采用版本。
- 每个任务保存指令、会话轨迹、验证日志和产物摘要；版本观测展示指令及源码 diff、关联评测与当前采用状态。
- `POST /api/evolution/start` 启动，精度任务通过 `slugs` 指定诊断和评测算子，以及可选的模型和 Agent。未传模型时，平台从偏好设置或 OpenCode 配置解析模型并固定到本轮。
- `GET /api/evolution` 查询，`POST /api/evolution/tick` 单步推进，`POST /api/evolution/cancel` 请求停止，POST 均使用平台请求令牌。
- `POST /api/evolution/rollback` 传入已晋升轮次 `id`；当前采用版本仍为该候选时才能回退，历史任务不改绑。

网络不确定时不重发提案；`proposal_starting` / `proposal_unknown` 需要核查会话后处理。取消保持 `cancelling` 直到确认引擎终态。

## 长期目标、探索与经验

精度工作台的“长期演进目标”复用上方选择的诊断算子和独立评测算子。每个目标可运行 1～12 轮。启动一轮即占用一个轮次名额。

每轮都与当前采用的基线比较。开发父版本可以取自本目标中基线相同、证据可比且无人为干预的被拒候选。精度轮次按 benchmark 平均增益排序，同分时优先丢失输入域较少的候选，再选较新的轮次。没有合格候选时，从当前采用版本开发。晋升事务内再次核对基线，并查询本轮子任务的人工消息记录。通过工作台发送人工消息时，平台先记录发送意图；即使 OpenCode 的响应丢失，该轮也按存在人工干预处理。子任务收尾时还会检查 OpenCode 会话中的用户消息，出现初始提示以外的用户消息，该试验即失去参评资格。晋升前会再次核对每个试验的产物和共享输入指纹。

长期目标创建轮次时启用候选开发。候选通过独立开发验收后，才进入正式配对评测和晋升裁决。目标不会自动把无结论当作失败改进证据：失败、取消、基础设施问题会进入 `needs_attention`，需检查后继续。自上次晋升以来累计三轮被拒，或达到轮数上限时，目标停止。无结论、失败和取消的轮次计入总轮数，单独触发待处理状态。暂停会取消当前轮并等待停止确认；继续时创建下一轮，不重放原会话。

`campaigns` 持久化目标、轮数上限、实验关联及状态。创建实验时原子写入目标 ID 和轮次索引，目标控制器重启时先根据归属恢复，避免“实验已创建、目标记录尚未更新”造成重复创建。当前服务为单进程控制平面，不支持多个服务进程同时调度同一数据库。

`experiences` 每轮只记录一次，包含成功、拒绝和失败结果、父版本、对照版本、决策、试验 ID 与评价器。下一轮从当前 Agent 最近 100 条经验中检索，提供评价器指纹时先按指纹筛选，再按失败阶段、失败类型和修改组件的匹配数排序，最多取六项摘要；原始正式评测任务内容不进入经验提示。经验是实验观察，不是自动推导出的通用规律；历史晋升可能已回退。评测集跨轮复用，因此不能宣称存在永久未见保留集。

- `GET /api/campaigns`：目标列表。
- `POST /api/campaigns/start`：`objective`、`agent_id`、`max_rounds`，精度目标通过 `slugs` 选择算子，可选 `model`。
- `POST /api/campaigns/control`：`id` 与 `action`（pause/resume/stop）。
- `GET /api/experiences?agent_id=precision`：带证据的经验记录。

调度每个 Agent 最多一个活动轮次；不同领域可建立各自目标，但目前没有 GPU/硬件资源池，也没有并行候选执行。源码仍使用内容寻址包，不依赖 Git worktree。
