# BGE 重排服务

可选服务：对提供的候选文档重排并返回命中片段，不负责检索或嵌入。需要 CUDA 版 PyTorch、Transformers、FastAPI、Uvicorn 和已下载的模型及分词器文件。

从此目录在独立环境运行：

```bash
BGE_MODEL_DIR=/path/to/bge-reranker-v2-m3 \
  python -m uvicorn server:app --host 127.0.0.1 --port 8779
```

`BGE_MODEL_DIR` 必须设置；服务不会联网下载权重。`GET /health` 检查就绪，`POST /rerank` 执行重排。日用应用通过 `skill_search.rerank_url` 或 `mcp.web.search.rerank_url` 配置端点。企业只通过 `enterprise.web_rerank_url` 配置网页重排，独立于日用和 Skill。实际权重、端口和启动单元由实例维护；不要把无认证的监听开放到公网。
