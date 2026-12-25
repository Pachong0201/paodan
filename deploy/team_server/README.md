# 报社局域网多人协同模式部署指南（V6.0）

「报社爆料筛选操作台」采用**双形态同源架构**：
1. **单机桌面版（Windows `.exe`）**：个人双击即用，仅监听本机 `127.0.0.1`，适合单人离线审稿。
2. **局域网协同版（Team Server）**：同一套代码，启用 `PAODAN_TEAM_MODE=1` 部署在报社内网一台常开主机/NAS/服务器上，全组编辑通过浏览器共同访问同一份数据库。

## 协同模式核心能力
- **轻量编辑署名**：点击页面右上角「编辑：xxx」即可设置自己的署名（保存在浏览器 Cookie）。
- **防撞车认领锁**：在第 3 步「人工复核」或「阅读原文」页面点击「认领审阅」，其他人会立即看到 `🔒 某某审阅中` 标记，避免多名编辑重复核查同一封爆料；支持显式确认接管与释放。
- **审稿流转审计**：复核状态变更、公开性判定、认领与释放都会自动记入 `review_audit_logs`，在原文页右侧可追溯全部流转记录。
- **同一套安全边界**：继续保留 CSRF 防护与只读附件预览安全头，不暴露发件人原始地址给列表页。

## 方式 A：直接用 Python 启动（Linux / macOS / Windows 内网主机）
```bash
chmod +x deploy/team_server/start_team_server.sh
PAODAN_HOST=0.0.0.0 PAODAN_PORT=8765 ./deploy/team_server/start_team_server.sh
```
同局域网同事在浏览器访问：`http://<内网主机IP>:8765`

## 方式 B：Docker 一键部署
```bash
docker build -f deploy/team_server/Dockerfile -t paodan-team:v6 .
docker run -d --name paodan-team \
  -p 8765:8765 \
  -v /srv/paodan-data:/data \
  --restart unless-stopped \
  paodan-team:v6
```

> **安全提醒**：协同模式默认无账号密码登录（仅轻量编辑署名），请务必仅部署在报社局域网或 VPN 内网中，或在前置 Nginx / Caddy 上开启内网 Basic Auth / IP 白名单，**切勿直接裸奔暴露到公网**。
