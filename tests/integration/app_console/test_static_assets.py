import mimetypes
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from fastapi.testclient import TestClient
from guanheng_app.app import create_app
from guanheng_app.settings import ConsoleSettings


class StaticAssetTests(unittest.TestCase):
    def test_javascript_module_ignores_windows_plain_text_mapping(self):
        mimetypes.init()
        with TemporaryDirectory() as temp, patch.dict(mimetypes.types_map, {".js": "text/plain"}):
            directory = Path(temp)
            (directory / "index.html").write_text('<script type="module" src="/assets/app.js"></script>')
            assets = directory / "assets"
            assets.mkdir()
            (assets / "app.js").write_text("export default 1")
            with TestClient(create_app(ConsoleSettings(), static_directory=directory)) as client:
                response = client.get("/assets/app.js")
                self.assertEqual(response.status_code, 200)
                self.assertEqual(response.headers["content-type"].split(";")[0], "text/javascript")
                self.assertEqual(response.text, "export default 1")
