# 本机 CardBI 临时外网访问

用户已授权通过 Cloudflare Quick Tunnel 提供可查看／生成报告、发起采集的入口，并授权其处理入口流量。所有访问者使用独立网关账号；采集仍由本机后端使用已登录的 cardbi-v220 执行。

## 当前入口

- 访问地址保存在 `raw/local-validation/remote-runtime/runtime.json` 的 `url` 字段；不要把临时域名写入前端配置。
- 登录用户名为 `cardbi-remote`。密码保存在同目录 `credentials.json` 的 `password` 字段，仅当前 Windows 用户和 SYSTEM 可读。通过可信渠道向需要使用的人提供地址和登录信息；不要提交凭证文件。
- 浏览器打开 HTTPS 地址，输入网关账号和密码，再在看板选择报告或采集。此账号与 SmartBI 账号不同。
- 本机入口仍为 http://127.0.0.1:5173/ ，无需网关登录。
- 外网入口提供构建后的前端，修改页面后需要重新运行前端构建。

## 启动

前提：MySQL、本机后端 127.0.0.1:8092 已运行，SmartBI CLI 采集前已登录。无需另启 Worker。首次准备网关依赖和页面：

```powershell
Set-Location D:\Projects\CardBI
.\.venv\Scripts\python.exe -m pip install -e ".[remote]"
npm.cmd --prefix frontend run build
```

Cloudflare 工具位于项目专属 `raw/tools/cloudflared/cloudflared.exe`，本次从官方 GitHub 下载并核对发布摘要，信息保存在旁边的 `artifact.json`。此文件没有安装为系统服务。复制项目时工具和登录密码不会随 Git 复制，应从[官方下载页](https://developers.cloudflare.com/tunnel/downloads/)重新准备工具并生成独立凭证。

```powershell
.\.venv\Scripts\python.exe .\ops\local-validation\start-remote-access.py
```

脚本先确认后端、构建文件和登录保护，再启动隧道。成功输出 `REMOTE_HTTPS_READY` 和实际地址。命令返回后网关与隧道继续后台运行。已运行时不要重复启动；需要重启则先执行关闭命令。

分步排查支持 `--gateway-only`（仅启动本机网关）和 `--tunnel-only`（已启动网关后单独连接隧道）。诊断日志位于上述专属运行目录，请勿分享原始凭证文件。

## 关闭与边界

```powershell
powershell.exe -NoProfile -ExecutionPolicy Bypass -File .\ops\local-validation\stop-remote-access.ps1
```

关闭脚本校验进程路径后仅停止本项目网关、隧道，不停止后端、MySQL或正在执行的采集。可附加 `-WhatIf` 预览。若进程标识已被其他进程复用，脚本拒绝停止。

本机必须保持联网、唤醒，且后端、数据库、网关、隧道持续运行。隧道重启后地址可能变化；这是[Cloudflare 临时隧道](https://developers.cloudflare.com/tunnel/get-started/quick-tunnels/)，没有固定域名或可用性承诺。

网关和后端均只监听本机，MySQL不对外开放；无需路由器映射或开放数据库防火墙端口。该共享账号具有查看和发起采集的完整权限，当前不提供多人分权。Basic 登录由浏览器保存；结束访问可关闭浏览器的私密窗口。需撤销共享密码时，关闭入口，删除本项目专属 credentials.json，重新启动生成新密码。

## 本轮验收

网关模拟上游测试 37 项通过，1 项因 Windows 符号链接权限跳过；Ruff、mypy通过。实际公网 HTTPS 检查 10 项通过，包括未登录401、页面和资源200、API读取200、跨站及协议不符403、无效报告请求422。任务状态未改变，没有发起真实 SmartBI 采集。结果记录在 `raw/local-validation/remote-runtime/verification.json`。
