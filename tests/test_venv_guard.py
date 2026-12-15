import os
import shutil
import subprocess
import sys
import tempfile
import unittest
import venv
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]


class VenvGuardTests(unittest.TestCase):
    def setUp(self):
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.cwd = Path(scratch.name)
        self.app = self.cwd / 'test checkout'
        (self.app / 'bin').mkdir(parents=True)
        for name in ('setup-venv', 'lablord'):
            shutil.copy2(ROOT / 'bin' / name, self.app / 'bin')
        self.env = self.app / '.venv'
        self.python = self.env / 'bin/python'

    def run_script(self, *args):
        return subprocess.run(args, cwd=self.cwd, capture_output=True, text=True, timeout=5,
                              env={'PATH': os.defpath, 'PYTHON': sys.executable,
                                   'OTHER': sys.executable, 'BASE': str(Path(sys.executable).resolve())})

    def damaged(self, config):
        self.python.parent.mkdir(parents=True)
        if config:
            (self.env / 'pyvenv.cfg').write_text('home = /wrong\n')
        # Never forward a pip invocation, even when testing the broken setup script.
        self.python.write_text(
            '#!/bin/sh\n'
            'for arg do if [ "$arg" = pip ]; then touch pip-called; exit 99; fi; done\n'
            'echo attempt >> attempts\n'
            '[ "$(wc -l < attempts)" -le 2 ] || exit 98\n'
            + ('exec "$OTHER" "$@"\n' if config else 'exec "$BASE" "$@"\n'))
        self.python.chmod(0o755)

    def check_setup(self, config):
        self.damaged(config)
        result = self.run_script('sh', self.app / 'bin/setup-venv', '--dev')
        self.assertFalse((self.cwd / 'pip-called').exists())
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertIn('setup-venv', result.stderr)

    def test_setup_rejects_base_python(self):
        self.check_setup(False)

    def test_setup_rejects_another_venv_despite_config(self):
        self.check_setup(True)

    def check_launcher(self, config):
        self.damaged(config)
        result = self.run_script(sys.executable, '-I', self.app / 'bin/lablord')
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertIn('setup-venv', result.stderr)
        attempts = self.cwd / 'attempts'
        if attempts.exists():
            self.assertEqual(attempts.read_text(), 'attempt\n')

    def test_launcher_missing_config(self):
        self.check_launcher(False)

    def test_launcher_wrong_interpreter_despite_config(self):
        self.check_launcher(True)

    def test_symlink_and_direct_venv_launch(self):
        venv.EnvBuilder(with_pip=False, symlinks=True).create(self.env)
        link = self.cwd / 'lablord'
        link.symlink_to(self.app / 'bin/lablord')
        (self.app / 'config.py').write_text('DATA_DIR = None\n')
        package = self.app / 'src/lablord'
        package.mkdir(parents=True)
        (package / '__init__.py').touch()
        (package / 'cli.py').write_text(
            'import sys\ndef main(**kwargs): print(sys.flags.isolated, sys.argv[1])\n')
        launcher = self.app / 'bin/lablord'
        for command in ([link], [self.python, launcher], [sys.executable, '-I', link],
                        [self.python, '-I', launcher]):
            with self.subTest(command=command):
                result = self.run_script(*command, 'serve')
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(result.stdout.strip(), '1 serve' if '-I' in command else '0 serve')
