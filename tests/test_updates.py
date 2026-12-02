from pathlib import Path
import hashlib
import importlib
import json
import sys
import tempfile
import unittest
from unittest.mock import patch
import zipfile

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / '程序'))
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
updates = importlib.import_module('版本更新')
config = importlib.import_module('本地配置')


class UpdateTests(unittest.TestCase):
    def test_browser_version_assembly_is_present(self):
        builder = importlib.import_module('打包Windows')
        import xml.etree.ElementTree as ET
        with tempfile.TemporaryDirectory() as folder:
            browser = Path(folder)
            (browser / 'chrome_elf.dll').write_bytes(b'dll')
            builder.complete_browser_assembly(browser)
            manifest = ET.parse(browser / '155.0.8059.31.manifest')
            ns = {'a':'urn:schemas-microsoft-com:asm.v1'}
            identity = manifest.find('a:assemblyIdentity', ns)
            self.assertEqual(identity.get('name'), '155.0.8059.31')
            self.assertEqual(identity.get('version'), '155.0.8059.31')
            for file in manifest.findall('a:file', ns):
                self.assertTrue((browser / file.get('name')).is_file())
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name) / 'installed'
        self.root.mkdir()
        self.current = {'repository':'Bow9Chaoqun/facebook-workbench','version':'2026.12.02.1','package_asset':'facebook-workbench-windows-x64.zip','checksums_asset':'SHA256SUMS.txt'}
        (self.root / 'release.json').write_text(json.dumps(self.current))
    def tearDown(self):
        self.temp.cleanup()
    def payload(self, extra=None):
        files = {'release.json':json.dumps({**self.current,'version':'2026.12.02.2'}).encode(),
                 'FacebookWorkbench.exe':b'new-launcher','runtime/python/python.exe':b'new-runtime','程序/网页控制台.py':b'new-code'}
        files.update(extra or {})
        manifest = {'version':'2026.12.02.2','files':{name:hashlib.sha256(value).hexdigest() for name,value in files.items()}}
        files['package-manifest.json'] = json.dumps(manifest).encode()
        archive = Path(self.temp.name) / 'update.zip'
        with zipfile.ZipFile(archive,'w') as package:
            for name,value in files.items():package.writestr('FacebookWorkbench/'+name,value)
        return archive
    def test_numeric_version_comparison(self):
        self.assertGreater(updates.version_tuple('v2026.12.10.1'),updates.version_tuple('2026.12.2.9'))
        with self.assertRaises(updates.UpdateError):updates.version_tuple('../latest')
    def test_only_trusted_repo_downloads(self):
        release={'assets':[{'name':'app.zip','browser_download_url':'https://evil.invalid/app.zip'}]}
        with self.assertRaises(updates.UpdateError):updates.asset_url(release,'app.zip',self.current['repository'])
    def test_traversal_and_user_paths_rejected(self):
        for value in ('../账号.txt','C:/data','runtime/../config','配置资料/邮箱服务.json','程序/a:stream','runtime/CON','程序/a.','runtime\\a'):
            with self.subTest(value=value), self.assertRaises(updates.UpdateError):updates.allowed_path(value)
    def test_extracts_and_verifies_manifest(self):
        target=self.root/'.updates/stage/app'
        result=updates.unpack_checked(self.payload(),target,self.current)
        self.assertEqual(result['version'],'2026.12.02.2')
    def test_private_payload_rejected(self):
        with self.assertRaises(updates.UpdateError):updates.unpack_checked(self.payload({'配置资料/邮箱服务.json':b'private'}),self.root/'.updates/stage/app',self.current)
    def test_symlink_rejected(self):
        archive=self.payload()
        with zipfile.ZipFile(archive,'a') as package:
            link=zipfile.ZipInfo('FacebookWorkbench/程序/link')
            link.external_attr=0o120777<<16
            package.writestr(link,'../../配置资料')
        with self.assertRaises(updates.UpdateError):updates.unpack_checked(archive,self.root/'.updates/stage/app',self.current)
    def test_update_preserves_all_business_data(self):
        protected={'配置资料/邮箱服务.json':b'password','运行记录/处理记录.jsonl':b'ledger','批量账号.xlsx':b'accounts','成功账号.txt':b'results','mail-otp-hub/data/session.enc':b'cookies'}
        for name,value in protected.items():
            p=self.root/name;p.parent.mkdir(parents=True,exist_ok=True);p.write_bytes(value)
        (self.root/'程序').mkdir();(self.root/'程序/网页控制台.py').write_bytes(b'old-code')
        stage=self.root/'.updates/stage/app'
        updates.unpack_checked(self.payload(),stage,self.current)
        backup=updates.apply_staged(self.root,stage)
        self.assertEqual((self.root/'程序/网页控制台.py').read_bytes(),b'new-code')
        self.assertEqual((backup/'程序/网页控制台.py').read_bytes(),b'old-code')
        for name,value in protected.items():self.assertEqual((self.root/name).read_bytes(),value)
    def test_apply_rolls_back_on_failure(self):
        (self.root/'FacebookWorkbench.exe').write_bytes(b'old-launcher')
        stage=self.root/'.updates/stage/app'
        updates.unpack_checked(self.payload(),stage,self.current)
        original=updates.os.replace
        def fail(source,target):
            if Path(source).resolve()==(stage/'release.json').resolve():raise OSError('simulated locked file')
            return original(source,target)
        with patch.object(updates.os,'replace',side_effect=fail):
            with self.assertRaises(OSError):updates.apply_staged(self.root,stage)
        self.assertEqual((self.root/'FacebookWorkbench.exe').read_bytes(),b'old-launcher')
        self.assertEqual(json.loads((self.root/'release.json').read_text())['version'],self.current['version'])
    def test_tampered_stage_rejected(self):
        stage=self.root/'.updates/stage/app'
        updates.unpack_checked(self.payload(),stage,self.current)
        (stage/'程序/网页控制台.py').write_bytes(b'tampered')
        with self.assertRaises(updates.UpdateError):updates.apply_staged(self.root,stage)
    def test_mailbox_password_kept_in_local_file(self):
        path=self.root/'配置资料/邮箱服务.json'
        with patch.object(config,'SETTINGS_PATH',path),patch.dict(config.os.environ,{'MAILBOX_PASSWORD':''}):
            self.assertEqual(config.default_mailbox_password(),'')
            config.save_mailbox_password('local-test-only')
            self.assertEqual(config.default_mailbox_password(),'local-test-only')
            with self.assertRaises(ValueError):config.save_mailbox_password('bad\nvalue')

if __name__=='__main__':unittest.main()
