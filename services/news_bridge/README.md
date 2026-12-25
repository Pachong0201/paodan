# RackNerd VPS 只读 SQLite 新闻库桥接服务（V2.0 · 原生适配 `tw-news-monitor`）

这是一个**零外部依赖（纯 Python 3 标准库）**的极轻量只读 HTTP 桥接服务，部署在运行 `tw-news-monitor` 的 RackNerd VPS 上，供报社「报社爆料筛选操作台」实时检索公开报道与拉取近 72 小时真实热点。

## 针对 `tw-news-monitor` (`data/news.db` Schema v8) 的原生优化

- **零风险不锁库**：以 SQLite `mode=ro` + `PRAGMA query_only = ON` + `busy_timeout = 5000` 打开数据库，与 WAL 模式下运行的 `tw-news-monitor.timer` 完全零冲突。
- **简繁双向自动检索**：内置零依赖简繁对照表（若 VPS 装有 `opencc` 自动加速），编辑用简体搜索「光电 补助」「台电 标案」可直接精准命中台湾繁体新闻「光電 補助」「台電 標案」。
- **三路联合检索（新闻 + 全文 + 政界/KOL 社群）**：
  1. 自动复用 `tw-news-monitor` 的 `article_search`（FTS5 逐字索引 + BM25 排序）；
  2. 自动 `LEFT JOIN article_texts` 检索完整正文与 `COALESCE(published_at, fetched_at)`，覆盖尚未进 FTS5 的最新入库文章；
  3. 自动同步检索 `social_post` JOIN `political_person`（台湾政治人物与 20 位 KOL 的 YouTube/社群动态），防止政界或名嘴已公开爆料却漏判。
- **干净的热点汇总**：自动过滤 `delivery_eligible = 0` 的彩票/美食/营销琐事，并整合 `news_topics`（民调、地下赌盘、九合一选情）与政界/KOL 近期社群发言，直接喂给「曝光方案」AI。

## 快速部署步骤（在 RackNerd VPS 上）

1. 上传本目录的 `news_bridge.py` 到 `/opt/paodan-news-bridge/news_bridge.py`。
2. 生成强随机访问密钥（Token）：
   ```bash
   python3 -c "import secrets; print(secrets.token_urlsafe(32))"
   ```
3. 前台测试（把路径换成你 VPS 上实际的 `tw-news-monitor/data/news.db`）：
   ```bash
   NEWS_DB_PATH=/opt/tw-news-monitor/data/news.db \
   NEWS_BRIDGE_TOKEN=刚才生成的Token \
   NEWS_BRIDGE_HOST=127.0.0.1 \
   NEWS_BRIDGE_PORT=8788 \
   python3 /opt/paodan-news-bridge/news_bridge.py
   ```
   启动日志看到 `mode=tw_news_monitor` 以及新闻总数、正文数、社群贴文数即代表原生识别成功。
   **多库联合检索**：如 VPS 上还有其他 SQLite 库，可用逗号分隔配置 `NEWS_DB_PATHS=/opt/tw-news-monitor/data/news.db,/path/to/other.db`。
4. 安装为常驻服务：编辑 `news-bridge.service` 里的 `NEWS_DB_PATH` 和 `NEWS_BRIDGE_TOKEN` 后执行：
   ```bash
   sudo cp news-bridge.service /etc/systemd/system/news-bridge.service
   sudo systemctl daemon-reload
   sudo systemctl enable --now news-bridge
   ```
5. 建议在 VPS 上用 **Caddy** 或 **Nginx** 套一层 HTTPS 反向代理转发到 `127.0.0.1:8788`（或仅开放内网/VPN/防火墙白名单端口）。
6. 在工作台打开 **「AI 设置」→「RackNerd 新闻库对接」**，填入接口地址与 Token，点击 **「测试连接」** 看到 `[tw-news-monitor 原生模式]` 后即对接完成。

## 提供的 3 个只读接口

- `GET /health`：返回模式（`tw_news_monitor` / `generic`）、新闻总数、正文总数、社群贴文总数、最新入库时间与探测到的能力。
- `GET /api/news/search?q=关键词&days=90&limit=10`：用于第 4 步「公开性审查」实时检索历史报道与政界/KOL 社群动态（客户端只发脱敏关键词）。
- `GET /api/news/hotspots?hours=72&limit=20`：用于「曝光方案设计」自动拉取近期高频热词、专题动向（民调/赌盘/选情）、政界/KOL 社群热点与代表头条。
