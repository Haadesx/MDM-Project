import hashlib
import tempfile
import unittest
from pathlib import Path

from scripts.certify_post_release_export import certify_export


class PostReleaseCertificationTest(unittest.TestCase):
    def test_truncated_download_cannot_certify_coverage(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = root / "download.csv"
            source.write_text(
                "GlobalEventID,SQLDATE,DATEADDED,Actor1CountryCode,Actor2CountryCode,EventCode\n"
                "123,20260619,20260619001500,CAN,USA,061\n"
            )
            receipt = {"origin": "2026-10-15", "start": "2026-06-19", "end_exclusive": "2026-11-15",
                       "finished_at_utc": "2026-11-28T16:45:58Z", "result_rows": 2,
                       "csv_sha256": hashlib.sha256(source.read_bytes()).hexdigest(),
                       "job_id": "fixture:US.job_123", "query": "fixture query", "status": "Query completed"}

            with self.assertRaisesRegex(ValueError, "CSV has 1 rows, completed job reports 2"):
                certify_export(source, receipt, root / "sealed")
            self.assertFalse((root / "sealed").exists())
