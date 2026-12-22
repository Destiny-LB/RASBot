"""Minimal domain boundaries for engine-owned collaboration."""
import json


def prompt(dev):
    return (f"候选源码目录：{dev['package']}\n临时目录：{dev['scratch']}\n"
            f"基线源码快照（JSON 文件）：{dev.get('baseline_sources')}\n"
            '材料定位：候选源码目录包含当前可修改的实际文件；基线快照是“相对文件路径→完整源码文本”的 JSON 对象，不是源码目录，也不包含 version 等任务元数据。'
            '比较改动时用 JSON 解析器读取基线，只提取需要比较的文件键，不必把整份快照输出到上下文。'
            '临时目录用于实验副本、测试和中间产物。使用给出的绝对路径，不依赖子智能体的当前目录。\n'
            '候选目录内自主修改、新增、删除和重构，不限制辅助文件类型与子目录；tasks 保留给运行时注入的任务资产，atk_queue 和 .atk_queue 保留给真机队列，.git 是版本控制元数据，不作为候选源码交付。'
            '保留调用方依赖的核心 scripts/openskill 入口及公共接口。历史任务、原始证据、基线、平台和评价机制只读；实验所需文件由引擎自行复制到临时目录，勿改写历史现场。'
            '检查器使用以下命令生成被检查版本：python ' + json.dumps(dev['version_tool']) +
            '。开始检查时记录版本，确认通过后再次运行；若版本变化必须重新检查。交付时填工具输出的 version，禁止手工生成哈希清单。'
            '完成后停止所有候选写入，简要说明检查依据和未验证项。')
