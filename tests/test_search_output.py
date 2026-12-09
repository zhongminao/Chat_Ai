import json
import unittest
from datetime import date
from pathlib import Path
from unittest.mock import Mock, patch

import httpx
from mcp import types

from agent.tools.result import ToolResult
from agent.tools.router import ToolRouter
from agent.tools.extractive import extract_context
from agent.workflows.web_search.nodes import freshness_window, rerank_results, web_search_output


class SearchOutputTests(unittest.TestCase):
    def test_window_defaults_to_200_and_can_be_overridden(self):
        text = "左" * 400 + "vrma" + "右" * 400
        matched, excerpt = extract_context(text, ["vrma"])
        self.assertEqual(matched, ["vrma"])
        self.assertEqual(excerpt, "…" + "左" * 200 + "vrma" + "右" * 200 + "…")
        self.assertEqual(extract_context(text, ["vrma"], 20)[1],
                         "…" + "左" * 20 + "vrma" + "右" * 20 + "…")

    def test_sentence_extension_is_bounded(self):
        text = "旧句。前文vrma后文。新句"
        self.assertEqual(extract_context(text, ["vrma"], 1)[1], "…前文vrma后文。…")
        text = "x" * 500 + "vrma" + "y" * 500
        self.assertLessEqual(len(extract_context(text, ["vrma"], 20)[1]), 46)

    def test_web_window_changes_only_excerpts_and_keeps_original(self):
        raw = json.dumps({"results": [{"url": "https://example.com", "title": "VRMA",
                                       "content": "x" * 400 + " vrma " + "y" * 400}]})
        short = web_search_output(raw, "vrma", context_chars=20)
        long = web_search_output(raw, "vrma", context_chars=220)
        self.assertIsInstance(short, ToolResult)
        self.assertEqual(short.text, raw)
        self.assertEqual(short.sections[0].body, long.sections[0].body)
        self.assertGreater(len(long.sections[0].summary), len(short.sections[0].summary))
        self.assertEqual(web_search_output("unrecognized", "vrma"), "unrecognized")

    def test_router_applies_window_locally_without_sending_it_to_mcp(self):
        mcp = Mock()
        mcp.schemas = [{"type": "function", "function": {"name": "mcp_web_search"}}]
        mcp.tools = {"mcp_web_search": ("web", "search")}
        mcp.call.return_value = types.CallToolResult(content=[], structured_content={
            "results": [{"url": "https://example.com", "content": "x" * 400 + " vrma " + "y" * 400}],
        })
        router = ToolRouter(Path("."), mcp, web_search_config={"context_chars": 20})
        output = router.call("mcp_web_search", {"query": "vrma"})
        excerpt = output.sections[0].summary.split("证据摘录：", 1)[1]
        self.assertIn("vrma", excerpt)
        self.assertLessEqual(len(excerpt), 40)
        mcp.call.assert_called_once_with("mcp_web_search", {"query": "vrma", "limit": 50}, None)

    def test_web_all_results_kept_with_separate_briefs(self):
        rows = [{"url": f"https://example.com/{i}", "title": f"Title {i}",
                 "content": "Weather is mild. The residual policy corrects joint PD targets.",
                 "summary": "Generated summary must not be quoted."} for i in range(50)]
        raw = json.dumps({"backend": "deepseek", "results": rows})
        output = web_search_output(raw, "residual policy PD", detail_limit=6)
        self.assertEqual(output.text, raw)
        self.assertEqual(output.detail_limit, 6)
        self.assertEqual(len(output.sections), 50)
        self.assertIn("residual policy", output.sections[-1].brief)
        self.assertNotIn("简览", output.sections[-1].brief)
        self.assertEqual(output.sections[5].full_text, rows[5]["content"])
        self.assertIsNone(output.sections[6].full_text)
        self.assertNotIn("Generated summary", output.sections[-1].brief)
        self.assertIn("Generated summary", output.sections[-1].body)

    def test_router_limit_controls_local_details_for_both_backends(self):
        for enhanced in [False, True]:
            with self.subTest(enhanced=enhanced):
                mcp = Mock()
                schema = {"type": "function", "function": {
                    "name": "mcp_web_search", "description": "old",
                    "parameters": {"properties": {"limit": {"type": "integer", "default": 5}}}}}
                mcp.schemas = [schema]
                mcp.tools = {"mcp_web_search": ("web", "search")}
                mcp.call.return_value = types.CallToolResult(content=[], structured_content={
                    "results": [{"url": f"https://example.com/{i}", "content": "Policy control."}
                                for i in range(50)]})
                router = ToolRouter(Path("."), mcp)
                args = {"query": "policy", "limit": 6, "enhanced": enhanced}
                output = router.call("mcp_web_search", args)
                mcp.call.assert_called_once_with("mcp_web_search", {**args, "limit": 50}, None)
                self.assertEqual(args["limit"], 6)
                self.assertEqual(len(output.sections), 50)
                self.assertEqual(output.detail_limit, 6)
                description = next(s["function"]["description"] for s in router.schemas
                                   if s["function"]["name"] == "mcp_web_search")
                self.assertIn("外网搜索请设置 enhanced=true", description)
                self.assertIn("付费 DeepSeek Search 渠道", description)
                self.assertIn("来源原文标注的榜单更新时间", description)
                self.assertIn("具体时分", description)
                self.assertEqual(schema["function"]["description"], "old")

    def test_searxng_router_only_keeps_fetched_bodies(self):
        urls = [f"https://example.com/{i}" for i in range(16)]
        rows = [{"url": url, "snippet": f"Search snippet {i}"} for i, url in enumerate(urls)]
        rows.insert(1, dict(rows[0]))
        mcp = Mock()
        mcp.schemas = [{"type": "function", "function": {"name": "mcp_web_search"}}]
        mcp.tools = {
            "mcp_web_search": ("web", "search"),
            "mcp_web_fetch_search_pages": ("web", "fetch_search_pages"),
        }
        mcp.call.side_effect = [
            types.CallToolResult(content=[], structured_content={"backend": "searxng", "total": len(rows), "results": rows}),
            types.CallToolResult(content=[], structured_content={
                "contents": {urls[0]: "Actual page text.", urls[1]: "   "},
            }),
        ]
        output = ToolRouter(Path("."), mcp).call("mcp_web_search", {"query": "actual"})
        self.assertEqual(mcp.call.call_args.args[:2], ("mcp_web_fetch_search_pages", {"urls": urls[:15]}))
        data = json.loads(output.text)
        results = data["results"]
        self.assertEqual(data["total"], 2)
        self.assertEqual([r["url"] for r in results], [urls[0], urls[0]])
        self.assertEqual(results[0]["content"], "Actual page text.")
        self.assertEqual(results[0]["snippet"], "Search snippet 0")
        self.assertIn("Actual page text.", output.sections[0].body)
        self.assertNotIn("Search snippet 14", output.text)

    def test_search_with_only_snippets_returns_no_candidates(self):
        for backend in ("searxng", "deepseek"):
            with self.subTest(backend=backend):
                mcp = Mock()
                mcp.schemas = [{"type": "function", "function": {"name": "mcp_web_search"}}]
                mcp.tools = {"mcp_web_search": ("web", "search")}
                row = {"url": "https://example.com", "snippet": "Search snippet"}
                if backend == "searxng":
                    row = {"url": "https://example.com", "content": "Legacy snippet"}
                mcp.call.return_value = types.CallToolResult(content=[], structured_content={
                    "backend": backend, "total": 1, "results": [row],
                })
                output = ToolRouter(Path("."), mcp).call("mcp_web_search", {"query": "query"})
                self.assertEqual(output.sections, [])
                self.assertEqual(json.loads(output.text)["results"], [])
                self.assertIn("未取得可用正文", output.preview)

    def test_deepseek_only_sends_detail_limit_of_usable_rows_and_preserves_all_bodies(self):
        rows = [
            {"url": "https://example.com/first", "content": "Early source."},
            {"url": "https://example.com/second", "content": "Background. The evidence is here."},
            {"url": "https://example.com/third", "content": "Additional evidence."},
        ]
        mcp = Mock()
        mcp.schemas = [{"type": "function", "function": {"name": "mcp_web_search"}}]
        mcp.tools = {"mcp_web_search": ("web", "search")}
        mcp.call.return_value = types.CallToolResult(content=[], structured_content={
            "backend": "deepseek", "results": [{"url": "https://example.com/missing"}, *rows],
        })
        router = ToolRouter(Path("."), mcp, web_search_config={"rerank_url": "http://localhost/rerank"})
        with patch("agent.workflows.web_search.nodes.httpx.post") as post:
            post.return_value.json.return_value = {"results": [
                {"index": 1, "score": 6, "start": 12, "end": len(rows[1]["content"])},
                {"index": 0, "score": 1, "start": 0, "end": len(rows[0]["content"])},
            ]}
            output = router.call("mcp_web_search", {"query": "evidence", "limit": 2})
            data = json.loads(output.text)
            self.assertEqual([doc["text"] for doc in post.call_args.kwargs["json"]["documents"]],
                             [row["content"] for row in rows[:2]])
            self.assertEqual([row["url"] for row in data["results"]], [row["url"] for row in rows])
            self.assertEqual(data["total"], 3)
            self.assertEqual(data["results"][-1], rows[-1])
            self.assertIn("Additional evidence.", output.sections[-1].body)
            self.assertIn("Additional evidence.", output.sections[-1].brief)
            self.assertIn("The evidence is here.", output.sections[1].summary)
            self.assertNotIn("Background", output.sections[1].summary)
            self.assertIn("Background", output.sections[1].body)

            for exc in (None, httpx.ReadTimeout("reranker took too long")):
                with self.subTest(exc=exc):
                    post.side_effect = exc
                    post.return_value.json.return_value = {"results": []}
                    output = router.call("mcp_web_search", {"query": "evidence", "limit": 2})
                    self.assertEqual(json.loads(output.text)["reranker"], "unavailable")
                    self.assertNotIn("上游顺序", output.preview)
                    self.assertIn("The evidence is here.", output.sections[1].summary)
                    self.assertEqual(json.loads(output.text)["results"], rows)

    def test_searxng_reranks_all_candidates_even_with_small_detail_limit(self):
        rows = [{"url": str(i), "content": f"Body {i}"} for i in range(3)]
        payload = {"backend": "searxng", "results": rows}
        with patch("agent.workflows.web_search.nodes.httpx.post") as post:
            post.return_value.json.return_value = {"results": [
                {"index": i, "score": (0, 9, 4)[i], "start": 0, "end": 6}
                for i in range(len(rows))
            ]}
            rerank_results(payload, "evidence", "http://localhost/rerank", None, detail_limit=1)
        self.assertEqual(len(post.call_args.kwargs["json"]["documents"]), 3)
        self.assertEqual(payload["reranker"], "bge-reranker-v2-m3")
        self.assertEqual(payload["results"][0]["url"], "1")

    def test_freshness_applies_only_to_time_sensitive_subjects(self):
        today = date(2026, 12, 7)
        self.assertEqual(freshness_window("实时微博热搜榜", today), (today, today))
        self.assertEqual(freshness_window("2026年11月2日 山西新闻", today),
                         (date(2026, 11, 2), date(2026, 11, 2)))
        self.assertEqual(freshness_window("最近发表的癌症免疫治疗论文", today),
                         (date(2025, 12, 7), today))
        for query in ("光合作用经典研究", "最新 Python 安装文档", "实时流处理原理", "新闻写作教程"):
            self.assertIsNone(freshness_window(query, today), query)

    def test_deepseek_annotates_freshness_without_overriding_order(self):
        rows = [
            {"url": "https://example.com/old", "content": "Highly relevant old article", "date": "2025年08月26"},
            {"url": "https://example.com/unknown", "content": "Publication time unknown"},
            {"url": "https://example.com/fresh", "content": "Published in the requested window",
             "date": "2026-12-06T16:00:00+00:00"},
        ]
        mcp = Mock()
        mcp.schemas = [{"type": "function", "function": {"name": "mcp_web_search"}}]
        mcp.tools = {"mcp_web_search": ("web", "search")}
        mcp.call.return_value = types.CallToolResult(content=[], structured_content={
            "backend": "deepseek", "results": rows,
        })
        router = ToolRouter(Path("."), mcp, web_search_config={"rerank_url": "http://localhost/rerank"})
        with patch("agent.workflows.web_search.nodes.httpx.post") as post:
            post.return_value.json.return_value = {"results": [
                {"index": i, "score": 10 - i, "start": 0, "end": len(row["content"])}
                for i, row in enumerate(rows)
            ]}
            output = router.call("mcp_web_search", {"query": "2026年12月7日 实时交通新闻"})
            data = json.loads(output.text)
            self.assertEqual(data["fresh_result_count"], 1)
            self.assertEqual([row["url"] for row in data["results"]], [row["url"] for row in rows])
            self.assertEqual([row["freshness"] for row in data["results"]],
                             ["outside", "unverified", "confirmed"])
            self.assertIn("发布日期", output.sections[0].summary)
            self.assertTrue(all(section.full_text is None for section in output.sections))
            self.assertNotIn("时效", output.preview)
            self.assertNotIn("时效待核实", output.sections[0].summary)
            output = router.call("mcp_web_search", {"query": "交通规划史"})
            self.assertEqual(output.sections[0].full_text, "发布日期 2025年08月26\nHighly relevant old article")
            self.assertEqual([row["url"] for row in json.loads(output.text)["results"]],
                             [row["url"] for row in rows])

    def test_timed_rankings_show_time_status_and_surface_official_links_without_bodies(self):
        ranking = "\n1. 第一条热点\n2. 第二条热点\n3. 第三条热点"
        rows = [
            {"url": "https://example.com/old", "content": "榜单时间 2026-09-20 09:20" + ranking},
            {"url": "https://example.com/unknown", "date": "2026-12-10", "content": ranking},
            {"url": "https://example.com/day-only", "content": "榜单时间 2026-12-10" + ranking},
            {"url": "https://s.weibo.com.evil.example/top/summary", "content": ranking},
            {"url": "https://s.weibo.com/top/summary?cate=realtimehot"},
        ]
        mcp = Mock()
        mcp.schemas = [{"type": "function", "function": {"name": "mcp_web_search"}}]
        mcp.tools = {"mcp_web_search": ("web", "search")}
        mcp.call.return_value = types.CallToolResult(content=[], structured_content={
            "backend": "deepseek", "results": rows,
        })
        output = ToolRouter(Path("."), mcp).call(
            "mcp_web_search", {"query": "2026年12月10日 实时微博热搜榜", "limit": 4},
        )
        self.assertIn("当前证据无法确认所问时点", output.preview)
        self.assertIn("微博热搜官方入口 https://s.weibo.com/top/summary?cate=realtimehot", output.preview)
        self.assertNotIn("evil.example", output.preview)
        self.assertIn("榜单时间与查询时点不符", output.sections[0].summary)
        self.assertIn("榜单时间待核实", output.sections[1].summary)
        self.assertIn("榜单时效待核实", output.sections[2].summary)
        self.assertEqual(len(output.sections), 4)
        self.assertTrue(all(section.full_text is None for section in output.sections))

    def test_searxng_retries_missing_timed_rankings_and_discards_loading_shell(self):
        shell, archive, snapshot = (f"https://example.com/{name}" for name in ("shell", "archive", "snapshot"))
        ranking = "\n1. 第一条热点\n2. 第二条热点\n3. 第三条热点"
        mcp = Mock()
        mcp.schemas = [{"type": "function", "function": {"name": "mcp_web_search"}}]
        mcp.tools = {"mcp_web_search": ("web", "search"),
                     "mcp_web_fetch_search_pages": ("web", "fetch_search_pages")}
        mcp.call.side_effect = [
            types.CallToolResult(content=[], structured_content={
                "backend": "searxng", "results": [{"url": shell}, {"url": archive}],
            }),
            types.CallToolResult(content=[], structured_content={"contents": {
                shell: "正在加载工具…", archive: "榜单时间 2026-12-07 00:25" + ranking,
            }}),
            types.CallToolResult(content=[], structured_content={
                "backend": "searxng", "results": [{"url": snapshot}],
            }),
            types.CallToolResult(content=[], structured_content={"contents": {
                snapshot: "榜单时间 2026-12-07 02:25" + ranking,
            }}),
        ]
        output = ToolRouter(Path("."), mcp).call(
            "mcp_web_search", {"query": "2026年12月7日 02:25 微博热搜实时榜"},
        )
        data = json.loads(output.text)
        self.assertEqual([row["url"] for row in data["results"]], [snapshot, archive])
        self.assertEqual(data["fresh_result_count"], 1)
        self.assertEqual([row["freshness"] for row in data["results"]], ["confirmed", "outside"])
        self.assertIn("历史快照", mcp.call.call_args_list[2].args[1]["query"])
        self.assertIn("正文标注的数据时间 2026-12-07 02:25", output.sections[0].summary)
        self.assertIn("第一条热点", output.sections[0].summary)
        self.assertEqual(mcp.call.call_count, 4)

    def test_router_rejects_invalid_detail_limit_without_calling_backend(self):
        for limit in [0, 51, True, "6"]:
            mcp = Mock()
            mcp.schemas = [{"type": "function", "function": {"name": "mcp_web_search"}}]
            mcp.tools = {"mcp_web_search": ("web", "search")}
            router = ToolRouter(Path("."), mcp)
            result = router.call("mcp_web_search", {"query": "policy", "limit": limit})
            self.assertIn("limit", result)
            mcp.call.assert_not_called()
