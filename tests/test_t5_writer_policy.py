import json
import os
from pathlib import Path
import tempfile
import unittest

from t5_writer_policy import WriterPolicy, load_writer_policy


class T5WriterPolicyTest(unittest.TestCase):
    def setUp(self):
        self.path = Path(self.enterContext(tempfile.TemporaryDirectory())) / "writer.json"

    def test_missing_policy_preserves_existing_writers(self):
        self.assertIsNone(load_writer_policy(self.path))

    def test_unsafe_path_or_mode_is_rejected(self):
        self.path.write_text("{}")
        self.path.chmod(0o666)
        with self.assertRaisesRegex(ValueError, "owner or mode"):
            load_writer_policy(self.path)
        link = self.path.with_name("link")
        link.symlink_to(self.path)
        with self.assertRaisesRegex(ValueError, "unavailable"):
            load_writer_policy(link)

    @unittest.skipUnless(os.geteuid() == 0, "requires the production policy owner")
    def test_valid_root_policy_and_malformed_variants(self):
        expected = dict(schema_version=1, job_id="t5-recovery-test", client_id="oauth-client-1")
        self.path.write_text(json.dumps(expected))
        self.path.chmod(0o640)
        self.assertEqual(load_writer_policy(self.path), WriterPolicy("t5-recovery-test", "oauth-client-1"))
        self.path.write_text(json.dumps({**expected, "job_id": None}))
        self.assertEqual(load_writer_policy(self.path), WriterPolicy(None, "oauth-client-1"))
        for document in (
            "{bad",
            '{"schema_version":1,"job_id":"t5-test","client_id":"a","client_id":"b"}',
            json.dumps({**expected, "schema_version": True}),
            json.dumps({**expected, "job_id": "*"}),
            json.dumps({**expected, "job_id": "t5-*"}),
            json.dumps({**expected, "client_id": ""}),
            json.dumps({**expected, "client_id": "https://external.example/client.json"}),
            " " * 2049,
        ):
            with self.subTest(document=document[:80]):
                self.path.write_text(document)
                with self.assertRaises(ValueError):
                    load_writer_policy(self.path)
