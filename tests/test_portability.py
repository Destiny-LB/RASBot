import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
from contextlib import nullcontext
from rasbot.engines import antigravity, claude, codex, dsh
from rasbot.engines.opencode import executable
from rasbot.engines.codex import process_environment


class LauncherPathTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.addCleanup(os.chdir, Path.cwd())
        os.chdir(self.root)

    def test_explicit_relative_path_is_anchored_to_working_directory(self):
        binary = self.root / 'engine'
        binary.touch()
        binary.chmod(0o755)
        for variable, launcher in (
            ('RASBOT_ANTIGRAVITY_BIN', antigravity.executable),
            ('RASBOT_OPENCODE_BIN', executable),
            ('RASBOT_DSH_BIN', dsh.dsh_launcher),
        ):
            with self.subTest(variable=variable), patch.dict(os.environ, {variable: './engine'}):
                result = launcher()
                self.assertEqual(result, binary if variable == 'RASBOT_DSH_BIN' else [str(binary)])

    def test_native_commands_require_execute_permission(self):
        binary = self.root / 'engine'
        binary.touch()
        binary.chmod(0o644)
        # Windows has no POSIX execute bit. Simulate a denied access check there.
        denied = patch('os.access', return_value=False) if os.name == 'nt' else nullcontext()
        with denied:
            for variable, launcher in (
                ('RASBOT_ANTIGRAVITY_BIN', antigravity.executable),
                ('RASBOT_OPENCODE_BIN', executable),
                ('RASBOT_CODEX_ACP_BIN', codex.launcher),
            ):
                with self.subTest(variable=variable), patch.dict(os.environ, {variable: str(binary)}):
                    with self.assertRaises(ValueError):
                        launcher()
            with patch.dict(os.environ, {'RASBOT_DSH_BIN': str(binary)}):
                self.assertNotEqual(dsh.dsh_launcher(), binary)

    def test_node_can_launch_adapter_entry_without_execute_permission(self):
        entry = self.root / 'adapter.mjs'
        entry.touch()
        entry.chmod(0o644)
        with patch.dict(os.environ, {'RASBOT_CLAUDE_ACP_BIN': './adapter.mjs'}), \
                patch('shutil.which', return_value='node'):
            self.assertEqual(claude.launcher(), ['node', str(entry.resolve())])


@unittest.skipUnless(os.name == 'nt', 'Windows executable discovery')
class ExecutableDiscoveryTests(unittest.TestCase):
    def test_native_path_precedes_npm_fallback(self):
        with tempfile.TemporaryDirectory() as directory:
            binary=Path(directory)/'opencode.exe'
            binary.touch()
            with patch.dict(os.environ, {'RASBOT_OPENCODE_BIN':''}), patch('rasbot.engines.opencode.shutil.which', return_value=str(binary)):
                self.assertEqual(executable(),[str(binary)])

    def test_codex_proxy_is_scoped_to_child_and_explicit_settings_win(self):
        proxies = {'https':'http://localhost:3128'}
        with patch.dict(os.environ, {'NO_PROXY':'internal.example'}, clear=True), patch(
                'urllib.request.getproxies_registry', return_value=proxies) as registry:
            env = process_environment()
            self.assertEqual(env['HTTPS_PROXY'], proxies['https'])
            self.assertEqual(env['NO_PROXY'], 'internal.example')
            self.assertNotIn('HTTPS_PROXY', os.environ)
            os.environ['HTTPS_PROXY'] = 'http://explicit.example'
            self.assertEqual(process_environment()['HTTPS_PROXY'], 'http://explicit.example')
            registry.assert_called_once()


class PrecisionEntryPointTests(unittest.TestCase):
    def test_ssh_bridge_runs_as_script_outside_checkout(self):
        from rasbot.precision.hardware import ssh_command
        with tempfile.TemporaryDirectory() as workdir:
            result = subprocess.run([sys.executable, ssh_command.__file__, '--help'], cwd=workdir,
                                    capture_output=True, text=True, check=True)
            self.assertIn('--stdin', result.stdout)
