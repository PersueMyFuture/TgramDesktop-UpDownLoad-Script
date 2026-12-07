# Telegram 批量下载器

按会话或论坛话题批量下载 Telegram 媒体，自动根据上传时的 “📁 路径” 分隔消息重建目录结构。
基于 Telethon（MTProto），支持断点续传、多连接并行下载、按扩展名/大小/日期/消息 id 过滤。

## 特性

- 下载前默认导出 **目录树.md** 和 **清单.csv**（相对路径、字节、消息 id、类型），可先用 --dry-run 核对。
- 按 “📁” 标记重建多级目录；同名且大小一致的文件自动跳过。
- 顺序模式（`--parallel 1`）下大文件 1MiB 分块、多连接并行下载，失败自动回退单连接。
- 多文件并发（--parallel），每个文件独占一条连接；配合 TG_PROXIES 可让不同文件走不同代理。
- 支持按扩展名、体积、日期、消息 id/区间过滤。
- 支持论坛全部话题、按话题标题分目录。
- 可选下载完成后自动关机（--shutdown）；有失败项时不会关机。
- 支持 MTProxy（Fake-TLS）、SOCKS5、HTTP 代理；可配置多个代理，每条并发连接绑定一个。

## 环境

- Python 3.9+
- 仓库自带 vendor/，**无需 pip install**；用 run.sh / run.bat 启动。
- 或者 pip install -r requirements.txt 后直接运行 tg_download.py。

## 首次配置

方式 A：交互式向导（推荐）

    ./run.sh --setup

向导会询问 api_id / api_hash（在 https://my.telegram.org → API development tools 申请）、
目标会话、话题、下载目录、单代理或多代理池、连接数/并发数和手机号，保存到 config.json（权限 0600），下次自动读取。

方式 B：环境变量

    export TG_API_ID=123456
    export TG_API_HASH=0123456789abcdef0123456789abcdef
    export TG_PHONE='+8613800138000'

第一次运行会提示输入手机号和验证码；登录成功后 session 保存在 session/download.session。

> session 等同于账号登录态，**不要提交到 Git、不要发给别人**。.gitignore 已默认忽略。

## 用法

    # 首次配置
    ./run.sh --setup

    # 先看会下载什么（不下载，但会导出目录树和清单）
    ./run.sh --chat -1001234567890 --topic 12345 --dest ./downloads --dry-run

    # 正式下载
    ./run.sh --chat -1001234567890 --topic 12345 --dest ./downloads

    # 直接给带话题的消息链接
    ./run.sh --chat https://t.me/c/1234567890/12345 --dest ./downloads

    # 下载自己的收藏夹
    ./run.sh --chat me --dest ./saved

    # 只下视频、且大于 100MB
    ./run.sh --chat -1001234567890 --topic 12345 --dest ./videos --ext mp4 --min-size 100M

    # 按时间（可精确到秒，按本机时区）
    ./run.sh --chat @channel --dest ./photos --since "2024-06-30 14:30" --until "2024-06-30 18:00"

    # 按消息 id：区间或不连续 id
    ./run.sh --chat -1001234567890 --topic 12345 --dest ./out --ids 100,200-300

    # 收藏夹没有公开链接：先列出消息 id
    ./run.sh --chat me --dry-run --show-ids

    # 全自动：先导出目录树+清单，下完关机
    ./run.sh --chat -1001234567890 --topic 12345 --dest ./downloads --yes --shutdown

    # MTProxy（Fake-TLS），可直接粘 t.me/proxy 链接
    ./run.sh --chat me --dest ./out \
      --proxy 'https://t.me/proxy?server=proxy.example.com&port=443&secret=0123456789abcdef0123456789abcdef'

    # 多个代理 + 多文件并发：每条连接轮询绑定一个代理，最多 2 个文件同时下
    TG_PROXIES='proxy1.example.com:443:0123456789abcdef0123456789abcdef:www.microsoft.com;socks5://user:pass@127.0.0.1:1080' \
      ./run.sh --chat -1001234567890 --topic 12345 --dest ./downloads --parallel 2

## 配置项

优先级：**命令行 > 环境变量 > config.json > 默认值**。

| 环境变量 | 命令行 | 含义 | 默认 |
|---|---|---|---|
| TG_API_ID | — | Telegram api_id（必填） | 无 |
| TG_API_HASH | — | Telegram api_hash（必填） | 无 |
| TG_SESSION | — | session 文件路径 | ./session/download |
| TG_CHAT | --chat / 位置参数 | @username、t.me 链接、-100xxxxxxxxxx、me | 无（必填） |
| TG_TOPIC | --topic | 论坛话题 id；留空=整个会话 | 空 |
| TG_DEST | --dest | 下载目录 | ./downloads |
| TG_EXT | --ext | 只下载这些扩展名，逗号分隔 | 空=全部媒体 |
| TG_MIN_SIZE | --min-size | 最小体积，支持 100K/10M/1G | 0 |
| TG_MAX_SIZE | --max-size | 最大体积，0=不限 | 0 |
| TG_SINCE | --since | 起始时间 YYYY-MM-DD [HH:MM[:SS]] | 空 |
| TG_UNTIL | --until | 结束时间；只写日期=含当天 | 空 |
| TG_MIN_ID | --min-id | 消息 id ≥ 此值 | 0 |
| TG_MAX_ID | --max-id | 消息 id ≤ 此值 | 0 |
| TG_IDS | --ids | 精确 id/区间，如 100-200,305 | 空 |
| TG_SHOW_IDS | --show-ids | 1=清单显示消息 id | 0 |
| TG_LIMIT | --limit | 最多下载文件数，0=不限 | 0 |
| TG_SAVE_TEXT | --save-text | 1=普通文本也存成 .txt | 0 |
| TG_FLAT | --flat | 1=忽略 📁 标记，全部平铺 | 0 |
| TG_ALL_TOPICS | --all-topics | 1=下载全部话题 | 0 |
| TG_TOPIC_DIRS | --no-topic-dirs 取反 | 0=不建话题标题目录 | 1 |
| TG_TREE_FILE | --tree-file | 目录树保存路径 | 空=下载目录/目录树.md |
| TG_TREE | --no-tree 取反 | 1=默认导出目录树 | 1 |
| TG_MANIFEST | --no-manifest 取反 | 1=默认导出清单 CSV | 1 |
| TG_SHUTDOWN | --shutdown | 1=全部成功后自动关机 | 0 |
| TG_SHUTDOWN_DELAY | — | 关机倒计时秒数 | 30 |
| TG_SHUTDOWN_CMD | — | 关机命令 | systemctl poweroff |
| TG_PROXIES | --proxies | 多代理，换行或分号分隔；每条连接绑定一个 | 空 |
| TG_PROXY | --proxy | 单代理 MTProxy：host:port:secret[:sni] 或 t.me/proxy 链接 | 空=直连 |
| TG_PROXY_HOST / PORT / SECRET / SNI | — | 拆分设置 MTProxy，SNI 默认 www.microsoft.com | 空 / 0 / 空 / 通用值 |
| TG_SOCKS | --socks | SOCKS5：host:port[:user:pass] | 空 |
| TG_CONNS | --conns | 连接池大小；只给代理池时=代理数，1=单连接 | 4 |
| TG_PARALLEL | --parallel | 同时下载的文件数；0=自动（有代理池=代理数，否则 1） | 0 |
| TG_PIECE | — | 并行分块大小（字节） | 1 MiB |
| TG_BIG_THRESHOLD | — | 超过此体积才并行（字节） | 20 MiB |
| TG_CONFIG | — | 配置文件路径 | ./config.json |
| TG_RETRY | — | 单文件失败重试次数 | 5 |
| TG_CONNECT_RETRIES | — | 连接失败重试次数 | 6 |
| TG_PHONE | — | 登录时默认手机号 | 空 |

## 目录重建规则

1. 上传工具会在每个目录前发一条 “📁 相对/路径”；下载时遇到它就切换当前子目录。
2. 文件名取 Telegram 文档的原始文件名；Windows 非法字符替换为下划线，剔除 .. 和绝对路径。
3. 同名文件若已存在且字节数一致，视为已下载并跳过；大小不同则存成 “原名 (消息id).扩展名”。
4. 没有文件名的图片按 “日期_时分秒_消息id.jpg” 命名。
5. 用 --ids / --min-id / --max-id 精确挑消息时，如果范围没包含对应的 📁 标记，文件会落到上一层目录；要保留结构就把标记消息的 id 一起带上。

## 断点续传与进度

- 先写 “文件名.part”，完整写完才改名，中途断开不会留下看起来完整的半文件。
- 重跑同一条命令：已存在且大小一致的文件自动跳过，.part 重新下载。
- 终端两行显示：当前文件 + 单行进度条；完成记录独立成行。
- --parallel>1 时显示一行聚合进度（完成数/总数、总速度、ETA、活跃文件数），不再显示单个文件进度条。
- 输出重定向到日志时，自动改为每 5 秒打印一行。

## 常见问题

- **缺少 API 凭据**：运行 ./run.sh --setup，或设置 TG_API_ID / TG_API_HASH。
- **无法连接**：直连被墙时用 MTProxy 或 SOCKS5；换线路后重跑即可续传。
- **下载速度慢**：单连接常被限速。单个大文件用 `--parallel 1 --conns N` 分块并行；`--parallel>1` 时按文件并发、不会对单个大文件分块，多个文件可用 `--proxies` 把连接分散到不同线路。也受账号总限速与线路限制。
- **多代理注意**：同一 session 的 auth key 经不同出口 IP 并发连接，可能触发 Telegram AuthKeyDuplicated 并使 session 失效；首次先小文件验证，生产建议不同出口用独立账号/session。
- **找不到消息 id**：先用 --dry-run --show-ids 列出；群/频道链接 t.me/c/.../123 末尾数字是消息 id，话题链接末尾是话题根 id。
- **论坛话题下载不完整**：确认 --topic 用的是话题根消息 id；或用 --all-topics。

## 安全

- session/、config.json 已在 .gitignore 中，请勿提交或分享。
- 只下载你有权访问和保存的内容，并遵守 Telegram 服务条款与当地法律。
