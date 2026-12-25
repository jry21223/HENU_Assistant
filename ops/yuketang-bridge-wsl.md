# WSL 自建雨课堂 Bridge 与自动接管适配部署说明

本目录新增的 `yuketang_bridge/` 是一个兼容 `henu_plugin/bridge_client.py`（`henu-bridge-v1:` AES-256-GCM 信封协议）的自建 Bridge 服务，可部署在 WSL2 本机并配合上游 `https://github.com/thuhollow2/yuketang` 使用。

## 已提供能力

1. 兼容现有 6 个加密端点：
   - `POST /v1/config`（自动将插件配置映射为 `thuhollow2/yuketang` 的 `config.json`）
   - `POST /v1/status`（返回 `daemon_wired`、`daemon.openids`、`daemon.age_s`、`config_hash`、`leases`、`tasks`、`capabilities`）
   - `POST /v1/login/start`、`POST /v1/login/password`、`POST /v1/login/result`、`POST /v1/logout`
2. 新增互斥租约与任务回执端点（已同步扩展到 `henu_plugin/bridge_client.py`）：
   - `POST /v1/lease/acquire` / `POST /v1/lease/release`：按 `(openid, assessment_type, classroom_id, assessment_id)` 排他加锁，防止双端并发写入或互踢登录态
   - `POST /v1/task/submit`：幂等创建自动接管任务（强制 `auto_submit=false`，仅保存草稿）
   - `POST /v1/task/status`：查询任务进度、`saved_count`、`submission_state` 和官方核验回执
   - `POST /v1/task/update`：执行器持匹配且未过期的 `lease_id` 上报进度与回执；已标记 `submitted` 的任务禁止回退覆盖
3. 健康检查：`GET /healthz`

## WSL 启动步骤

```bash
chmod +x ops/run-yuketang-bridge.sh
export HENU_BRIDGE_SECRET="$(openssl rand -hex 32)"
# 可选：指定 thuhollow2/yuketang 目录，Bridge 会自动导出 config.json
# export YUKETANG_DAEMON_DIR=/path/to/thuhollow2-yuketang
./ops/run-yuketang-bridge.sh
```

验证本机健康检查：

```bash
curl -s http://127.0.0.1:8788/healthz
```

## 公网 HTTPS 暴露（给线上 `langbot.metaview.top` 连接）

`henu_plugin/bridge_client.py` 强制要求 `HENU_BRIDGE_URL` 为**无认证参数的 HTTPS 地址**。在 WSL 上建议使用 Cloudflare Tunnel 或 Caddy 做 TLS 终止并转发到 `http://127.0.0.1:8788`，然后在线上 LangBot 插件环境变量配置：

- `HENU_BRIDGE_URL=https://<你的桥域名>`
- `HENU_BRIDGE_SECRET=<与 WSL 上完全相同的密钥>`

## 已知边界

- 上游 `thuhollow2/yuketang` 只覆盖 `actype=5` 考试（`examination.xuetangx.com`），不包含 `type=4` 测验（`studentQuiz_web`）自动答题逻辑。
- 本自建 Bridge 未内置无头浏览器验证码突破；`/v1/login/*` 返回 `pending` 状态，需由登录器写入有效会话。
- 在配置并验证公网 HTTPS 隧道与密钥前，不要修改或覆盖线上 `metaview` 容器现有的 `HENU_BRIDGE_URL`。
