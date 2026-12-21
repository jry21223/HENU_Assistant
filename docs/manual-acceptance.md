# 手动验收

在目标分支运行。编译命令见该分支 CI。

```bash
git rev-parse HEAD
.venv/bin/python --version
.venv/bin/python -m pip check
.venv/bin/python -m pytest -q
```

- `main`｜检查 README 图片和三个交付入口。
- LangBot｜`.venv/bin/lbp build`。核对包版本，安装到测试宿主，确认插件初始化、QQ 私聊实收。按改动检查绑定状态、群聊范围、分页、文字回退和补发。
- MCP｜`.venv/bin/python mcp_server.py --transport stdio`。用客户端列出工具，调用 `system_status` 和本次变更的只读工具。HTTP 形态补测鉴权和工具调用。
- Agent Skill｜`.venv/bin/python henu_cli.py system_status`。让 Agent 调用一次本分支的只读工具，核对参数和结果。

## 查电

登录态用权限 `0600` 的私有文件，放在 Git 未跟踪的可写目录。QQ 私聊发 `电费 <授权宿舍>`。用下方命令直查客户端。

```bash
printf '%s\n' '<授权宿舍>' |
  .venv/bin/python -m campus_core.electricity_client --context "$HENU_ELECTRICITY_CONTEXT"
```

连写和分写应命中同一宿舍，双表和单表应与完美校园同一时段的表型、读数和单位一致。歧义时核对候选楼层，越权时确认无读数。用测试实例验证续期、部分失败、排队和补发，检查已读电量保留、原会话送达和去重。[查电实测](electricity-readonly-verification.md) · [QQ 真机验收](qq-live-acceptance-20261019.md)

## 记录

记录时间、分支、完整 commit、版本、入口、预期、实测和脱敏证据。标记通过、失败、受阻、未测或跳过，分开记录 CI、部署和 QQ 实收。发版前检查源码、日志和包内的凭据与个人缓存。正式写操作单独授权。
