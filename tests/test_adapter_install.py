from contextlib import ExitStack
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
import subprocess

from rasbot.engines import adapter_launcher as adapters
from rasbot.engines.claude import launcher as claude
from rasbot.engines.codex import launcher as codex


class AdapterInstallTests(unittest.TestCase):
    def setUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        temp = stack.enter_context(tempfile.TemporaryDirectory())
        self.root = Path(temp) / 'adapters'
        stack.enter_context(patch.object(adapters, 'adapter_root', return_value=self.root))
        stack.enter_context(patch.dict(adapters.os.environ, {'RASBOT_CLAUDE_ACP_BIN':'', 'RASBOT_CODEX_ACP_BIN':''}))
        stack.enter_context(patch.object(adapters.shutil, 'which', side_effect=lambda name:
                                {'node':'node','npm.cmd':'npm.cmd','npm':'npm'}.get(name)))
        self.cli = stack.enter_context(patch.object(adapters, 'cli_installed', return_value=True))
        self.run = stack.enter_context(patch.object(adapters.subprocess, 'run', side_effect=self.fake_npm))

    def fake_npm(self, args, **kwargs):
        if 'install' in args:
            package = args[-1].rsplit('@', 1)[0]
            entry = kwargs['cwd'] / 'node_modules' / package / 'dist/index.js'
            entry.parent.mkdir(parents=True)
            entry.touch()
        return subprocess.CompletedProcess(args,0)

    def test_install_and_reuse_independent_pinned_packages(self):
        first = claude()
        second = codex()
        for entry in (first, second):
            self.assertTrue(Path(entry[1]).is_file())
        self.assertNotEqual(first, second)
        self.assertEqual(first, claude())
        self.assertEqual(second, codex())
        installs = [call.args[0][-1] for call in self.run.call_args_list if 'install' in call.args[0]]
        self.assertEqual(installs, ['@agentclientprotocol/claude-agent-acp@0.113.0',
                                    '@agentclientprotocol/codex-acp@2.12.1'])

    def test_missing_cli_and_invalid_explicit_path_do_not_install(self):
        self.cli.return_value = False
        with self.assertRaises(ValueError):
            claude()
        self.cli.return_value = True
        with patch.dict(adapters.os.environ, {'RASBOT_CLAUDE_ACP_BIN':str(self.root/'missing')}):
            with self.assertRaises(ValueError):
                claude()
        self.run.assert_not_called()

    def test_failed_install_can_be_retried(self):
        def fail_install(args, **kwargs):
            result = self.fake_npm(args, **kwargs)
            if 'install' in args:
                raise subprocess.CalledProcessError(1, args)
            return result
        self.run.side_effect = fail_install
        with self.assertLogs(adapters.logger, level='WARNING'), self.assertRaises(ValueError):
            codex()
        self.assertEqual(list(self.root.iterdir()), [])
        self.run.side_effect = self.fake_npm
        self.assertTrue(Path(codex()[1]).is_file())
