"""Checks on values that end up in shell commands or SSH arguments.

Standard library only (Flask isn't needed: these helpers are module-level).
Run: python3 -m unittest discover -s tests
"""

import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import migrate_authentik as m


class BackupPath(unittest.TestCase):
    def test_accepts_the_name_the_script_makes(self):
        out = "...\n✓ Backup complete: /root/authentik-backup-20261216-101500.tar.gz (12M)\n"
        self.assertEqual(m._backup_path_from_output(out, "/root"),
                         "/root/authentik-backup-20261216-101500.tar.gz")

    def test_refuses_anything_else(self):
        bad = [
            "Backup complete: /root/$(touch${IFS}x).tar.gz",
            "Backup complete: /root/authentik-backup-20261216-101500.tar.gz;id",
            "Backup complete: /root/`id`authentik-backup-20261216-101500.tar.gz",
            "Backup complete: /tmp/authentik-backup-20261216-101500.tar.gz",
            "Backup complete: /root/../etc/authentik-backup-20261216-101500.tar.gz",
            "Backup complete: /root/x.tar.gz",
            "no marker here",
        ]
        for out in bad:
            self.assertIsNone(m._backup_path_from_output(out, "/root"), out)


class SshTarget(unittest.TestCase):
    def test_good_targets(self):
        for cfg in ({"host": "10.0.0.5"}, {"host": "auth.example.internal", "ssh_user": "admin", "ssh_port": 2222}):
            self.assertIsNone(m._ssh_target_error(cfg, "x"), cfg)

    def test_bad_targets(self):
        for cfg in ({"host": "-oProxyCommand=id"}, {"host": "a b"}, {"host": "h;id"},
                    {"host": "10.0.0.5", "ssh_user": "-oProxyCommand=id"},
                    {"host": "10.0.0.5", "ssh_port": 70000}, {"host": "10.0.0.5", "ssh_port": "x"}):
            self.assertIsNotNone(m._ssh_target_error(cfg, "x"), cfg)


class SshFields(unittest.TestCase):
    def test_key_auth_drops_a_saved_password(self):
        fields, _ = m._clean_ssh_fields({"auth_method": "ssh_key"}, {"ssh_password": "old-secret"})
        self.assertEqual(fields["ssh_password"], "")

    def test_password_auth_keeps_a_saved_password_when_blank(self):
        fields, kept = m._clean_ssh_fields({"auth_method": "password"}, {"ssh_password": "old-secret"})
        self.assertEqual(fields["ssh_password"], "old-secret")
        self.assertTrue(kept)

    def test_unknown_auth_method_means_key(self):
        fields, _ = m._clean_ssh_fields({"auth_method": "telnet", "ssh_password": "p"}, {})
        self.assertEqual(fields["auth_method"], "ssh_key")
        self.assertEqual(fields["ssh_password"], "")


class PlainHttp(unittest.TestCase):
    def test_loopback_is_fine(self):
        self.assertIsNone(m._plain_http_problem("127.0.0.1", False))

    def test_private_needs_explicit_opt_in(self):
        for ip in ("10.1.2.3", "192.168.1.20", "172.30.31.11", "100.64.1.2"):
            self.assertIsNotNone(m._plain_http_problem(ip, False), ip)
            self.assertIsNone(m._plain_http_problem(ip, True), ip)

    def test_public_is_refused_even_with_opt_in(self):
        self.assertIsNotNone(m._plain_http_problem("8.8.8.8", True))


class Redaction(unittest.TestCase):
    def test_saved_passwords_are_masked_in_logs(self):
        m._remember_secret("hunter2-long")
        m.MIGRATE_LOG.clear()
        m._mlog("sshpass failed for hunter2-long")
        self.assertNotIn("hunter2-long", m.MIGRATE_LOG[-1])
        self.assertIn("********", m.MIGRATE_LOG[-1])


if __name__ == "__main__":
    unittest.main()
