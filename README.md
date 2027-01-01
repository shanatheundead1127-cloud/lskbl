# lskbl — DeepSeek 官方文档 & 服务状态监听托盘工具

轻量级 Windows 系统托盘后台程序（约 30 MB 内存，无命令行黑框），定时轮询 DeepSeek 官方中文文档（`/news/` 与 `/updates`）以及官方服务状态页（`https://status.deepseek.com/`），一旦有新模型发布、服务异常或监听出错立刻弹出 Windows 原生通知。

## 三种通知场景（默认大标题）
| 触发场景 | 默认大标题 | 点击通知跳转 | 托盘图标提示 |
| --- | --- | --- | --- |
| 官方文档发布新模型 / 新增更新日志 (`api-docs.deepseek.com`) | **`大的来了！`** | 对应官方公告/更新页 | 右上角亮**绿点** |
| DeepSeek 官方服务状态异常 (`status.deepseek.com`) | **`大的要来了？`** | 官方状态页 | 右上角亮**橙点** |
| 本地脚本崩溃 / 解析不到内容 / 超时 / 5xx 连续报错 | **`什么来了？`** | 运行日志 `watcher.log` | 右上角亮**红点** |

## 严格去重机制（不刷屏）
* **文档更新**：每条新链接、新更新日志写入本地 `state.json`，同一个更新绝不重复提醒。
* **服务状态故障**：每个 `status.deepseek.com` 故障事件按事件 ID 写入 `state.json`，同一个故障持续期间**只弹 1 次**。
* **本地监听报错**：连续出错达到阈值（默认 5 次）时**只弹 1 次**并持久化标记到 `state.json`（期间即使重启电脑也不会重复弹），直到恢复正常后才重置。
* **本地脚本崩溃**：全局异常钩子带防重入锁，最多弹 1 次即退出。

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
     * `python deepseek_watcher.pyw --check-once`（执行一次检查并输出结果。已有实例运行时返回退出码 2，请使用托盘的“立即检查”）
     * `python deepseek_watcher.pyw --test-notify`（发送一条测试弹窗）

## 自定义弹窗标题
想把三种场景的弹窗大字改成你自己的文案（比如 `梁圣开播了！`），无需修改代码：

1. 直接编辑同目录下的 `config.json`（或**右键点击右下角托盘 DS 图标 -> 打开配置文件**）。
2. 修改以下三个字段并保存：
   ```json
   {
     "update_title": "大的来了！",
     "status_issue_title": "大的要来了？",
     "error_title": "什么来了？"
   }
   ```
   * `update_title`：官方文档发布新模型 / 更新日志时的弹窗大标题
   * `status_issue_title`：`https://status.deepseek.com/` 服务状态异常时的弹窗大标题
   * `error_title`：本地脚本崩溃 / 解析不到内容 / 超时 / 5xx 连续报错时的弹窗大标题
3. 保存后**无需重启程序**，下一次检查或点击托盘菜单「测试弹窗通知」时会自动生效。

## 配置文件 (`config.json`)
| 配置项 | 默认值 | 说明 |
| --- | --- | --- |
| `check_interval_seconds` | `300` | 检查间隔（秒），默认 5 分钟 |
| `request_timeout_seconds` | `15` | 单次请求超时时间（秒） |
| `alert_after_consecutive_failures` | `5` | 连续出错多少次后弹出异常提醒 |
| `update_title` | `"大的来了！"` | 检测到官方文档新动态时的弹窗主标题 |
| `status_issue_title` | `"大的要来了？"` | `status.deepseek.com` 服务异常时的弹窗主标题 |
| `error_title` | `"什么来了？"` | 本地崩溃 / 解析失败 / 超时 / 5xx 报错时的弹窗主标题 |
| `notify_on_startup` | `false` | 启动时是否弹出“已启动”提示 |
| `keyword_filter` | `[]` | 关键词过滤列表，留空表示官方所有文档更新都通知 |
| `status_url` | `"https://status.deepseek.com/"` | 官方服务状态页地址 |
