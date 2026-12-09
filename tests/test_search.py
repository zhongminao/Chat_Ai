"""Verify Skill indexing and retrieval through the tool router."""

from contextlib import closing
import json
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

import httpx

from agent.tools.router import ToolRouter
from agent.workflows.skill_search.index import build


class SkillSearchTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.skills = self.root / "skills"
        self.storage = self.root / "storage"
        self.index = self.storage / "skill_index.sqlite3"
        tool = self.skills / "tools/qq_email"
        tool.mkdir(parents=True)
        (tool / "SKILL.md").write_text("# QQ 邮件\n\n[说明](guide.md)\n", encoding="utf-8")
        (tool / "guide.md").write_text("# 发件设置\n\nSMTP 授权码和邮件通知\n", encoding="utf-8")
        (tool / "notes.md").write_text("private marker", encoding="utf-8")
        self.embedding_requests = []

    def embed(self, client, url, texts):
        self.embedding_requests.extend(texts)
        return "test-model", [[1.0] + [0.0] * 1023 for _ in texts]

    def router(self):
        return ToolRouter(self.root, storage_dir=self.storage,
                          skill_search_config={"rerank_url": ""})

    @patch("agent.workflows.skill_search.index.embeddings", autospec=True)
    def test_indexes_linked_markdown_and_reuses_vectors(self, embed):
        embed.side_effect = self.embed
        self.assertEqual(build(self.skills, self.index, "http://localhost/embed"), (2, 2))
        self.embedding_requests.clear()
        build(self.skills, self.index, "http://localhost/embed")
        self.assertEqual(self.embedding_requests, ["Skill"])
        with closing(sqlite3.connect(self.index)) as db:
            paths = {path for path, in db.execute("SELECT path FROM chunks")}
        self.assertEqual(paths, {"tools/qq_email/SKILL.md", "tools/qq_email/guide.md"})

    def test_missing_index_returns_diagnostic(self):
        result = self.router().call("search_skills", {"query": "邮件通知"})
        self.assertIn("尚未生成", result.preview)

    def test_service_failure_preserves_bm25_and_result_locator(self):
        with patch("agent.workflows.skill_search.index.embeddings", side_effect=self.embed):
            build(self.skills, self.index, "http://localhost/embed")
        with patch("agent.workflows.skill_search.nodes.embeddings",
                   side_effect=httpx.ConnectError("offline")):
            result = self.router().call("search_skills", {"query": "SMTP 授权码"})
        payload = json.loads(result.text)
        first, = payload["results"]
        self.assertEqual(first["skill_id"], "qq_email")
        self.assertTrue(first["path"].endswith("/guide.md"))
        self.assertIn("SMTP 授权码", first["excerpt"])
        self.assertIn("BM25", payload["notices"][0])
