from engine_fixture import mock_client
import json
import os
import socket
import tempfile
import threading
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import ANY, Mock, patch

import paramiko

from rasbot.environment import Environment, ROLES, SMOKE, remote_call
from rasbot.hardware import Queue, require_config


class TestSSHServer(paramiko.ServerInterface):
    def check_auth_password(self, username, password):
        return paramiko.AUTH_SUCCESSFUL if password == "fixture-password" else paramiko.AUTH_FAILED

    def check_channel_request(self, kind, chanid):
        return paramiko.OPEN_SUCCEEDED

    def check_channel_exec_request(self, channel, command):
        def respond():
            data = channel.makefile("rb").read()
            if command == b"hold-open":
                while not channel.closed:
                    time.sleep(.01)
                return
            channel.sendall(command + b":" + data)
            channel.send_exit_status(0)
            channel.close()
        threading.Thread(target=respond, daemon=True).start()
        return True


@unittest.skipUnless(os.name == "nt", "Windows DPAPI")
class EnvironmentTests(unittest.TestCase):
    def test_three_connections_credentials_and_smoke(self):
        with tempfile.TemporaryDirectory() as tmp, socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            sock.listen()
            key = paramiko.RSAKey.generate(2048)
            def accept():
                for _ in ROLES:
                    connection, _ = sock.accept()
                    def serve(connection):
                        with paramiko.Transport(connection) as transport:
                            transport.add_server_key(key)
                            transport.start_server(server=TestSSHServer())
                            channels = []
                            while transport.is_active():
                                channel = transport.accept(.1)
                                if channel:
                                    channels.append(channel)
                    threading.Thread(target=serve, args=(connection,), daemon=True).start()
            threading.Thread(target=accept, daemon=True).start()
            runtime, engine = Mock(), Mock()
            runtime.store.root = Path(tmp)
            runtime.repo = Path(tmp)
            env = Environment(runtime, engine)
            rows = {r:dict(host="127.0.0.1",port=sock.getsockname()[1], user="fixture",
                           password="fixture-password") for r in ROLES}
            env.save(rows)
            self.assertFalse(env.clients)
            self.assertNotIn("fixture-password", env.profile.read_text())
            try:
                for row in rows.values():
                    row["password"] = ""
                self.assertTrue(all(env.connect(rows)["connected"].values()))
                for role in ROLES:
                    self.assertEqual(remote_call(env.bridge, role, "test", b"payload"), b"test:payload")
                with self.assertRaises(TimeoutError):
                    remote_call(env.bridge, "jump", "hold-open", timeout=.1)
                self.assertFalse((Path(tmp) / "hardware.json").exists())
                route = {"type":"assistant","content":[{"type":"text","text":json.dumps(
                    {"queue_role":"jump","root":"/srv/precision","server":"pt-expm1-npu"})}]}
                engine.client = mock_client()
                engine.client.url = "fixture"
                client = engine.client
                client.open_session.side_effect = ["config", "config2", "config3"]
                completed = [{"type":"user"}, route, {"type":"idle","outcome":"succeeded"}]
                client.session_context.return_value = completed
                client.permissions_for.return_value = [{"id":"config-request"}]
                env.configure()
                runtime.create.return_value = "smoke"
                with patch("rasbot.hardware.check_route", side_effect=ValueError("目标核验失败")) as probe:
                    env.tick()
                    self.assertEqual(probe.call_args.args[0]["root"], "/srv/precision")
                self.assertEqual(env.run["state"], "configuring")
                client.session_context.return_value = [
                    {"type":"user","text":env.run["repair_prompt"]}, route, {"type":"idle","outcome":"succeeded"}]
                client.permissions_for.return_value = []
                with patch("rasbot.hardware.check_route", side_effect=ValueError("目标核验失败")):
                    env.tick()
                self.assertEqual(env.run["state"], "failed")
                runtime.create.assert_not_called()
                client.session_context.return_value = completed
                client.permissions_for.return_value = [{"id":"config-request"}]
                env.configure()
                client.close_session.assert_any_call("config")
                with patch("rasbot.hardware.check_route"):
                    env.tick()
                self.assertEqual(env.run["state"], "configured")
                runtime.create.assert_not_called()
                with patch("rasbot.hardware.check_route", return_value="pt-expm1-npu"):
                    config = require_config(runtime.store)
                self.assertEqual(config["queue_role"], "jump")
                self.assertEqual(config["server"], "pt-expm1-npu")
                with patch("rasbot.environment.remote_call", return_value=b"ok") as execute:
                    Queue(config).read_remote("pwd")
                    self.assertEqual(execute.call_args.args[1:3], ("jump","cd /srv/precision && pwd"))
                env.start_smoke()
                self.assertEqual(env.run["state"], "smoke")
                with self.assertRaises(ValueError):
                    env.start_smoke()
                runtime.create.assert_called_once_with("precision", SMOKE, request_id=ANY)
                client.reply_permission.assert_called_with("config2", "config-request", "once")
                runtime.store.get.return_value = {"state":"engine_running", "result":{"engine_id":"opencode", "engine_url":"fixture","session_id":"smoke-session"}}
                client.permissions_for.return_value = [{"id":"smoke-request"}]
                env.tick()
                client.reply_permission.assert_called_with("smoke-session", "smoke-request", "once")
                runtime.store.get.return_value = {"state":"task_succeeded","result":{}}
                env.tick()
                self.assertEqual(env.run["state"], "failed")
                env.start_smoke()
                runtime.store.get.return_value = {"state":"task_succeeded","result":{
                    "delivery_status":"verified", "report_verdict":{"status":"fault"}}}
                env.tick()
                self.assertEqual(env.run["state"], "ready")
                client.session_context.return_value = [{"type":"idle"}]
                env.configure()
                with self.assertRaisesRegex(ValueError, "进行中"):
                    env.disconnect(user_requested=True)
                env.cancel_configuration()
                self.assertTrue(all(env.public()["connected"].values()))
                client.interrupt_session.assert_called_with("config3")
                env.tick()
                self.assertEqual(env.run["state"], "cancelled")
            finally:
                env.disconnect()
            self.assertFalse(env.bridge.exists())
            self.assertTrue(env.profile.exists())
            with self.assertRaises(ValueError):
                require_config(runtime.store)


class RouteCheckTests(unittest.TestCase):
    def test_target_mismatch_blocks_the_route(self):
        from rasbot.hardware import check_route
        config = dict(root="/repo", bridge="bridge", server="target", queue_role="jump")
        response = b'{"server":"target","npu":"boot-a","gpu":"boot-b"}'
        with patch.object(Queue, "execute", return_value=response), patch(
            "rasbot.environment.remote_call", side_effect=[b"boot-a", b"wrong-device"]
        ):
            with self.assertRaisesRegex(ValueError, "GPU"):
                check_route(config)

    def test_discovery_requires_unambiguous_verified_route(self):
        with tempfile.TemporaryDirectory() as tmp:
            runtime = SimpleNamespace(store=SimpleNamespace(root=Path(tmp)))
            env = Environment(runtime, None)
            env.nodes = {role: dict(host="127.0.0.1", port=22, user="fixture") for role in ROLES}
            env.clients = dict.fromkeys(ROLES)
            results = [dict(server="npu", proven=True), dict(server="local", proven=True)]
            with patch("rasbot.environment.remote_call", side_effect=[b'["/one"]', b'["/two"]', b'[]'] * 2), patch(
                "rasbot.hardware.check_route", side_effect=results + [results[0], dict(server="local", proven=False)]
            ):
                with self.assertRaisesRegex(ValueError, "多条"):
                    env.discover_route()
                self.assertFalse((env.root / "hardware.json").exists())
                self.assertEqual(env.discover_route()["root"], "/one")
                self.assertEqual(env.run["state"], "configured")
