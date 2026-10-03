"""Public setup and installation must remain offline and consumer owned."""
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

BASE = Path(__file__).resolve().parents[1]
ROOT = BASE.parents[1]
sys.path.insert(0, str(BASE / 'scripts'))
from setup import check, acknowledge, require_setup
from transport import Failure, summary

THREAD = '00000000-0000-7000-8000-000000000001'

class PublicTests(unittest.TestCase):
    def test_setup_presence_and_acknowledgment_never_return_key(self):
        with tempfile.TemporaryDirectory() as directory:
            marker = Path(directory) / 'consent.json'
            with patch('setup.consent_path', return_value=marker), patch.dict(os.environ, {'OPENAI_API_KEY': 'sk-synthetic-consumer-fixture'}):
                self.assertFalse(check()['ready'])
                with self.assertRaises(Failure): require_setup()
                result = acknowledge()
                self.assertTrue(result['ready'])
                self.assertFalse(result['network_used'])
                self.assertNotIn('sk-synthetic', json.dumps(result) + marker.read_text())
                require_setup()
                with patch.dict(os.environ, {'OPENAI_API_KEY': ''}):
                    self.assertFalse(check()['ready'])
                    with self.assertRaises(Failure): acknowledge()

    def test_installer_dry_run_and_refuses_overwrite(self):
        with tempfile.TemporaryDirectory() as directory:
            destination = Path(directory) / 'skills/ultrafast'
            args = [sys.executable, str(ROOT / 'install.py'), '--dest', str(destination)]
            result = subprocess.run(args + ['--dry-run'], capture_output=True, text=True)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertFalse((Path(directory) / 'skills').exists())
            result = subprocess.run(args, capture_output=True, text=True)
            self.assertEqual(result.returncode, 0, result.stderr)
            installed = Path(directory) / 'skills/ultrafast'
            self.assertTrue((installed / 'scripts/ultrafast.py').exists())
            self.assertFalse((installed / 'scripts/escalation.py').exists())
            result = subprocess.run(args, capture_output=True, text=True)
            self.assertNotEqual(result.returncode, 0)
            self.assertIn('Refusing to overwrite', result.stderr)

    def test_cli_status_supports_unicode_without_setup(self):
        with tempfile.TemporaryDirectory() as directory:
            base = Path(directory); state = base / 'ultrafast-runs'; state.mkdir()
            payload = {'status': 'completed', 'root': str(base), 'report': 'Verified → Ελληνικά',
                       'turns': 0, 'receipts': [], 'pending': [], 'error': ''}
            (state / f'coding-{THREAD}.json').write_text(json.dumps(payload), encoding='utf-8')
            env = {k: v for k, v in os.environ.items() if not any(x in k.upper() for x in ('KEY', 'TOKEN', 'SECRET', 'PASSWORD'))}
            env.update(CODEX_HOME=str(base), PYTHONIOENCODING='cp1252')
            result = subprocess.run([sys.executable, str(BASE / 'scripts/ultrafast.py'),
                                     'coding-status', '--run-id', THREAD],
                                    capture_output=True, text=True, encoding='ascii', env=env)
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            self.assertEqual(json.loads(result.stdout)['report'], payload['report'])

    def test_unknown_receipts_never_fabricate_usage(self):
        result = summary([{'outcome': 'unknown', 'latency_seconds': 1.2}])
        self.assertIsNone(result['input_tokens'])
        self.assertFalse(result['complete_usage'])
        self.assertFalse(result['tier_verified_on_all_calls'])

    def test_paid_cli_fails_before_network_when_setup_missing(self):
        env = dict(os.environ, OPENAI_API_KEY='')
        result = subprocess.run([sys.executable, str(BASE / 'scripts/ultrafast.py'),
                                 'coding-start', '--run-id', THREAD, '--explicit', '--task-file', 'missing-task.json'],
                                 env=env, capture_output=True, text=True)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('Own-key setup required', json.loads(result.stdout)['error'])
        self.assertNotIn('Network access', result.stdout + result.stderr)

    def test_cli_setup_check_is_offline_and_never_prints_key(self):
        env = dict(os.environ, OPENAI_API_KEY='sk-synthetic-consumer-fixture')
        result = subprocess.run([sys.executable, str(BASE / 'scripts/ultrafast.py'), 'setup-check'],
                                 env=env, capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        data = json.loads(result.stdout)
        self.assertTrue(data['key_present'])
        self.assertFalse(data['network_used'])
        self.assertNotIn('sk-synthetic', result.stdout + result.stderr)

if __name__ == '__main__': unittest.main()
