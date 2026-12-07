"""Release metadata integrity and explicit field-acceptance boundaries."""
import json
from pathlib import Path
import re
import tempfile
import unittest
from unittest.mock import patch

from scripts.generate_compliance_manifest import ROOT, generate_manifest, locked_packages, main, safe_path, source_tree_digest


class MockSource:
    """Perturb source bytes in memory; never modify the tracked file."""
    def __init__(self, path):
        self.path = path

    def is_file(self):
        return True

    def read_bytes(self):
        return self.path.read_bytes() + b'\n# simulated source edit\n'


class ComplianceManifestTests(unittest.TestCase):
    def setUp(self):
        self.manifest = generate_manifest()

    def test_generated_manifest_schema_and_current_metadata(self):
        path = ROOT / 'docs/p4/compliance-manifest.json'
        self.assertTrue(path.is_file())
        saved = json.loads(path.read_text(encoding='utf-8'))
        self.assertEqual(saved, self.manifest)
        self.assertEqual(saved['schema_version'], 1)
        self.assertEqual(set(saved), {'schema_version', 'workspace', 'rustdesk_p0', 'director',
                                     'director_runtime', 'sender_distribution_policy', 'verification_boundary'})
        for value in (saved['workspace']['plan_commit'], saved['workspace']['protocol_commit'],
                      saved['rustdesk_p0']['head_commit'], saved['rustdesk_p0']['hbb_common_commit']):
            self.assertRegex(value, r'^[0-9a-f]{40}$')
        self.assertTrue(saved['workspace']['branch'])
        self.assertTrue(saved['rustdesk_p0']['branch'])
        hashes = list(saved['workspace']['sha256'].values()) + list(saved['rustdesk_p0']['license_sha256'].values())
        hashes += [saved['director']['cargo_toml_sha256'], saved['director_runtime']['cargo_toml_sha256'],
                   saved['director_runtime']['cargo_lock_sha256']]
        self.assertTrue(saved['rustdesk_p0']['license_sha256'])
        for value in hashes:
            self.assertRegex(value, r'^[0-9a-f]{64}$')
        self.assertEqual(saved['rustdesk_p0']['modified_file_count'], len(saved['rustdesk_p0']['modified_files']))
        self.assertTrue(saved['director']['pure_std'])
        self.assertEqual(saved['director']['external_crate_count'], 0)

    def test_full_source_digests(self):
        for section in ('workspace', 'rustdesk_p0'):
            self.assertRegex(self.manifest[section]['source_tree_sha256'], r'^[0-9a-f]{64}$')
            self.assertGreater(self.manifest[section]['source_file_count'], 50)
        from scripts.generate_compliance_manifest import git
        self.assertEqual(self.manifest['rustdesk_p0']['dirty'],
                         bool(git('rustdesk-p0', 'status', '--porcelain')))

    def test_tracked_source_edits_fail_verification(self):
        import scripts.generate_compliance_manifest as module
        for relative in ('scripts/run_director_stack.py', 'director/src/lib.rs',
                         'static/js/modules/app-core.js', 'rustdesk-p0/src/lib.rs'):
            with self.subTest(path=relative):
                original = safe_path(relative)
                self.assertTrue(original.is_file())
                proxy = MockSource(original)
                def substituted(path):
                    resolved = safe_path(path)
                    return proxy if resolved == original else resolved
                with patch.object(module, 'safe_path', side_effect=substituted):
                    changed = generate_manifest()
                    section = 'rustdesk_p0' if relative.startswith('rustdesk-p0/') else 'workspace'
                    self.assertNotEqual(changed[section]['source_tree_sha256'],
                                        self.manifest[section]['source_tree_sha256'])
                    self.assertEqual(main(['--verify']), 1)

    def test_require_clean_gate(self):
        import scripts.generate_compliance_manifest as module
        real_git = module.git
        for status, expected in (('', 0), (' M scripts/run_director_stack.py', 1)):
            def fake_git(repo, *args):
                return status if args[:2] == ('status', '--porcelain') else real_git(repo, *args)
            with patch.object(module, 'git', side_effect=fake_git), tempfile.TemporaryDirectory(dir=ROOT) as temp:
                # Verify a fixture generated from this simulated Git state.
                output = Path(temp) / 'manifest.json'
                output.write_text(json.dumps(generate_manifest()), encoding='utf-8')
                self.assertEqual(main(['--output', str(output), '--verify', '--require-clean']), expected)

    def test_recursive_submodule_edits_change_both_digests(self):
        import scripts.generate_compliance_manifest as module
        self.assertEqual(module.list_nested_git_repos(),
                         ['.', 'rustdesk-p0', 'rustdesk-p0/libs/hbb_common'])
        original = safe_path('rustdesk-p0/libs/hbb_common/src/lib.rs')
        previous = self.manifest['rustdesk_p0']
        for edit in (b'first edit', b'second edit'):
            proxy = MockSource(original)
            proxy.read_bytes = lambda edit=edit: original.read_bytes() + edit
            def substituted(path):
                resolved = safe_path(path)
                return proxy if resolved == original else resolved
            with patch.object(module, 'safe_path', side_effect=substituted):
                changed = generate_manifest()['rustdesk_p0']
            for key in ('source_tree_sha256', 'hbb_common_source_tree_sha256'):
                self.assertNotEqual(changed[key], previous[key])
            self.assertEqual(changed['source_file_count'], previous['source_file_count'])
            previous = changed

    def test_missing_submodule_checkout_fails_closed(self):
        import scripts.generate_compliance_manifest as module
        missing = unittest.mock.Mock()
        missing.is_dir.return_value = False
        real_safe_path = module.safe_path
        def substituted(path):
            if path == 'rustdesk-p0/libs/hbb_common':
                return missing
            return real_safe_path(path)
        with patch.object(module, 'safe_path', side_effect=substituted):
            with self.assertRaises(ValueError):
                source_tree_digest('rustdesk-p0')
            with self.assertRaises(ValueError):
                module.list_nested_git_repos()

    def test_require_clean_checks_every_nested_repo(self):
        import scripts.generate_compliance_manifest as module
        real_git = module.git
        for dirty_repo in ('rustdesk-p0', 'rustdesk-p0/libs/hbb_common'):
            for status in (' M src/lib.rs', '?? untracked.txt'):
                with self.subTest(repo=dirty_repo, status=status):
                    def fake_git(repo, *args):
                        if args[:2] == ('status', '--porcelain'):
                            return status if repo == dirty_repo else ''
                        return real_git(repo, *args)
                    with patch.object(module, 'git', side_effect=fake_git):
                        self.assertEqual(main(['--verify', '--require-clean']), 1)

    def test_complete_lock_inventory(self):
        packages = self.manifest['director_runtime']['locked_crates']
        text = (ROOT / 'director-runtime/Cargo.lock').read_text(encoding='utf-8')
        expected = []
        for block in text.split('[[package]]')[1:]:
            expected.append((re.search(r'^name = "([^"]+)"', block, re.M)[1],
                             re.search(r'^version = "([^"]+)"', block, re.M)[1]))
        self.assertCountEqual([(p['name'], p['version']) for p in packages], expected)
        self.assertEqual(packages, locked_packages())
        self.assertIn('tokio', [p['name'] for p in packages if p['kind'] == 'external'])
        self.assertIn('hongwai-director-runtime', [p['name'] for p in packages if p['kind'] == 'workspace'])

    def test_license_and_honest_boundaries(self):
        rust = self.manifest['rustdesk_p0']
        self.assertEqual(rust['license'], 'AGPL-3.0')
        statement = rust['distribution_obligations']
        for phrase in ('dynamic loading of librustdesk.dll does NOT avoid', 'rustdesk-p0',
                       'libs/hbb_common', 'director-runtime', 'source', 'patches', 'build instructions'):
            self.assertIn(phrase, statement)
        policy = self.manifest['sender_distribution_policy']
        self.assertIn('unidirectional', policy['scope'])
        self.assertGreaterEqual(len(policy['excluded']), 6)
        self.assertIn('source offers', policy['notices_and_source_offer'])
        boundary = self.manifest['verification_boundary']
        self.assertEqual(boundary['field_status'], 'pending')
        self.assertGreaterEqual(len(boundary['software_verified']), 4)
        pending = ' '.join(boundary['pending_hardware_acceptance'])
        for phrase in ('3 physical TVs', 'Wireless Windows/macOS', '500-clip', 'serial IR', 'PowerPoint COM', '8-hour'):
            self.assertIn(phrase, pending)
        self.assertIn('not fresh test receipts', boundary['evidence_scope'])

    def test_verify_rejects_tampering_and_unsafe_output(self):
        with tempfile.TemporaryDirectory(dir=ROOT) as directory:
            output = str(Path(directory) / 'manifest.json')
            self.assertEqual(main(['--output', output]), 0)
            self.assertEqual(main(['--output', output, '--verify']), 0)
            Path(output).write_text('{}', encoding='utf-8')
            self.assertEqual(main(['--output', output, '--verify']), 1)
        # Rejected before writing or invoking git.
        with patch('scripts.generate_compliance_manifest.generate_manifest') as generate:
            self.assertEqual(main(['--output', '../outside-manifest.json']), 1)
            generate.assert_not_called()

    def test_runbook_all_seven_field_gates(self):
        path = ROOT / 'docs/p4/HARDWARE_ACCEPTANCE_RUNBOOK.md'
        self.assertTrue(path.is_file())
        text = path.read_text(encoding='utf-8-sig')
        gates = re.findall(r'^## ([1-7])\. (.+)$', text, re.M)
        self.assertEqual([n for n, _ in gates], list('1234567'))
        for phrase in ('前置安全检查', '1→2→4', '三台物理电视', 'PowerPoint COM', '500 片段', '串口红外', '8 小时'):
            self.assertIn(phrase, text)
        for section in re.split(r'^## [1-7]\. ', text, flags=re.M)[1:]:
            self.assertIn('Go', section)
            self.assertIn('No-Go', section)
            self.assertIn('回滚', section)
        for phrase in ('--source-dir', '--rollback', 'HONGWAI_P0_VIDEO', 'HONGWAI_P0_STREAM',
                       '/api/outputs/physical', 'device_path', 'PendingRebind', 'bridge_token',
                       'http://localhost:35891', 'field_gate_satisfied', 'corpus_kind', '0.005',
                       'non_target_switches', 'switch_latency_p95_ms', '不可逆提交点', 'Stop-Process', 'disarmed'):
            self.assertIn(phrase, text)


if __name__ == '__main__':
    unittest.main()
