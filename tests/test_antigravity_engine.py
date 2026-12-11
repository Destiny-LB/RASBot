import os
import tempfile
import unittest
from contextlib import nullcontext
from pathlib import Path
from unittest.mock import patch

from rasbot.engines import antigravity


class AntigravityEngineTests(unittest.TestCase):
    def test_starts_acp_from_first_usable_installation(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            exe_name = 'agy.exe' if os.name == 'nt' else 'agy'
            first = root / '.gemini/bin' / exe_name
            second = root / '.gemini/antigravity-cli/bin' / exe_name
            for path, mode in ((first, 0o644), (second, 0o755)):
                path.parent.mkdir(parents=True)
                path.touch()
                path.chmod(mode)
            client = antigravity.AntigravityClient(root)
            access = patch('os.access', side_effect=lambda path, mode: path != first) if os.name == 'nt' else nullcontext()
            with access, patch.dict(os.environ, {'RASBOT_ANTIGRAVITY_BIN': '', 'LOCALAPPDATA': str(root)}), \
                 patch('shutil.which', return_value=None), \
                 patch.object(Path, 'home', return_value=root), \
                 patch.object(antigravity, 'Transport') as transport:
                client.start_transport()
                transport.assert_called_once_with([str(second), 'acp'], client.notification)
                second.unlink()
                self.assertIsNone(antigravity.executable())


if __name__ == '__main__':
    unittest.main()
