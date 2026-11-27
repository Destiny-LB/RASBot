# Agent 分层与扩展边界

平台界面以 Agent、任务、执行 Harness、证据、评价器和版本为通用对象。PrecisionTesting 是第一个领域适配器，算子、Step 1、ATK 输入、正式用例数量等知识由该适配器提供。

## 模块职责

- `agents.py / AgentRegistry`：注册能力、展示名称、可用状态、领域适配器。未注册的 Agent 无法通过 API 执行。
- `PrecisionAgent`：任务目录与名称、任务提示词、准备工作区、固定资产、执行契约打包、产物校验、评价结果和演进约束。
- `runtime.py`：任务状态推进、根据 Agent 分发准备过程、采用版本查询及跨 Agent 版本校验。
- `opencode_service.py`：OpenCode 会话与工具权限生命周期，契约打包和校验通过适配器调用。
- `evolution_selection.py`：Precision 在存在 SSH 会话配置时从算子目录提供选择；其他支持演进的 Agent 使用各自持久化的评测池，并由适配器提供保留任务排序。
- `evolution.py`：提案、版本登记、成对执行和晋升/回滚编排；使用所选 Agent 的固定政策、评价结果与资产列表。
- 界面：新建任务先选 Agent；领域任务选择位于其配置区。任务列表显示名称和所属 Agent；演进页绑定 Agent；版本审计显示版本所属 Agent 与各自采用状态。

## 扩展接口

适配器提供元数据 `id/name/available/execution/evolution/task_label/description/harness_id/evaluator_id/evolution_goal`，以及 `catalog/title/eligible/prepare`。

使用 OpenCode 的适配器还需提供 `task_prompt/bundle/validate`。参与自主演进时提供 `assets/policy/proposal_constraints/holdout_key/evaluate`。`evaluate(task)` 返回 `passed` 与 `comparable`，由领域适配器解释任务终态。

可通过 `runtime.registry.register(adapter)` 或构建 Runtime 时注入 registry 注册适配器。当前为代码级扩展接口，不是动态安装插件系统。可信适配器必须固定自身验证实现与任务资产；权限和操作系统隔离仍需另行部署。

任务参数以领域任务模板 key 为主，任意参数表单、远程资源调度与通用执行后端尚未实现。当前执行器仍是 OpenCode；SDC、弹性容错仅展示“未接入”，不包含实际检测或容错能力。

## Agent 隔离

任务通过 `domain` 和 `slug` 标识 Agent 与任务模板。演进记录显式保存 `agent_id`，候选 Harness 记录所属 Agent。

`champions` 按 Agent 键管理采用版本，晋升或回滚只影响对应 Agent。

### 开发适配器边界与诊断反馈

领域适配器负责 `prepare_development`、`development_prompt`、`development_asset_changes`、`collect_development`、`observe_development` 和 `check_development`。开发编排器只管理会话、开发超时、检查点和冻结状态。Precision 的目录、Skill、ATK 参考资产和契约实现集中在 `precision_development.py`。其他领域仍需实现自己的执行和评价适配器。

开发准备时记录源码哈希，结束时记录实际新增、修改、删除的文件及组件，经验记录据此标识实际改动。经验召回与下一轮选择携带经过筛选的诊断工作区验收原因、相对路径及源码变更摘要；不返回正式评测任务内容、原始日志或绝对路径。

### 执行包领域解耦

`execution_package.py` 只负责安全相对路径、通用文件清单、文本及固定字节资产落盘、哈希与完整性检查，不选择领域目录、不改写内容。Precision 的可编辑文件白名单、Python 语法检查、Skill 路径适配、Trigger Library 与当前任务 runnable 依赖由 `precision_package.py` 实现。演进引擎通过适配器的 `snapshot_execution`、`validate_execution`、`apply_execution_changes` 操作候选源码。新增领域需要提供自己的策略，不能直接用通用路径合法性代替领域授权。
