# 源码提交与迁移边界

迁移已有工作台时，先停止服务并备份数据目录。版本源码、摘要与晋升成绩单位于 `.rasbot/versions/`，需与同一时间的 `.rasbot/rasbot.db` 一起保存和恢复。

仓库提交源代码、通用文档、合成测试和依赖声明；不提交运行数据。`.rasbot/`、`.local/`、`.env*`（示例除外）、执行引擎本机配置、数据库、日志、凭据及构建缓存由 .gitignore 排除。

## 另一台机器的部署

当前完整托管工作流仅支持 Windows，要求 Python 3.10+ 与至少一种已配置模型的执行引擎（DSH、OpenCode、Claude Code 或 Codex）。执行引擎均通过 ACP 标准输入输出接入。

```powershell
python -m venv .venv
.\.venv\Scripts\python -m pip install .
.\.venv\Scripts\python -m pip install -r requirements-tools.txt --target .rasbot/tool-deps
# 单独准备 PrecisionTesting，并在执行引擎中配置模型。
# 将引号内的占位符替换为实际的 PrecisionTesting Git 工作树绝对路径。
.\.venv\Scripts\rasbot --repo "<PrecisionTesting绝对路径>" --data .rasbot
```

如改用其他数据目录，将工具依赖安装到该目录的 `tool-deps` 子目录。在新机器的「平台设置 → 精度测试环境」重新填写并连接 NPU 和 GPU，需要时勾选跳板机。平台用当前 Windows 用户的 DPAPI 保存密码。连接后的环境配置与核验步骤见下方接入说明。[正式演进评测](precision-runtime.md#正式演进评测)

精度演进题库随 RASBot 源码分发。所选 PrecisionTesting 仓库须包含两道固定题和本轮选用的独立题资产。[精度题库与评分规则](precision-benchmark.md)

源码也可直接用 `python -m rasbot serve` 启动。使用 OpenCode 时，平台优先从 PATH 查找原生 opencode.exe，Windows npm 安装目录是后备候选；非标准安装用 RASBOT_OPENCODE_BIN 指定。不要把实际安装路径写进源码。

`--repo` 或 RASBOT_PRECISION_REPO 显式指定领域项目；省略时的 ../PrecisionTesting-main 是相对当前工作目录的便利默认值，不是内置依赖。PrecisionTesting、模型、工具链和硬件都不随 RASBot 包分发。

## 托管环境限制

Linux/macOS 的平台核心模块可以测试，但托管凭据保护当前主动拒绝非 Windows。真正跨操作系统运行需要提供系统凭据存储适配并验收，不应通过明文保存密钥掩盖此限制。Python 或执行引擎版本升级也需做 API 兼容检查。

## 提交前检查

`git diff --cached --name-only` 查看实际提交文件；`git diff --cached` 审查内容。忽略规则不会保护已经跟踪的文件。把运行目录改到仓库内其他位置时，应补充对应忽略规则。不要提交整个本机工作目录压缩包。
