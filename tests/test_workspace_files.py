"""Read-only workspace paths are HTTP URLs, not arbitrary filesystem access."""
import tempfile
import unittest
from pathlib import Path
from urllib.parse import quote

from fastapi import FastAPI
from fastapi.testclient import TestClient

from agent.storage.session import SessionStore
from agent.web.workspace_files import workspace_file_router


class WorkspaceFileTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.base = Path(self.temp.name)
        self.store = SessionStore(self.base)
        self.addCleanup(self.store.database.close)
        self.session = self.store.create()
        self.workspace = self.session.workspace
        self.workspace.mkdir()
        self.app = FastAPI()
        self.app.get("/api/ping")(lambda: {"ok": True})
        self.app.include_router(workspace_file_router(self.store))
        self.client = TestClient(self.app)
        self.addCleanup(self.client.close)

    def url(self, name=""):
        return quote(str(self.workspace / name), safe="/")

    def test_session_route_serves_nested_files_without_replacing_legacy_links(self):
        (self.workspace / "sub").mkdir()
        name = "sub/蛇 #?.html"
        (self.workspace / name).write_text("<script>alert(1)</script>", encoding="utf-8")
        url = f"/api/sessions/{self.session.id}/workspace/" + quote(name)
        response = self.client.get(url)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.content, self.client.get(self.url(name)).content)
        self.assertTrue(response.headers["content-disposition"].startswith("attachment;"))
        self.assertEqual(self.client.head(url).content, b"")
        (self.workspace / "escape.html").symlink_to(self.session.events.path)
        self.assertEqual(self.client.get(f"/api/sessions/{self.session.id}/workspace/escape.html").status_code, 404)
        self.assertEqual(self.client.get("/api/sessions/unknown/workspace/sub/anything").status_code, 404)

    def test_markdown_opens_as_utf8_plain_text_and_supports_head(self):
        name = "交接 #1?.md"
        text = "# 交接文档\n\n**原始 Markdown**\n"
        (self.workspace / name).write_text(text, encoding="utf-8")
        response = self.client.get(self.url(name))
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.text, text)
        self.assertEqual(response.headers["content-type"], "text/plain; charset=utf-8")
        self.assertTrue(response.headers["content-disposition"].startswith("inline;"))
        self.assertEqual(response.headers["x-content-type-options"], "nosniff")
        response = self.client.head(self.url(name))
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.content, b"")
        self.assertEqual(int(response.headers["content-length"]), len(text.encode()))

    def test_media_types_and_downloads(self):
        for name, data, mime, disposition in [
            ("photo.png", b"png", "image/png", "inline"),
            ("report.pdf", b"%PDF", "application/pdf", "inline"),
            ("notes.txt", b"notes", "text/plain", "inline"),
            ("page.html", b"<script>alert(1)</script>", "text/html", "attachment"),
            ("image.svg", b"<svg/>", "image/svg+xml", "attachment"),
            ("binary.unknown", b"\x00\xff", "application/octet-stream", "attachment"),
        ]:
            with self.subTest(name=name):
                (self.workspace / name).write_bytes(data)
                response = self.client.get(self.url(name))
                self.assertEqual(response.status_code, 200)
                self.assertEqual(response.content, data)
                self.assertTrue(response.headers["content-type"].startswith(mime))
                self.assertTrue(response.headers["content-disposition"].startswith(disposition + ";"))

    def test_no_directory_listing_missing_files_or_outside_access(self):
        (self.workspace / "folder").mkdir()
        outside = self.base / "secret.md"
        outside.write_text("secret", encoding="utf-8")
        (self.workspace / "escape.md").symlink_to(outside)
        (self.workspace / "outside").symlink_to(self.base, target_is_directory=True)
        other = self.store.create()
        other.workspace.mkdir()
        (other.workspace / "secret.md").write_text("other session")
        (self.workspace / "other").symlink_to(other.workspace, target_is_directory=True)
        orphan = self.store.root / "not-a-session" / "workspace"
        orphan.mkdir(parents=True)
        (orphan / "secret.md").write_text("orphan")
        for url in [self.url(), self.url("folder"), self.url("missing.md"),
                    str(outside), str(self.session.events.path), str(orphan / "secret.md"),
                    self.url("escape.md"), self.url("outside/secret.md"), self.url("other/secret.md"),
                    self.url() + "/%2e%2e/secret.md", self.url() + "/%2F" + str(outside).lstrip("/"),
                    self.url() + "/bad%00.md"]:
            with self.subTest(url=url):
                response = self.client.get(url)
                self.assertEqual(response.status_code, 404)
                self.assertNotIn("secret", response.text)

    def test_inside_symlinks_remain_accessible_and_routes_are_read_only(self):
        (self.workspace / "notes.md").write_text("notes", encoding="utf-8")
        (self.workspace / "alias.md").symlink_to(self.workspace / "notes.md")
        self.assertEqual(self.client.get(self.url("alias.md")).text, "notes")
        self.assertEqual(self.client.get("/api/ping").json(), {"ok": True})
        for method in ["POST", "PUT", "DELETE"]:
            self.assertEqual(self.client.request(method, self.url("notes.md")).status_code, 405)
