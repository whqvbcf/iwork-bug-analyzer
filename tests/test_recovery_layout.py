"""Recovery cache belongs to the evidence root, with upgrade-safe legacy import."""
import json
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest.mock import patch

from iwork_collector import service as service_module
from iwork_collector.archives import process_file
from iwork_collector.service import Service
from iwork_collector.storage import Workspace, atomic_json, sha256_file


class RecoveryLayoutTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.base = Path(self.temp.name)
        self.root = self.base / 'work'
        self.downloads = self.base / 'Downloads'
        self.downloads.mkdir()

    def service(self):
        svc = Service(self.root, downloads_root=self.downloads, auto_wake=False)
        self.addCleanup(svc.close)
        return svc

    def build_cache(self, bug_id='123456'):
        cache = Workspace(self.base / 'cache')
        folder = cache.bug_dir(bug_id)
        original = self.base / 'logs.zip'
        with zipfile.ZipFile(original, 'w') as archive:
            archive.writestr('device/system.log', 'verified log data')
        digest = sha256_file(original)
        result = process_file(cache, folder, original, 'logs.zip', 'cached')
        manifest = folder / '.iwork/manifest.json'
        atomic_json(manifest, dict(result, bug_id=bug_id))
        entry = {'bug_id': bug_id, 'archive_name': 'logs.zip', 'archive_sha256': digest,
                 'folder': str(folder), 'tree': 'logs', 'manifest_sha256': sha256_file(manifest)}
        return original, digest, folder, entry

    def test_default_catalog_lives_in_evidence_root(self):
        svc = self.service()
        self.assertEqual(svc.recovery_catalog, self.root / '.iwork/recovery/catalog.json')

    def test_explicit_config_override_is_honored(self):
        atomic_json(self.root / '.iwork/config.json', {'recovery_catalog': str(self.base / 'custom.json')})
        svc = self.service()
        self.assertEqual(svc.recovery_catalog, self.base / 'custom.json')

    def test_legacy_source_checkout_catalog_is_imported_and_preserved(self):
        original, digest, folder, entry = self.build_cache()
        legacy = self.base / 'legacy-recovery-cache.json'
        atomic_json(legacy, {'schema_version': 1, 'entries': [entry]})
        with patch.object(service_module, 'LEGACY_RECOVERY_CATALOG', legacy):
            svc = self.service()
            self.assertEqual(svc.recovery_catalog, self.root / '.iwork/recovery/catalog.json')
            imported = json.loads(svc.recovery_catalog.read_text())
            self.assertEqual(imported['entries'], [entry])
            self.assertTrue(legacy.exists())
            captured = svc.capture({'bug_id': '123456', 'title': 'confirmed',
                'coverage': {'complete': True, 'gaps': []},
                'attachments': [{'name': 'logs.zip', 'local_path': str(original), 'transport': 'local'}]}, trusted=True)
            with patch('iwork_collector.service.process_file', side_effect=AssertionError('must reuse')):
                result = svc.run(captured['job_id'])
            self.assertEqual(result['status'], 'ready')
            target = Path(result['folder']) / 'attachments/logs/device/system.log'
            self.assertEqual(target.stat().st_ino, (folder / 'logs/device/system.log').stat().st_ino)

    def test_existing_new_catalog_is_not_overwritten_by_legacy(self):
        _, _, _, entry = self.build_cache()
        legacy = self.base / 'legacy-recovery-cache.json'
        atomic_json(legacy, {'schema_version': 1, 'entries': [entry]})
        new = self.root / '.iwork/recovery/catalog.json'
        atomic_json(new, {'schema_version': 1, 'entries': []})
        with patch.object(service_module, 'LEGACY_RECOVERY_CATALOG', legacy):
            svc = self.service()
            self.assertEqual(json.loads(new.read_text())['entries'], [])
            self.assertTrue(legacy.exists())

    def test_invalid_legacy_catalog_is_not_imported(self):
        legacy = self.base / 'legacy-recovery-cache.json'
        atomic_json(legacy, {'schema_version': 9, 'entries': 'broken'})
        with patch.object(service_module, 'LEGACY_RECOVERY_CATALOG', legacy):
            svc = self.service()
            self.assertFalse(svc.recovery_catalog.exists())

    def test_ping_reports_staging_recovery_location_and_free_space(self):
        svc = self.service()
        info = svc.dispatch('ping', {})
        self.assertEqual(info['workspace_root'], str(self.root))
        self.assertEqual(info['staging_root'], str(self.root / '.iwork/staging'))
        self.assertEqual(info['recovery_catalog'], str(self.root / '.iwork/recovery/catalog.json'))
        self.assertIsInstance(info['disk_free'], int)
        self.assertGreater(info['disk_free'], 0)


if __name__ == '__main__':
    unittest.main()
