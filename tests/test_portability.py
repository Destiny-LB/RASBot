import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
from rasbot.engines.opencode import executable
from rasbot.engines.codex import process_environment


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
