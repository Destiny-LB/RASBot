"""Hardware environment and ATK queue access for Precision tasks."""
from pathlib import Path

CONNECT_ENVIRONMENT_HINT = "请先在平台设置中连接精度测试环境"
SSH_COMMAND = Path(__file__).with_name("ssh_command.py")
