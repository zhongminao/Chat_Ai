# BGE-M3 嵌入服务

可选服务：为 Skill 检索和索引构建生成向量，不负责重排。使用本地模型与分词器文件，启动不下载权重。

在安装好 PyTorch、Transformers、FastAPI、Uvicorn 的独立环境中，从此目录运行：

```bash
BGE_EMBED_MODEL_DIR=/path/to/bge-m3 \
  python -m uvicorn server:app --host 127.0.0.1 --port 8778
```

`BGE_EMBED_MODEL_DIR` 必须设置，目录需含 `source-revision.txt`。`BGE_EMBED_DEVICE` 默认 `cpu`；使用 CUDA 时自行选择设备。`BGE_EMBED_BATCH_SIZE` 控制最大批量，默认 4。部署方可选用 `check_vram.sh` 在启动前检查指定 GPU 的可用显存（需设置 `CUDA_VISIBLE_DEVICES` 和 `BGE_EMBED_MIN_FREE_MIB`）。实际 unit、GPU 分配和权重路径由实例维护。

`GET /health` 返回模型签名、设备、向量维数和最大批量；`POST /embed` 接收 `{"texts":["待编码文本"]}`，返回 `signature` 和向量。以健康检查成功作为模型就绪判据。应用端通过 `skill_search.embed_url` 指定端点；索引原理和更新命令见[项目 README](../../README.md#skill-的发现使用与权限)。
