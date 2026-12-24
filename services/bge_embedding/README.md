# BGE-M3 嵌入服务

本服务给 Skill 检索和索引构建生成向量，不负责重排，也不调用云模型。服务只监听本机回环地址，使用本地模型权重。

| 方式 | systemd 用户服务 | 地址 | 用途 |
| --- | --- | --- | --- |
| CPU | `bge-embedding.service` | `127.0.0.1:8778` | 日常语义检索、索引更新；每批最多 4 条 |
| GPU | `bge-embedding-gpu.service` | `127.0.0.1:18778` | 按需批量更新索引；每批最多 32 条 |

两个 unit 都使用 `~/mydisk/miniconda3/envs/py313/bin/python`。默认权重目录为 `~/mydisk/models/bge-m3`，可用 `BGE_EMBED_MODEL_DIR` 覆盖。目录需要包含本地模型、分词器文件和 `source-revision.txt`；启动不会从网络下载权重。

## 查看状态与就绪情况

```bash
systemctl --user status bge-embedding.service --no-pager
journalctl --user -u bge-embedding.service -n 40 --no-pager
curl --noproxy '*' -fsS --max-time 5 http://127.0.0.1:8778/health
```

`GET /health` 返回模型签名、设备、向量维数和最大批量。服务刚启动时可能仍在加载权重，以健康检查成功为准。`POST /embed` 接收 `{"texts":["待编码文本"]}`，返回 `signature` 和 1024 维向量列表。

## 更新 Skill 索引

在待更新的 Chat AI 工作树根目录执行。已安装 CPU unit 但未运行时，可按需用 `systemctl --user start bge-embedding.service` 启动，等 `/health` 就绪再构建；不需要改开机自启设置。

```bash
bash skills/tools/update-skill-index/scripts/update_index.sh --cpu
```

大量片段需要编码时，可改用 `--gpu`。脚本会临时启动 GPU unit，结束后停止它；默认至少需要 6,144 MiB 空闲显存，不会为腾显存停止其他模型。启动失败时查看 `journalctl --user -u bge-embedding-gpu.service`，或改用 CPU。

构建成功后原子替换 `storage_dir/skill_index.sqlite3`，不会修改会话数据库。BGE 不在线时，已有索引仍可做 BM25 关键词检索；常规向量索引更新则需要可用的 `/embed` 端点。索引机制和配置见[项目 README](../../README.md#skill-的发现使用与权限)。
