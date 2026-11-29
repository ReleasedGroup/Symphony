import base64
from contextlib import nullcontext
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import docs_service as service
from docs_draft_broker import NEW, OLD, PROFILE
from test_docs_draft_broker import FakeGitHub


class ServiceTests(unittest.TestCase):
    def test_entrypoint(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            approval = root / "approval"
            (root / "config").write_text(json.dumps(dict(githubOwner="example", githubRepo="docs",
                                         baseBranch="main", labels=["symphony-approved"])))
            api = FakeGitHub()
            def transport(method, path, *args, **kwargs):
                if "/issues?" in path: return [api.issue]
                if "/contents/" in path:
                    return dict(type="file", path="README.md", size=len(OLD),
                                content=base64.b64encode(OLD.encode()).decode())
                return api(method, path, *args, **kwargs)
            with patch.object(service, "APPROVAL", approval), patch.dict(os.environ, CREDENTIALS_DIRECTORY=tmp), \
                    patch.object(service, "GitHub", return_value=transport), \
                    patch.object(service, "worker_channel", side_effect=lambda: nullcontext(None)) as channel, \
                    patch.object(service, "request") as request:
                service.main()
                channel.assert_not_called()
                approval.write_text("R1")
                with self.assertRaises(FileNotFoundError):
                    service.main()
                channel.assert_not_called()
                (root / "publisher").write_text("synthetic")
                request.return_value = {"ready": False}
                with self.assertRaisesRegex(ValueError, "unavailable"):
                    service.main()
                self.assertFalse(api.writes)
                request.reset_mock()
                request.side_effect = [{"ready": PROFILE}, {"README.md": NEW}]
                service.main()
                self.assertEqual(request.call_args.args[1], {"profile": PROFILE, "readme": OLD})
                self.assertTrue(api.pulls[0]["draft"])
