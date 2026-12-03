import json
from unittest.mock import patch


def configure_queue(root):
    bridge = root / "ssh-session.json"
    bridge.write_text("{}")
    nodes = {role: dict(host=role, port=22, user="test") for role in ("jump", "npu", "gpu")}
    route = dict(queue_role="jump", server="test-npu", nodes=nodes,
                 root="/remote", bridge=str(bridge))
    (root / "hardware.json").write_text(json.dumps(route))
    return route


def mock_queue_probe(test):
    probe = patch("rasbot.precision.hardware.atk_queue.check_route")
    result = probe.start()
    test.addCleanup(probe.stop)
    return result
