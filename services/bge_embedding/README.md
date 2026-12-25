# BGE-M3 嵌入服务

本服务给 Skill 检索和索引构建生成向量，不负责重排，也不调用云模型。服务只监听本机回环地址，使用本地模型权重。

| 方式 | systemd 用户服务 | 地址 | 用途 |
| --- | --- | --- | --- |
| CPU | `bge-embedding.service` | `127.0.0.1:8778` | 日常语义检索、索引更新；每批最多 4 条 |
| GPU | `bge-embedding-gpu.service` | `127.0.0.1:18778` | 按需批量更新索引；每批最多 32 条 |

上表是仓库提供的 unit 模板默认值，不代表实际部署。宿主机若把 CUDA unit 设为常驻并让它接管 `8778`，不要同时启用 CPU unit；`/health` 的 `device` 是实际设备。本机 `zhong` 的现行配置见日用工作树 `skills/project/chat_ai/references/databases_and_search.md`。

两个 unit 都使用 `~/mydisk/miniconda3/envs/py313/bin/python`。默认权重目录为 `~/mydisk/models/bge-m3`，可用 `BGE_EMBED_MODEL_DIR` 覆盖。目录需要包含本地模型、分词器文件和 `source-revision.txt`；启动不会从网络下载权重。

## 查看状态与就绪情况

```bash
systemctl --user status bge-embedding.service --no-pager
journalctl --user -u bge-embedding.service -n 40 --no-pager
curl --noproxy '*' -fsS --max-time 5 http://127.0.0.1:8778/health
```

`GET /health` 返回模型签名、设备、向量维数和最大批量。服务刚启动时可能仍在加载权重，以健康检查成功为准。`POST /embed` 接收 `{"texts":["待编码文本"]}`，返回 `signature` 和 1024 维向量列表。

## 更新 Skill 索引

在待更新的 Chat AI 工作树根目录执行本机 Skill 更新脚本。它复用已经就绪的配置端点，不切换或停止服务。可选 `--gpu` 或 `--cpu` 用于检查端点的设备类型；`--embed-url` 可指定非默认端点。

```bash
bash skills/tools/update-skill-index/scripts/update_index.sh
```

构建成功后原子替换 `storage_dir/skill_index.sqlite3`，不会修改会话数据库。BGE 不在线时，已有索引仍可做 BM25 关键词检索；常规向量索引更新则需要可用的 `/embed` 端点。索引机制和配置见[项目 README](../../README.md#skill-的发现使用与权限)。
