from pathlib import Path
from tempfile import TemporaryDirectory
import json
import os
import subprocess
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from kikiops.host_security import observe, boot_encryption, storage_preflight, STORAGE_RESERVE_BYTES, StorageUnavailable


class HostSecurityTest(unittest.TestCase):
    def test_storage_capacity_boundary_and_unavailable_filesystem_fail_closed(self):
        with TemporaryDirectory() as d:
            needed=STORAGE_RESERVE_BYTES+123+3*8192
            filesystem=SimpleNamespace(f_frsize=8192,f_flag=0)
            with patch("kikiops.host_security.os.statvfs",return_value=filesystem):
                for free in (needed,needed+1):
                    with patch("kikiops.host_security.shutil.disk_usage",return_value=SimpleNamespace(free=free)):
                        storage_preflight(d,required_bytes=123,allocation_units=3)
                for free in (needed-1,-1,True,float("inf")):
                    with patch("kikiops.host_security.shutil.disk_usage",return_value=SimpleNamespace(free=free)):
                        with self.assertRaises(StorageUnavailable):storage_preflight(d,required_bytes=123,allocation_units=3)
            with patch("kikiops.host_security.os.statvfs",side_effect=OSError("private fixture")):
                with self.assertRaises(StorageUnavailable) as error:storage_preflight(d)
            self.assertNotIn("private fixture",str(error.exception))
            with patch("kikiops.host_security.os.statvfs",return_value=SimpleNamespace(f_frsize=4096,f_flag=os.ST_RDONLY)), \
                    patch("kikiops.host_security.shutil.disk_usage",return_value=SimpleNamespace(free=10**12)):
                with self.assertRaises(StorageUnavailable):storage_preflight(d)
            self.assertEqual(list(Path(d).iterdir()),[])

    def test_missing_does_not_create_or_certify_state(self):
        with TemporaryDirectory() as d:
            root=Path(d)/"not-created"
            report=observe(root,database="fixture.sqlite",tools=("unlikely-tool-fixture",))
            self.assertFalse(root.exists())
            self.assertEqual(report["storage_permissions"],"not_verified")
            self.assertFalse(report["live_authorized"])
            self.assertEqual(report["remote_requests"],0)
            self.assertEqual(report["model_calls"],0)

    def test_private_metadata_only_and_sidecar_symlink(self):
        with TemporaryDirectory() as d:
            root=Path(d)/"state";root.mkdir(mode=0o700)
            db=root/"fixture.sqlite";db.write_text("synthetic confidential material");db.chmod(0o600)
            config=Path(d)/"config.json";config.write_text("synthetic configuration");config.chmod(0o600)
            report=observe(root,config=config,database=db.name,sidecars=("fixture.sqlite-wal",))
            self.assertEqual(report["storage_permissions"],"private_permissions_observed")
            self.assertEqual(report["operator_config"],"private")
            self.assertNotIn(str(root),json.dumps(report))
            self.assertNotIn("synthetic",json.dumps(report))
            self.assertFalse(report["live_authorized"])
            self.assertEqual(report["state_volume_encryption"],"manual_verification_required")
            (root/"fixture.sqlite-wal").symlink_to(db)
            self.assertEqual(observe(root,database=db.name,sidecars=("fixture.sqlite-wal",))["storage_permissions"],"unsafe_private_storage")

    def test_encryption_output_bounded_and_not_extrapolated(self):
        for stdout,code,expected in (
            ("FileVault is On.\n",0,"boot_filevault_reported_on"),
            ("FileVault is Off.\n",0,"boot_filevault_reported_off"),
            ("FileVault is On.\nEncryption in progress",0,"unknown_or_transitioning"),
            ("unknown confidential output",0,"unknown_or_transitioning"),
            ("FileVault is On.",1,"unknown_unavailable")):
            def run(args,**kwargs):
                self.assertEqual(args,["/usr/bin/fdesetup","status"])
                self.assertEqual(kwargs["stdin"],subprocess.DEVNULL)
                return SimpleNamespace(stdout=stdout,returncode=code)
            self.assertEqual(boot_encryption(platform="darwin",runner=run),expected)
        self.assertEqual(boot_encryption(platform="linux"),"unknown_non_macos")
