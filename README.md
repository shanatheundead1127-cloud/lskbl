# lskbl — DeepSeek 官方文档新模型监听托盘工具

轻量级 Windows 系统托盘后台程序（约 30 MB 内存，无命令行黑框），定时轮询 DeepSeek 官方中文文档的 `/news/` 索引与 `/updates` 更新日志，一旦有新模型发布或文档更新立刻弹出 Windows 原生通知。

## 功能特点
* **双源监听**：同时监控官方中文文档 `sitemap.xml`（新增新闻公告页）与 `updates` 更新日志页。
* **原生弹窗直达**：
  * 检测到新动态时弹出 **「大的来了！」**，点击通知或按钮直接在浏览器打开对应官方页面。
  * 官网连续访问失败或程序异常崩溃时弹出 **「大的要来了？」**，并附带日志快捷入口。
* **严格去重不刷屏**：
  * 每条新公告/更新日志写入本地 `state.json`，绝不重复提醒。
  * 官网故障/崩溃期间同一轮故障仅弹窗提醒 **1 次**（状态持久化到本地，重启也不重复弹），直到恢复正常后才重置。
* **轻量托盘常驻 & 开机自启动**：支持右键菜单「立即检查 / 打开更新日志 / 测试通知 / 开机自启动 / 退出」，写入 `HKCU\...\Run` 无需管理员权限。

## 安装与运行
1. 安装 Python 3.10+（Windows）
2. 安装依赖：
   ```powershell
   pip install -r requirements.txt
   ```
3. 启动监听：
   * 直接双击 `start.bat` 或 `deepseek_watcher.pyw` 即可静默启动到系统托盘。
   * 命令行可选参数：
     * `python deepseek_watcher.pyw --enable-autostart`（开启开机自启动）
     * `python deepseek_watcher.pyw --disable-autostart`（关闭开机自启动）
     * `python deepseek_watcher.pyw --check-once`（执行一次检查并输出结果）
     * `python deepseek_watcher.pyw --test-notify`（发送一条测试弹窗）

## 自定义弹窗标题
想把弹窗大字改成你自己的文案（比如 `梁圣开播了！`），无需修改代码：

1. 直接编辑同目录下的 `config.json`（或**右键点击右下角托盘 DS 图标 -> 打开配置文件**）。
2. 修改以下两个字段并保存：
   ```json
   {
     "update_title": "大的来了！",
     "failure_title": "大的要来了？"
   }
   ```
   * `update_title`：检测到官方新模型 / 文档更新时的弹窗主标题
   * `failure_title`：官网连续访问失败或程序崩溃时的弹窗主标题
3. 保存后**无需重启程序**，下一次检查或点击托盘菜单「测试弹窗通知」时会自动生效。

## 配置文件 (`config.json`)
| 配置项 | 默认值 | 说明 |
| --- | --- | --- |
| `check_interval_seconds` | `300` | 检查间隔（秒），默认 5 分钟 |
| `request_timeout_seconds` | `15` | 单次请求超时时间（秒） |
| `alert_after_consecutive_failures` | `5` | 连续失败多少次后弹出异常提醒 |
| `update_title` | `"大的来了！"` | 检测到新动态时的弹窗主标题 |
| `failure_title` | `"大的要来了？"` | 连续访问失败或崩溃时的弹窗主标题 |
| `notify_on_startup` | `false` | 启动时是否弹出“已启动”提示 |
| `keyword_filter` | `[]` | 关键词过滤列表，留空表示官方所有更新都通知 |
