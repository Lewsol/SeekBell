# SeekBell

SeekBell 是独立的 NodeSeek 新帖关键词订阅工具。管理台负责规则和渠道配置，后台工作进程轮询官方 RSS 并发送通知。两者使用同一个 SQLite 数据库和独立的 Compose 数据卷。

## 部署

需要 Docker 和 Docker Compose v2。在项目目录执行：

```bash
cp .env.example .env
chmod 600 .env
openssl rand -hex 24
```

把生成的密码填入 `.env` 的 `SEEKBELL_ADMIN_PASSWORD`，然后启动：

```bash
docker compose up -d --build
docker compose ps
```

默认访问 [http://127.0.0.1:8765](http://127.0.0.1:8765)。远程部署时，可以在本地运行 `ssh -L 8765:127.0.0.1:8765 user@server` 后打开同一地址。配置 HTTPS 反向代理时，将流量转发到宿主机的管理端口，并在 `.env` 中设置 `SEEKBELL_SECURE_COOKIE=1`。

| 环境变量 | 用途 |
| --- | --- |
| `SEEKBELL_ADMIN_PASSWORD` | 管理台密码，必填 |
| `SEEKBELL_HOST_PORT` | 宿主机管理端口，默认 8765 |
| `SEEKBELL_POLL_SECONDS` | RSS 轮询间隔，默认 60 秒，可设为 15–3600 秒 |
| `SEEKBELL_SECURE_COOKIE` | 使用 HTTPS 管理台时设为 `1`，默认 `0` |

## 配置

在「通知渠道」中创建渠道，保存后点击「发送测试」。再到「订阅规则」创建规则并勾选所需渠道。

| 渠道 | 所需配置 |
| --- | --- |
| Telegram | Bot Token、数字 Chat ID 或 `@频道名`。机器人需具有向目标发送消息的权限。 |
| 企业微信 | 企业微信群机器人提供的 HTTPS Webhook 地址。 |
| 邮件 | SMTP 主机、端口、连接方式、发件人与收件人。按邮件服务商要求填写用户名和密码或应用专用密码。 |
| 飞书 / Lark | 自定义机器人的 HTTPS Webhook。机器人启用了签名校验时填写签名密钥。启用了关键词校验时，可以使用每条消息都包含的「命中规则」。 |
| 自定义 Webhook | 任意 HTTPS Webhook 地址，可选 `POST`（默认）或 `GET`，返回 `2xx` 视为成功，支持在编辑弹窗中保存前直接测试。可选填自定义 HTTP 请求头（每行 `Header-Name: Value`，按密钥隐藏）和自定义 JSON 对象模板。`POST` 留空模板发送包含 `event`、`title`、`text`、`url`、`boards`、`rule_names`、`timestamp`、`time_utc`、`time_bj` 的默认 JSON；`GET` 可直接在地址路径/参数中嵌入占位符（自动 URL 编码），或留空由系统附加查询参数/按 JSON 模板映射查询参数。可用占位符：`{{title}}`、`{{text}}`、`{{url}}`、`{{boards}}`、`{{rules}}`、`{{event}}`、`{{timestamp}}`、`{{time_utc}}`、`{{time_bj}}`。 |

- 关键词用换行、逗号或两侧带空格的 `+` 分隔。每个关键词都必须出现在标题或 RSS 摘要中，例如标题含 `DMIT` 且摘要含 `Corona`。匹配规则为忽略大小写的子串匹配。
- 任意屏蔽词出现在标题或摘要中时，该规则跳过该帖子。版块多选按任一匹配，留空匹配全部版块。
- 第一次成功检查只登记 RSS 已有的帖子。随后按帖子 GUID 去重，规则新建或重新启用时，按 RSS 发布时间跳过启用前的帖子。去重记录会跨重启保留。
- 同一帖子命中多条规则时，每个所选渠道接收一条合并通知。消息包含标题、版块、命中规则和原帖链接。极长的文本按渠道限制截短，投递记录保留完整规则列表。
- RSS 失败后自动退避重试。规则页显示最近检查时间、最近错误和上次成功时间。官方 RSS 只提供近期帖子，超出源站保留窗口的帖子无法补拉。
- 投递记录显示渠道接受、拒绝或结果未确认。发送中断时远端可能已经收到，因此结果未确认的消息不会被自动重发。

## NodeSeek 账号通知

SeekBell 可以把自己的 NodeSeek 私信提醒和 @ 提醒转发到已有渠道。两种通知可分别启停。

1. 安装 Tampermonkey。在 SeekBell 的「账号通知」填写 NodeSeek 数字 UID，选择通知类型和接收渠道并保存。UID 是账号个人主页 `/space/12345` 末尾的数字。
2. 在同一页下载配对脚本。在 Tampermonkey 的「实用工具」中导入下载的 `seekbell-nodeseek.user.js`。远程访问 SeekBell 时，通过平时使用的 HTTPS 管理地址下载。
3. 用该浏览器登录 NodeSeek，打开并保留 [NodeSeek 通知页](https://www.nodeseek.com/notification)。脚本每分钟读取一次，也可在 Tampermonkey 菜单点「立即检查 SeekBell 账号通知」。SeekBell 会显示最近成功检查和投递记录。

关闭通知页、退出浏览器或电脑休眠时会暂停检查。恢复后，脚本会尝试读取通知列表中仍可访问的新提醒。配对只处理配对时间之后的事件，同一事件重复读取时只排队一次。

私信提醒包含发件人和会话链接，@ 提醒包含发件人、帖子标题和链接。浏览器自己使用 NodeSeek 登录会话。SeekBell 不接收 NodeSeek 密码、Cookie 或私信正文，也不会将消息标为已读。配对脚本含专用的提醒提交密钥，请仅在自己的浏览器安装。如果换了浏览器或管理地址，可以重新下载脚本使旧配对失效，或者在管理台解除配对。

## 升级和数据

更新项目文件后重新构建并启动：

```bash
docker compose up -d --build
```

规则、通知凭据、去重和投递记录保存在 `seekbell_seekbell-data` 数据卷中的 `seekbell.sqlite3`。应用更新和 `docker compose down` 会保留数据卷，`docker compose down -v` 会删除数据。请像保护通知凭据一样保护数据库和备份。

查看后台进程日志：

```bash
docker compose logs -f web worker
```

## 本地验证

测试使用 Python 3.12 标准库：

```bash
python3 -m unittest discover -s tests -v
```

测试覆盖 RSS 初始登记、组合词、屏蔽词、版块筛选、规则启停、重启去重、渠道合并、RSS 失败后恢复、各通知渠道的请求和 SMTP 投递、管理 API 的规则与渠道操作。真实账号的投递可在管理台通过「发送测试」验证。
