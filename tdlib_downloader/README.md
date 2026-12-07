# TDLib 批量下载器

可选的 TDLib 下载引擎，和 downloader/tg_download.py 使用同一套“📁 路径”目录标记与状态文件思路，适合：

- 按论坛话题下载，TDLib 的 message_thread_id 由脚本自动换算；
- 可用 --parallel N 同时下载多个文件（默认 1，最大 16）；
- 想用 TDLib 自己的下载调度，而不是 Telethon 的分块下载；
- 需要按原目录结构恢复，并保留 Telegram 文档的原文件名；
- 下载前先导出目录树/CSV 清单，全部成功后再自动关机。

它不是 downloader 的替代品：downloader 零 pip 依赖、支持单文件多连接和 SOCKS5，功能更完整。TDLib 版本保留下载主链路：递归枚举、目录重建、原名原字节、断点续传、目录树/清单、失败不关机，并支持用 --parallel 同时下载多个文件。

## 环境

- Python 3.9+
- Linux x86_64：aiotdlib 提供预编译 wheel；macOS / Windows / ARM 通常需要自行构建 TDLib
- 需要联网安装 aiotdlib；仓库不自带 TDLib 二进制
- 默认使用 aiotdlib wheel 自带的 libtdjson（TDLib 1.8.46）；也可以指向自己编译的 TDLib，不需要替换 wheel 文件

安装：

    python3 -m venv .venv
    . .venv/bin/activate
    python3 -m pip install -r requirements.txt

### 使用自编译 TDLib（可选）

默认的 TDLib 1.8.46 来自 aiotdlib wheel。推荐自编译同版本 1.8.46，用 `TG_TDLIB_LIB` 或 `--tdlib-lib` 指定 `libtdjson.so`：

    export TG_TDLIB_LIB="$HOME/tdlib_build/td146/tdlib146/lib/libtdjson.so"
    ./run.sh --chat -1001234567890 --topic 12345 --dest ./downloads

    # 或只给本次命令
    ./run.sh --tdlib-lib "$HOME/tdlib_build/td146/tdlib146/lib/libtdjson.so" \
      --chat me --dest ./saved

完整构建步骤（官方页面、无 root 的 micromamba 工具链、CMake 参数、验证命令）见仓库根目录 [README.md 的“自编译 TDLib（可选）”](../README.md#自编译-tdlib可选)。启动日志会打印 `TDLib 二进制: ...`，可确认实际加载的是自编译库还是 wheel 自带库。

**版本必须与 aiotdlib 0.27.6 匹配：TDLib 1.8.46（commit `d266c7c5fdd9d121ba951cf9885b6eb70d262063`）。** 本仓库已用自编译 1.8.46 完成真实下载/回读闭环。TDLib 1.8.71 与 aiotdlib 0.27.6 不兼容：`Message.message_thread_id` 被移除、`sendMessage` 改用 `topic_id`、新增 update 也无法解析，不要用于这两个工具。不要用新 TDLib 打开旧版本正在使用的 `tdlib_data/`；升级前先停进程并备份。

如果加载 libtdjson 时报缺少 libc++.so.1 或 libunwind.so.1，按发行版安装运行库。Debian/Ubuntu 可试：

    sudo apt install libc++1 libc++abi1 libunwind-19

包名可能随版本变化；可以先看缺什么：

    python3 - <<'PY'
    import aiotdlib, os
    p = os.path.join(os.path.dirname(aiotdlib.__file__), "tdlib", "libtdjson_linux_amd64.so")
    print(p)
    PY
    ldd <上面打印的路径>

## 首次配置

1. 申请 API 凭据：https://my.telegram.org → API development tools。
2. 设置环境变量：

        export TG_API_ID=123456
        export TG_API_HASH=0123456789abcdef0123456789abcdef
        export TG_PHONE='+8613800138000'
        # 有 2FA 时：
        export TG_2FA='your-2fa-password'

3. 第一次运行会在终端询问验证码；登录成功后 TDLib 数据库保存在 tdlib_data/，之后免登录。

无人值守时，可把验证码写进文件并设置 TG_CODE_FILE：

    echo 12345 > code.txt
    export TG_CODE_FILE="$PWD/code.txt"

> TDLib 数据库和 Telethon session 是两套登录态，不能互相复制。
> TDLib 数据库同一时间只能被一个 TDLib 进程使用。上传器正在运行时，下载器必须使用另一个 --data-dir 并单独登录一次；不要复制正在运行的数据库目录，复制出来的库可能提示 database disk image is malformed。

## 论坛话题：topic 与 TDLib 消息 id

命令行里的 --topic 填 Telegram 服务端的“话题根消息 id”，和 t.me/c/.../123 的最后一段一致；脚本内部换算：

    TDLib message_thread_id = topic_root_message_id * 1048576  (即 << 20)

例如话题根消息 id 是 5426，则 TDLib thread id 是 5689573376。

TDLib 返回的 Message.id 也是左移 20 位后的值。为了让 --ids / --min-id / --max-id 和 Telegram 客户端里看到的消息 id 一致，脚本对外统一使用服务器消息 id：

- --ids 100-200,305 里的 100、200、305 都是服务器消息 id；
- --show-ids 打印的也是服务器消息 id；
- CSV 清单、断点状态里的消息 id 同样是服务器消息 id。

## 用法

    # 只看清单并打印，不下载
    ./run.sh --chat -1001234567890 --topic 12345 --dest ./downloads --tree

    # 清单写入文件
    ./run.sh --chat -1001234567890 --topic 12345 --dest ./downloads       --tree-file ./topic-12345.md

    # 只枚举、导出目录树/清单，不下载
    ./run.sh --chat -1001234567890 --topic 12345 --dest ./downloads --dry-run

    # 下载整个话题
    ./run.sh --chat -1001234567890 --topic 12345 --dest ./downloads

    # 只下载指定消息 id
    ./run.sh --chat -1001234567890 --topic 12345 --dest ./downloads --ids 100,200-300

    # 按时间/扩展名/大小过滤
    ./run.sh --chat -1001234567890 --topic 12345 --dest ./downloads       --since '2026-01-01' --until '2026-02-01 23:59:59'       --ext jpg,mp4 --min-size 1M

    # 忽略目录标记，全部平铺
    ./run.sh --chat -1001234567890 --topic 12345 --dest ./downloads --flat

    # 同时下载 4 个文件（默认 1，最大 16）
    ./run.sh --chat -1001234567890 --topic 12345 --dest ./downloads --parallel 4

    # 自动化：不再确认，全部成功后关机
    ./run.sh --chat -1001234567890 --topic 12345 --dest ./downloads       --yes --shutdown

    # 从 t.me 链接直接解析会话和话题
    ./run.sh --chat 'https://t.me/c/1234567890/5426' --dest ./downloads

## 配置项

优先级：命令行 > 环境变量 > 脚本默认值。

| 环境变量 | 命令行 | 含义 | 默认 |
|---|---|---|---|
| TG_CHAT | --chat | 数字 id、@username、t.me/... 或 me | 无 |
| TG_TOPIC | --topic | 论坛话题根消息 id；留空=主区 | 0 |
| TG_DEST | --dest | 下载目录 | 无 |
| TG_TDLIB_DATA | --data-dir | TDLib 数据库目录（必须独占） | 本目录/tdlib_data |
| TG_TDLIB_LIB | --tdlib-lib | 自编译 libtdjson.so 路径；留空=aiotdlib 自带 1.8.46 | 空 |
| TG_STATE | --state | 断点续传状态 JSONL | 本目录/download_state.jsonl |
| TG_API_ID | — | Telegram api_id（必填） | 无 |
| TG_API_HASH | — | Telegram api_hash（必填） | 无 |
| TG_PHONE | --phone | 首次登录手机号（含区号） | 无 |
| TG_2FA | — | 2FA 密码；不设则登录时询问 | 空 |
| TG_CODE_FILE | --code-file | 从文件轮询验证码，适合无人值守 | 空 |
| TG_EXT | --ext | 扩展名过滤，逗号分隔，如 jpg,mp4 | 空=全部 |
| TG_MIN_SIZE | --min-size | 最小体积，如 1M | 0 |
| TG_MAX_SIZE | --max-size | 最大体积 | 0 |
| TG_SINCE | --since | 起始时间 YYYY-MM-DD [HH:MM[:SS]] | 空 |
| TG_UNTIL | --until | 结束时间；只写日期时到当天 23:59:59 | 空 |
| TG_MIN_ID | --min-id | 最小服务器消息 id（含） | 0 |
| TG_MAX_ID | --max-id | 最大服务器消息 id（含） | 0 |
| TG_IDS | --ids | 精确 id/区间，如 100-200,305 | 空 |
| TG_LIMIT | --limit | 本次最多下载多少个文件 | 0=不限 |
| TG_PARALLEL | --parallel | 同时下载的文件数（1-16） | 1 |
| TG_FLAT | --flat | 1=忽略目录标记，全部平铺 | 0 |
| TG_SAVE_TEXT | --save-text | 1=同时保存非标记文本消息 | 0 |
| TG_TREE | --no-tree 取反 | 1=默认写 目录树.md | 1 |
| TG_MANIFEST | --no-manifest 取反 | 1=默认写 清单.csv | 1 |
| TG_TREE_FILE | --tree-file | 清单写入指定 .md | 空 |
| TG_SHOW_IDS | --show-ids | 清单显示服务器消息 id | 0 |
| TG_SHUTDOWN | --shutdown | 1=全部成功后关机 | 0 |
| TG_SHUTDOWN_DELAY | — | 关机倒计时秒数 | 30 |
| TG_SHUTDOWN_CMD | — | 关机命令 | systemctl poweroff |
| TG_RETRY | — | 单个文件失败重试次数 | 5 |
| TG_RETRY_WAIT | — | 重试基础等待秒数 | 5 |
| TG_CONNECT_RETRIES | — | 首次连接/登录重试轮数 | 6 |
| TG_CONNECT_WAIT | — | 连接重试基础等待秒数 | 10 |
| TG_PROXY | — | MTProxy：host:port:secret[:sni] | 空=直连 |
| TG_PROXY_HOST / PORT / SECRET / SNI | — | 拆分设置 MTProxy | 空 |

代理示例：

    TG_PROXY='proxy.example.com:443:0123456789abcdef0123456789abcdef:www.microsoft.com'       ./run.sh --chat -1001234567890 --topic 12345 --dest ./downloads

如果 secret 是 Fake-TLS 的裸 32 位 hex 并提供 SNI，脚本会自动拼成 ee+secret+hex(sni)；如果已经是完整的 ee... secret，则原样使用。

## 下载行为

1. 先按话题或整个会话枚举消息，按消息 id 升序排列。
2. 遇到 “📁 相对/路径” 文本标记就切换当前目录；文件保存到 dest/当前目录/原文件名。没有标记的文件放在 dest 根目录；--flat 时全部平铺。
3. 文档保留 Telegram 里的原文件名和原字节；照片没有原文件名时保存为 photo_<消息id>.jpg；视频/动画/音频同理。
4. 默认在开始下载前写 dest/目录树.md 和 dest/清单.csv；--no-tree / --no-manifest 关闭。
5. 每条成功记录追加到状态文件（key 为 file:相对路径）；重跑时如果目标文件已存在且大小一致就跳过。大小不一致会用唯一文件名另存，不覆盖旧文件。
6. 上传器切出的 原名.part001、part002 会作为独立文件下载，不会自动合并；需要时用 cat 按顺序合并。
7. --shutdown 时，只有全部文件成功才倒计时关机；有失败项会打印失败清单并跳过关机，退出码为 2。
8. 下载时 TDLib 会先把文件写到自己的 files 目录，再移动到 dest；因此 TDLib 数据目录和 dest 所在磁盘都需要空间，至少预留单个最大文件的体积。
9. --parallel N 会同时启动 N 个文件任务（N 最大 16，默认 1 保持串行）；底部显示聚合进度，每个文件的开始/完成仍单独打印。TDLib 内部会排队调度，实际速度仍受账号和线路限制。

## 与其他工具的关系

- 状态使用 file:相对路径 键；downloader/tg_download.py 不读状态文件（按目标文件是否存在跳过），两者不要混用同一个状态文件。
- 可以和 uploader/tg_upload.py、tdlib_uploader/td_upload.py 共用同一个会话/话题；下载器只读消息，不会修改上传状态。
- TDLib 下载器不能和 tdlib_uploader 同时使用同一个 --data-dir；上传器运行时请给下载器另建数据目录，或先停上传器。
- 首次登录的验证码通常发到已登录的 Telegram 客户端，不会发短信。

## 常见问题

- **Message not found / 找不到话题**：--topic 要填话题根消息 id，不是 TDLib thread id。话题根消息本身可能显示为 MessageForumTopicCreated，这是正常的。
- **Chat not found**：确认 --chat 是当前账号能访问的会话；t.me/c/... 链接需要账号已经在群里。
- **database disk image is malformed**：TDLib 数据目录被两个进程同时使用、复制了运行中的数据库，或进程被强杀。停掉所有 TDLib 进程，换新的 --data-dir 重新登录；不要直接复制正在运行的 tdlib_data。
- **登录验证码收不到**：确认 TG_PHONE；验证码通常发到已登录的 Telegram 客户端。
- **下载速度慢**：TDLib 仍受账号和线路限速，非 Premium 账号通常只有几百 KB/s 到几 MB/s；换 TDLib 不会突破账号侧上限。测速时也要排除代理拥塞。
- **只下载到一部分**：看日志里的失败项；有失败时不会自动关机。重跑同一命令会从状态文件续传，已完成的会跳过。
- **照片文件名不对**：Telegram 照片消息本身没有原文件名，只能按 photo_<消息id>.jpg 保存；需要原名请在上传时用“文件”方式发送。

## 安全

- tdlib_data/、code.txt、download_state.jsonl 都已在 .gitignore 中，不要提交。
- 不要把 api_id / api_hash、手机号、2FA、代理 secret 写进脚本或 README。
- TDLib 数据库等同于账号登录态，绝不要分享；不用时删除对应数据目录。
- 只下载你拥有版权或已获授权的内容，并遵守 Telegram 服务条款与当地法律。

## 第三方组件

- aiotdlib 0.27.6（MIT）及其依赖 pydantic、pydantic-settings、sortedcontainers、ujson。
- TDLib 1.8.46（Boost Software License 1.0），由 aiotdlib 的预编译 wheel 提供；通过 `TG_TDLIB_LIB` 指向的自编译同版本 1.8.46 同为 Boost Software License 1.0。
