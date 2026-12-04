# Apple 出口自动恢复

服务器使用 `icloud-hme-egress-watchdog.timer` 自动启动检查。每次检查结束 30 秒后再检查，重启服务器后自动恢复运行。

检测对象是实际代理出口上的 Apple 登录、国际区 iCloud、中国区 iCloud 三个 HTTPS 接口，开启证书验证，不传账号、密码、Cookie 或验证码。接口返回未登录状态是预期响应。一次失败只记为异常，连续两次失败时逐个验证已配置的备用线路，切到通过全部检测的线路，再检查实际出口。线路正常时不会主动换回优先节点，减少登录中途换 IP。

如果连续三次失败且没有能恢复连接的备用线路，会先校验代理配置，再重启专用代理服务；最多每 10 分钟重启一次。不会重启工作台，不会改账号、库存或密码，也不会自动重放验证码及业务请求。原有代理内部 fallback 检查继续启用。

所有备用线路都不可用、服务商停服或 Apple 自身故障时，自动修复仍有边界：脚本会记录不可用状态并持续检测，不会购买服务、下载未知代理或无限重启。添加新的自有线路后，需同步更新代理组和 watchdog 的节点列表。

部署路径：

- 脚本：`/opt/icloud-hme-main/ops/egress_watchdog.py`
- 私有配置：`/etc/icloud-hme-egress/watchdog.json`，包含本机控制接口密钥和允许使用的节点列表，权限 600
- 控制接口：`127.0.0.1:19092`，要求 Bearer 密钥；不要公开端口
- 状态：`/var/lib/icloud-hme-egress-watchdog/state.json`
- 故障与恢复记录：`journalctl -u icloud-hme-egress-watchdog.service`

停用：`systemctl disable --now icloud-hme-egress-watchdog.timer`。维护代理配置之前应先停用 timer 并等待 oneshot 服务结束，完成维护后重新启用。无需改变工作台的 `ICLOUD_PROXY_URL`。

Mihomo 控制接口的 `delay` HTTP 200 本身不保证目标状态码符合要求，因此脚本还检查每个 URL 的 `extra[url].alive`。实现依据：[控制接口](https://github.com/MetaCubeX/mihomo/blob/Meta/hub/route/proxies.go)、[URL 检测](https://github.com/MetaCubeX/mihomo/blob/Meta/adapter/adapter.go)、[fallback 选择](https://github.com/MetaCubeX/mihomo/blob/Meta/adapter/outboundgroup/fallback.go)。部署前在独立进程验证当前服务器版本的这些行为。
