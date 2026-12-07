# Agent 分层与扩展边界

平台界面以 Agent、任务、执行 Harness、证据、评价器和版本为通用对象。PrecisionTesting 是第一个领域适配器，算子、Step 1、ATK 输入、正式用例数量等知识由该适配器提供。

## 模块职责

| 模块 | 负责的工作 |
|---|---|
| `task_management/` | 任务创建、版本归属、运行状态、后台推进与取消。用户任务和演进子任务使用同一个入口。 |
| `evolution/` | 演进任务、证据选择、候选开发与评测验收的调度、版本采用及回滚。 |
| `precision/` | PrecisionAgent、Harness 工作区、环境和 ATK 队列、精度证据、领域评分与证据核验。 |
| `precision/hardware/` | 管理 SSH 连接、ATK 队列探测和作业访问。 |
| `precision/development/` | 为候选 Harness 准备私有工作区，收集源码修改并检查交付完整性。 |
| `precision/evaluation/` | 组织基线与候选的对照任务，采集和复核执行证据，调用 benchmark 评分。 |
| `precision/benchmark/` | 选择登记的评测任务，计算能力和效率，汇总对照成绩单。 |
| `precision/promotion.py` | 根据 benchmark 成绩单作出领域晋升决策。 |
| `engines/` | 执行引擎注册、会话接口和各引擎的启动与消息转换。 |

普通任务由 `Runtime.create` 进入任务服务，由注册的领域适配器执行。精度演进通过同一入口创建带演进任务 ID、固定模型和版本的子任务。执行与证据核验共享领域输入约定。后台按领域推进任务；演进子任务的停止由所属演进任务发起。

- `agents.py / AgentRegistry`：注册能力、展示名称、可用状态、领域适配器。未注册的 Agent 无法通过 API 执行。
- `PrecisionAgent`：任务目录与名称、任务提示词、准备工作区、固定资产、执行契约打包、产物校验、评价结果和演进约束。
- `runtime.py`：任务状态推进、根据 Agent 分发准备过程、采用版本查询及跨 Agent 版本校验。
- `task_management/analysis.py` 根据任务事件和会话快照诊断耗时与工具失败，由任务所属 Agent 补充领域证据。
- `evolution/experience.py` 在演进任务结束时归档失败阶段、源码变更和晋升依据，供经验查询。
- `engines/models.py` 管理各引擎的模型选择，并为任务会话和演进任务解析模型。
- `precision/development/command_timeouts.py` 定义本地诊断命令的超时，随 Precision 评价协议进入演进任务快照。
- `task_management/sessions.py` 读取任务绑定的会话、记录面板追加消息和会话证据。会话操作使用 `engines/contract.py` 中的 `SessionClient` 接口。新增执行引擎应在适配层为 RASBot 会话实现工具自动授权，普通任务和演进共用同一策略。
- `engines/opencode.py`、`engines/dsh.py`、`engines/claude.py` 和 `engines/codex.py` 分别提供引擎启动方式和模型配置。`engines/acp_transport.py` 负责标准输入输出上的 JSON-RPC，`engines/acp_client.py` 复用会话、权限回调及轨迹记录。接入新执行引擎时，实现 `EngineBackend` 和 `SessionClient`，在 `engines/catalog.py` 登记显示名、发现函数、构造器、评测需冻结的模块、模型偏好文件和历史会话读取函数。
- 平台记录创建会话的引擎标识 `engine_id` 和实例地址 `url`。读取活动会话、中断和关闭会话时，平台同时校验引擎 ID 和实例地址。
- `session_context()` 按时间顺序返回消息。助手消息的 `content` 包含文本和工具调用，工具状态位于 `state.status`。末尾的 `idle` 标记当前会话请求结束，不代表整个演进任务结束，`outcome` 区分成功、失败、中断和无法确认。适配器可以保留额外事件。四个内置引擎共用 `tests/test_session_contract.py` 的断言。
- `evolution/selection.py`：Precision 从本地算子目录读取可选任务，并核对两个固定算子是否可用。平台启动精度演进时另行检查硬件配置。使用通用选择器的 Agent 从各自持久化的评测池取题。
- `evolution/engine_development.py` 负责开发交付。它调用领域适配器收集一次最终源码，核对检查器声明的版本，与基线比较，并请求登记候选。Precision 的源码收集与变更摘要位于 `precision/development/sources.py`。
- `evolution/runner.py` 负责持久化阶段交接。它调用 `core.py` 写入带父版本的候选快照，在同一事务中保存演进记录的候选 ID 和评测状态。后续调度按领域协议启动对照任务，处理晋升或回滚。
- 界面：新建任务先选 Agent；领域任务选择位于其配置区。任务列表显示名称和所属 Agent；演进页绑定 Agent；版本审计显示版本所属 Agent 与各自采用状态。

## 扩展接口

任务 API 使用 `state` 字段。所有 Agent 共用以下公开状态，各执行路径只上报实际经过的阶段。

| 阶段 | API 值与中文显示 |
|---|---|
| 排队或准备中 | `pending` 待执行 |
| 工作流执行或收尾校验 | `running` 运行中 |
| 已请求取消，等待取消确认 | `cancelling` 取消中 |
| 终态 | `succeeded` 任务成功、`failed` 任务失败、`cancelled` 已取消 |

任务列表、详情、操作响应和时间线使用同一套映射。演进任务与版本审计中引用的任务也采用公开状态。工作流阶段、执行引擎会话结果和评价器结论保留各自语义。新增平台内部任务状态时，在 `rasbot/task_management/states.py` 中登记相应的公开值。

普通任务与演进子任务均通过注册的 Agent 创建。托管型 Agent 可提供 `initial_version`、`create_task` 和 `workflow_driver`。服务按任务所属 Agent 查询状态、读取报告位置和转发取消请求，后台周期性调用驱动的 `tick_all()`。Precision 驱动通过统一引擎接口管理会话、SSH 队列和回执。运行环境提供工作区与连接能力，绑定版本的 Skill、提示词和脚本决定冒烟、分批、诊断与重试。

Precision 通过 `precision/evaluation/protocol.py` 接入评测验收。`evolution/evaluation.py` 按演进任务标识派发对照任务，普通任务与演进子任务共用 `precision/execution/`。每版 Harness 在自己的工作区决定用例设计和数量。评测通过 `precision.execution.workflow.execution_result` 读取执行结果，`precision/evaluation/worker.py` 调度证据核验，`provenance.py` 按队列和工作区核对来源，`evidence.py` 采集 benchmark 需要的报告、输入和日志，`verification.py` 在收尾时核验完整性，`precision/benchmark/scoring.py` 为固定任务和独立验证任务生成 benchmark 成绩单。评测协议将证据复核、benchmark 评分及晋升决策交给通用收尾流程依次执行。领域晋升规则位于 `precision/promotion.py`，以成绩单为输入。通用演进层按该决定提交晋升，并处理基线并发变化与回滚。

适配器提供元数据 `id/name/available/execution/evolution/task_label/harness_id/evaluator_id/evolution_goal`，并通过 `catalog/title/eligible` 提供任务目录与选择规则。

Demo 通过 `advance()` 调用 `prepare` 并返回终态。需要执行引擎的领域 Agent 通过 `create_task/workflow_driver` 创建并推进任务，会话由领域工作流启动。参与演进的适配器提供资产、策略、候选工作区和交付接口。通用选择器默认选取最近的合格历史任务和不同的评测算子。Precision 的 `trial_protocol` 单独负责选题、计分和晋升判定。采用通用评测流程的适配器通过 `evaluate(task)` 返回 `passed` 与 `comparable`，由领域适配器解释任务终态。

可通过 `runtime.registry.register(adapter)` 或构建 Runtime 时注入 registry 注册适配器。当前为代码级扩展接口，不是动态安装插件系统。可信适配器必须固定自身验证实现与任务资产；权限和操作系统隔离仍需另行部署。

任务参数以领域任务模板 key 为主，平台尚未实现任意参数表单与远程资源调度。执行引擎支持 DSH、OpenCode、Claude Code 和 Codex。SDC、弹性容错仅展示“未接入”，不包含实际检测或容错能力。

## Agent 隔离

任务通过 `domain` 和 `slug` 标识 Agent 与任务模板。演进记录显式保存 `agent_id`，候选 Harness 记录所属 Agent。

`champions` 按 Agent 键管理采用版本，晋升或回滚只影响对应 Agent。

### 开发适配器边界与诊断反馈

领域适配器提供工作区准备、领域约束、源码收集、保护资产和差异记录。执行引擎管理开发器与检查器的内部协作，平台只维护整个开发任务及开发交付检查。

开发准备时记录源码哈希，结束时记录实际新增、修改、删除的文件及组件，经验记录据此标识实际改动。演进任务从候选开发切换到评测验收时保存当前阶段，结束时按该阶段归档。演进任务归档记录包含本轮决策原因、候选源码变更摘要及相关文件的相对路径；不返回正式评测任务内容、原始日志或绝对路径。

### 执行包领域解耦

`source_package.py` 只负责安全相对路径、通用文件清单、文本及固定字节资产落盘、哈希与完整性检查，不选择领域目录、不改写内容。Precision 的初始基线文件选择、候选路径校验、Python 语法检查、Trigger Library 与当前任务 runnable 依赖由 `precision/package.py` 实现。Precision 在创建初始 Harness 时保存源码快照，演进时通过 `validate_execution` 校验基线，交付时通过 `collect_development` 收集并校验完整候选源码。参与源码演进的适配器须在基线版本中提供完整源码快照。版本页按当前及父版本保存的内容展示首次源码快照或源码差异。关联评测展示 Precision 的基线与候选能力分 Q、相对效率 E 和综合增益 G；采用通用通过数评测的 Agent 展示相应的通过数。新增领域需要提供自己的策略，不能直接用通用路径合法性代替领域授权。

任务成功使用内部状态 task_succeeded。普通精度任务在会话结束后进入 validating，由 Precision 适配器检查正式比较范围和交付证据。交付不足映射为 failed，会话结果独立保存。
