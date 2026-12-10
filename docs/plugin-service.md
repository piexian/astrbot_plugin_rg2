# 查询游戏插件的运行状态

其他插件可以在 AstrBot 4.30.4 或更高版本中获取 `rg2-status` 服务：

```python
service = await context.service.require("piexian/astrbot_plugin_rg2", "rg2-status", timeout=0)
status = await service.get_status()
```

`version` 是插件版本，`instance_id` 在插件重新加载时改变。`qqoffice_available` 表示内置 QQ 所需的两个扩展服务是否都已注册；NapCat 和独立 QQ V2 不使用这个值。

如果游戏插件没有启用，`require(..., timeout=0)` 会立即抛出 `astrbot.api.star.ServiceUnavailableError`。插件重载后，旧句柄也会抛出这个异常；下次查询时重新获取服务即可。
