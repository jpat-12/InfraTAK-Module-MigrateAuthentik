"""Dry-run checks and rollback command generation.

Standard library only (Flask isn't needed: these helpers are module-level).
Run: python3 -m unittest discover -s tests
"""

import os
import shlex
import shutil
import subprocess
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import migrate_authentik as m

GIB = 1024 * 1024  # in KB


def machine(label, info=None, reachable=True, error='', backup_dir='/root'):
    return {'label': label, 'reachable': reachable, 'error': error, 'info': info or {}, 'backup_dir': backup_dir}


def healthy_old(**over):
    info = {'IS_ROOT': 'yes', 'DOCKER': 'yes', 'COMPOSE': 'yes', 'AK_DIR': '/root/authentik',
            'AK_TAG_ENV': '2025.2.4', 'AK_RUNNING': 'postgresql redis server worker ',
            'BACKUP_DIR': 'exists', 'BACKUP_DIR_WRITABLE': 'yes', 'BACKUP_FREE_KB': str(20 * GIB),
            'DOCKER_FREE_KB': str(20 * GIB)}
    info.update(over)
    return machine('Old', info)


def healthy_new(**over):
    info = {'IS_ROOT': 'yes', 'DOCKER': 'yes', 'COMPOSE': 'yes', 'AK_DIR': '',
            'BACKUP_DIR': 'exists', 'BACKUP_DIR_WRITABLE': 'yes', 'BACKUP_FREE_KB': str(20 * GIB),
            'DOCKER_FREE_KB': str(20 * GIB)}
    info.update(over)
    return machine('New', info)


def levels(report):
    return [level for level, _ in report]


def messages(report, level):
    return [msg for lvl, msg in report if lvl == level]


class DryRunProbe(unittest.TestCase):
    def test_backup_dir_is_quoted(self):
        cmd = m._dry_run_probe_command("/root/a b'; touch /tmp/x; '")
        script = shlex.split(cmd)[2]
        self.assertEqual(shlex.split(cmd)[:2], ['sh', '-c'])
        self.assertIn(shlex.quote("/root/a b'; touch /tmp/x; '"), script)

    def test_probe_is_one_line_and_parses(self):
        cmd = m._dry_run_probe_command('/root')
        self.assertNotIn('\n', cmd)
        if shutil.which('sh'):
            r = subprocess.run(['sh', '-n', '-c', shlex.split(cmd)[2]], capture_output=True, text=True)
            self.assertEqual(r.returncode, 0, r.stderr)

    def test_probe_changes_nothing_and_reports(self):
        if not shutil.which('sh'):
            self.skipTest('no sh')
        with tempfile.TemporaryDirectory() as d:
            before = sorted(os.listdir(d))
            r = subprocess.run(m._dry_run_probe_command(d), shell=True, capture_output=True, text=True,
                               env=dict(os.environ, HOME=d))
            self.assertEqual(sorted(os.listdir(d)), before)
        info = m._parse_probe_output(r.stdout)
        self.assertIn(info['DOCKER'], ('yes', 'no'))
        self.assertEqual(info['BACKUP_DIR'], 'exists')
        self.assertTrue(info['BACKUP_FREE_KB'].isdigit())

    def test_parse_ignores_noise(self):
        info = m._parse_probe_output('Welcome banner\nDOCKER=yes\nAK_DIR=/root/authentik\nnot a=pair\nDOCKER=no\n')
        self.assertEqual(info, {'DOCKER': 'yes', 'AK_DIR': '/root/authentik'})


class AuthentikVersion(unittest.TestCase):
    def test_sources(self):
        self.assertEqual(m._authentik_version({'AK_TAG_ENV': '"2025.2.4"'}), '2025.2.4')
        self.assertEqual(m._authentik_version(
            {'AK_IMAGE_LINE': '    image: ${AUTHENTIK_IMAGE:-ghcr.io/goauthentik/server}:${AUTHENTIK_TAG:-2024.12.3}'}),
            '2024.12.3')
        self.assertEqual(m._authentik_version({'AK_IMAGE_LINE': 'image: ghcr.io/goauthentik/server:2025.4.1'}),
                         '2025.4.1')
        self.assertEqual(m._authentik_version({}), '')


class DryRunReport(unittest.TestCase):
    def test_healthy_machines_pass(self):
        report = m._evaluate_dry_run(healthy_old(), healthy_new())
        self.assertNotIn('fail', levels(report))
        self.assertTrue(any('2025.2.4' in msg for msg in messages(report, 'ok')))

    def test_unreachable_new_machine_fails(self):
        report = m._evaluate_dry_run(healthy_old(), machine('New', reachable=False, error='timed out'))
        self.assertIn('New: not reachable — timed out', messages(report, 'fail'))

    def test_old_machine_problems(self):
        report = m._evaluate_dry_run(healthy_old(AK_RUNNING='redis', BACKUP_FREE_KB=str(GIB // 4)), healthy_new())
        fails = ' '.join(messages(report, 'fail'))
        self.assertIn('postgresql', fails)
        self.assertIn('free in /root', fails)

    def test_no_authentik_on_old_machine_fails(self):
        report = m._evaluate_dry_run(healthy_old(AK_DIR=''), healthy_new())
        self.assertTrue(any('no Authentik install' in msg for msg in messages(report, 'fail')))

    def test_missing_docker_on_new_machine_is_a_warning(self):
        report = m._evaluate_dry_run(healthy_old(), healthy_new(DOCKER='no', COMPOSE=''))
        self.assertNotIn('fail', levels(report))
        self.assertTrue(any('restore step installs it' in msg for msg in messages(report, 'warn')))

    def test_docker_without_compose_fails(self):
        report = m._evaluate_dry_run(healthy_old(), healthy_new(COMPOSE='no'))
        self.assertTrue(any('compose plugin is missing' in msg for msg in messages(report, 'fail')))

    def test_existing_install_with_other_version_warns(self):
        report = m._evaluate_dry_run(healthy_old(), healthy_new(AK_DIR='/root/authentik', AK_TAG_ENV='2024.8.0'))
        warns = ' '.join(messages(report, 'warn'))
        self.assertIn('already installed', warns)
        self.assertIn('Versions differ', warns)

    def test_backup_dir_and_space_checks(self):
        report = m._evaluate_dry_run(healthy_old(), healthy_new(BACKUP_DIR='missing', DOCKER_FREE_KB=str(GIB)))
        fails = ' '.join(messages(report, 'fail'))
        self.assertIn("backup folder /root doesn't exist", fails)
        self.assertIn('free for Docker data', fails)

    def test_not_root_fails(self):
        report = m._evaluate_dry_run(healthy_old(), healthy_new(IS_ROOT='no'))
        self.assertTrue(any('not running as root' in msg for msg in messages(report, 'fail')))


class Rollback(unittest.TestCase):
    SCRIPT = '/opt/infra-TAK/scripts/authentik-migrate/authentik-repoint-caddy.sh'

    def test_snapshot_of_local_deployment(self):
        self.assertEqual(m._deployment_snapshot({'target_mode': 'local'}), {'target_mode': 'local'})
        self.assertEqual(m._deployment_snapshot({}), {'target_mode': 'local'})
        self.assertEqual(m._deployment_snapshot({'target_mode': 'remote', 'remote': {'host': ''}}),
                         {'target_mode': 'local'})

    def test_snapshot_of_remote_deployment_drops_the_password(self):
        snap = m._deployment_snapshot({'target_mode': 'remote', 'remote': {
            'host': '10.0.0.5', 'ssh_user': 'root', 'ssh_port': 22, 'auth_method': 'password',
            'ssh_password': 'secret', 'ssh_key_path': ''}})
        self.assertEqual(snap['target_mode'], 'remote')
        self.assertEqual(snap['remote']['host'], '10.0.0.5')
        self.assertNotIn('ssh_password', snap['remote'])

    def test_rollback_defaults_to_local_authentik(self):
        self.assertEqual(m._rollback_target({})[0], '127.0.0.1')
        self.assertEqual(m._rollback_target({'previous_deployment': None})[0], '127.0.0.1')
        self.assertEqual(m._rollback_target({'previous_deployment': {'target_mode': 'local'}})[0], '127.0.0.1')

    def test_rollback_to_remote_old_machine(self):
        state = {'previous_deployment': {'target_mode': 'remote', 'remote': {'host': '10.0.0.5'}}}
        self.assertEqual(m._rollback_target(state)[0], '10.0.0.5')
        state = {'previous_deployment': {'target_mode': 'remote', 'remote': {'host': 'old-auth.lan'}}}
        self.assertIsNone(m._rollback_target(state)[0])

    def test_local_rollback_command(self):
        cmd = m._repoint_command(self.SCRIPT, '127.0.0.1')
        self.assertEqual(shlex.split(cmd), ['bash', self.SCRIPT, '127.0.0.1'])

    def test_remote_rollback_command_carries_the_opt_in(self):
        cmd = m._repoint_command(self.SCRIPT, '10.0.0.5', allow_plain_http=True)
        self.assertEqual(shlex.split(cmd), ['bash', self.SCRIPT, '10.0.0.5', '--allow-plain-http'])

    def test_command_quotes_odd_paths(self):
        cmd = m._repoint_command('/opt/my tak/repoint.sh', '127.0.0.1')
        self.assertEqual(shlex.split(cmd)[1], '/opt/my tak/repoint.sh')

    def test_remote_rollback_still_needs_the_transport_opt_in(self):
        self.assertIsNotNone(m._plain_http_problem('10.0.0.5', False))
        self.assertIsNone(m._plain_http_problem('10.0.0.5', True))
        self.assertIsNone(m._plain_http_problem('127.0.0.1', False))


if __name__ == '__main__':
    unittest.main()
