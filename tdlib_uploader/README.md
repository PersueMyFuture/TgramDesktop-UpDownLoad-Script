# TDLib 批量上传器

可选的 TDLib 上传引擎，和 uploader/tg_upload.py 使用同一套状态格式，适合：

- 论坛话题上传（TDLib 的 message_thread_id 与 Bot API 的 topic id 不同）；
- 想尝试 TDLib 的文件上传调度；
- 在 TDLib 数据库里单独保存登录态，不依赖 Telethon session。

它不是 uploader 的替代品：uploader 仍然零依赖、功能更全（目录树/清单自动上传、多连接并行）。TDLib 版本保留上传主链路：递归扫描、目录标记、目录标记自动置顶、断点续传、大文件分卷、同目录多文件并发、传完弹窗倒计时关机。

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
    ./run.sh --src /data/photos --chat -1001234567890 --topic 12345

    # 或只给本次命令
    ./run.sh --tdlib-lib "$HOME/tdlib_build/td146/tdlib146/lib/libtdjson.so" \
      --src /data/photos --chat me

完整构建步骤（官方页面、无 root 的 micromamba 工具链、CMake 参数、验证命令）见仓库根目录 [README.md 的“自编译 TDLib（可选）”](../README.md#自编译-tdlib可选)。启动日志会打印 `TDLib 二进制: ...`，可确认实际加载的是自编译库还是 wheel 自带库。

**版本必须与 aiotdlib 0.27.6 匹配：TDLib 1.8.46（commit `d266c7c5fdd9d121ba951cf9885b6eb70d262063`）。** 本仓库已用自编译 1.8.46 完成真实上传/回读闭环。TDLib 1.8.71 与 aiotdlib 0.27.6 不兼容：`Message.message_thread_id` 被移除、`sendMessage` 改用 `topic_id`、新增 update 也无法解析，不要用于这两个工具。不要用新 TDLib 打开旧版本正在使用的 `tdlib_data/`；升级前先停进程并备份。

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

> TDLib 数据库和 Telethon session 是两套登录态，不能互相复制。tdlib_data/、code.txt 已在 .gitignore 中忽略。

## 论坛话题：topic 与 TDLib thread id

命令行里的 --topic 仍然填 Telegram 服务端的“话题根消息 id”，和 uploader 一致；脚本会自己换算成 TDLib 的 message_thread_id：

    TDLib thread_id = topic_root_message_id * 1048576  (即 << 20)

例如话题根消息 id 是 12345，则 TDLib thread id 是 12944670720。脚本用原始 sendMessage 的 message_thread_id 发送，不能用高层 send_document 的自动转换。

如果已经知道 TDLib 的 thread id，可以用 --thread-id 直接覆盖。

## 用法

    # 只看目录树，不登录
    ./run.sh --src /data/photos --tree

    # 导出目录树到文件
    ./run.sh --src /data/photos --tree-file tree.md

    # 只扫描，不上传
    ./run.sh --src /data/photos --chat -1001234567890 --topic 12345 --dry-run

    # 上传到论坛话题
    ./run.sh --src /data/photos --chat -1001234567890 --topic 12345

    # 同一目录内 4 个文件并发；目录之间串行，不会交叉
    ./run.sh --src /data/photos --chat -1001234567890 --topic 12345 --parallel 4

    # 上传到收藏夹
    ./run.sh --src /data/photos --chat me

    # 传单个文件
    ./run.sh --src /data/movie.mp4 --chat me

    # 自动化：跳过确认，传完关机
    ./run.sh --src /data/photos --chat -1001234567890 --topic 12345 --yes --shutdown

    # 只传 10 个新文件做测试
    ./run.sh --src /data/photos --chat me --max-files 10

## 配置项

优先级：命令行 > 环境变量 > 脚本默认值。

| 环境变量 | 命令行 | 含义 | 默认 |
|---|---|---|---|
| TG_API_ID | — | Telegram api_id（上传必填） | 无 |
| TG_API_HASH | — | Telegram api_hash（上传必填） | 无 |
| TG_PHONE | --phone | 首次登录手机号（含区号） | 无 |
| TG_2FA | — | 2FA 密码；不设则登录时询问 | 空 |
| TG_CODE_FILE | --code-file | 从文件轮询验证码，适合无人值守 | 空 |
| TG_CHAT | --chat | 数字 id、@username、t.me/... 或 me | 无 |
| TG_TOPIC | --topic | 论坛话题根消息 id；留空=主区 | 0 |
| — | --thread-id | 直接指定 TDLib message_thread_id（高级） | 空 |
| TG_SRC | --src | 源目录或单个文件 | 无 |
| TG_STATE | --state | 断点续传状态文件 | 本目录/upload_state.jsonl |
| TG_PART_DIR | --part-dir | 分卷临时目录 | 本目录/parts |
| TG_TDLIB_DATA | --data-dir | TDLib 数据库目录 | 本目录/tdlib_data |
| TG_TDLIB_LIB | --tdlib-lib | 自编译 libtdjson.so 路径；留空=aiotdlib 自带 1.8.46 | 空 |
| TG_LIMIT | --limit | 单文件上限字节 | 1.9 GiB |
| TG_PARALLEL | --parallel | 同一目录内并发上传文件数（1-16）；目录之间串行 | 1 |
| TG_RETRY | — | 单次发送失败重试次数 | 5 |
| TG_RETRY_WAIT | — | 重试基础等待秒数 | 10 |
| TG_RATE_RETRY | — | Telegram 限流（retry after）最多重试次数；不占用 TG_RETRY | 20 |
| TG_RATE_MARGIN | — | 在 retry after 秒数上额外等待的秒数 | 3 |
| TG_SKIP_HIDDEN | — | 1=跳过 . 开头的文件/目录 | 1 |
| TG_PIN_MARKERS | --no-pin 取反 | 1=目录标记自动置顶，不取消旧置顶 | 1 |
| TG_SHUTDOWN | --shutdown | 1=全部完成后弹窗倒计时关机 | 0 |
| TG_SHUTDOWN_DELAY | --shutdown-delay | 关机倒计时秒数；窗口内可取消 | 60 |
| TG_SHUTDOWN_CMD | — | 关机命令 | systemctl poweroff |
| TG_PROXY | — | MTProxy：host:port:secret[:sni] | 空=直连 |
| TG_PROXY_HOST / PORT / SECRET / SNI | — | 拆分设置 MTProxy | 空 |

代理示例：

    TG_PROXY='proxy.example.com:443:0123456789abcdef0123456789abcdef:www.microsoft.com' \
      ./run.sh --src /data/photos --chat me

如果 secret 是 Fake-TLS 的裸 32 位 hex 并提供 SNI，脚本会自动拼成 ee+secret+hex(sni)；如果已经是完整的 ee... secret，则原样使用。

## 上传行为

1. 扫描并按路径排序；跳过隐藏文件；每个目录先发一条 “📁 相对/路径” 文本标记，并默认置顶该标记。同一目录内按 --parallel 并发上传文件，当前目录全部完成后才处理下一个目录，所以目录标记和文件不会跨目录穿插；同一目录内的文件完成顺序不保证。
2. 普通文件按原名、原字节发送；不转码、不压缩。
3. 超过 TG_LIMIT 的文件流式切为 原名.part001、part002……，逐卷发送，临时卷发完即删。
4. 每条成功记录追加到状态文件（file:相对路径、part:相对路径:序号、dir:目录），重跑自动跳过。
5. --shutdown 时，只有全部文件完成才弹出 60 秒倒计时窗口，倒计时结束才关机，窗口内可点「取消本次关机」；--shutdown-delay 可改秒数，--max-files 提前结束时不会关机。
6. 没有图形会话或没有 zenity 时跳过自动关机（避免无法取消）；无人值守可用 TG_SHUTDOWN_DIALOG=0 恢复无窗口倒计时。
7. 不自动发目录树/清单；目录标记默认置顶，可用 --no-pin 关闭。需要目录树/清单请用 uploader/tg_upload.py。
8. 遇到 `Too Many Requests: retry after N` 时，按服务端给出的 N 秒（再加 TG_RATE_MARGIN 和 0.5-1.5 秒抖动）等待后重试；同一进程内所有并发 worker 共享限流截止时间。限流重试单独计数，默认最多 20 次，不消耗 TG_RETRY；日志会打印实际等待秒数。

## 与 uploader/tg_upload.py 的关系

- 状态格式相同，可以共用同一个 upload_state.jsonl：先用 uploader 传了一部分，再用 TDLib 续传，已完成的会被跳过。
- 分卷命名和状态键相同；两边不要同时运行，避免同一状态文件并发写。
- TDLib 数据库目录不能被两个 TDLib 进程同时使用；一个账号建议只保留一个正在运行的 TDLib 上传器。
- 每行进度分别显示单文件速度（按该文件发送起止计算）和本轮总平均速度（本轮累计），两者分开显示；ETA 另按近期速度（最近 20 个非秒传文件的窗口）计算，不再用被早期秒传抬高的累计平均值。并发时“单文件”仍是各自文件的起止速度，总平均按本轮所有完成文件计算。
- TDLib 自己的文件缓存可能让刚传过的文件“秒传”，本文件速度会显示“秒传”，且不纳入近期窗口。

## 常见问题

- **缺少 aiotdlib**：先执行 python3 -m pip install -r requirements.txt；只用 --tree/--dry-run 时不需要安装。
- **Invalid message thread identifier**：--topic 填的是话题根消息 id，不是 TDLib 的 thread id；脚本会自动换算，若手工用 --thread-id 请填 TDLib 的值。
- **消息跑到主聊天**：检查是否用了 --thread-id 覆盖成错误值，或 topic 是否属于目标会话。
- **置顶失败**：普通私聊、权限不足或接口限流时会失败，不影响文件上传；日志会写“置顶失败”。
- **Too Many Requests / retry after N**：脚本会严格按 retry after 等待（默认多等 3 秒并加抖动），不会再用固定等待提前重试；并发上传时若仍触发限流，所有 worker 会一起等待，限流重试最多 TG_RATE_RETRY 次。若仍频繁限流，降低 --parallel（例如 2 或 1）。
- **database is locked / database disk image is malformed**：两个 TDLib 进程共用了同一 data 目录，或进程被强杀。停掉所有 TDLib 进程后重试；损坏时换一个 --data-dir 重新登录。
- **登录验证码收不到**：确认 TG_PHONE；验证码通常发到已登录的 Telegram 客户端，不会发短信。
- **上传很慢**：TDLib 仍然受账号和线路限速，非 Premium 账号通常只有几百 KB/s 到 1 MB/s，换 TDLib 不会突破账号侧上限。
- **并发上传会不会把目录弄乱**：不会跨目录。脚本以目录为屏障：同一个目录内最多 --parallel 个文件并发，全部完成后才发下一个 📁 标记；但同一目录内各文件的完成顺序不保证。如果还需要文件顺序严格一致，用 --parallel 1。

## 安全

- tdlib_data/、code.txt、upload_state.jsonl、parts/ 都已在 .gitignore 中，不要提交。
- 不要把 api_id / api_hash、手机号、2FA、代理 secret 写进脚本或 README。
- 只上传你拥有版权或已获授权的内容，并遵守 Telegram 服务条款与当地法律。

## 第三方组件

- aiotdlib 0.27.6（MIT）及其依赖 pydantic、pydantic-settings、sortedcontainers、ujson。
- TDLib 1.8.46（Boost Software License 1.0），由 aiotdlib 的预编译 wheel 提供；通过 `TG_TDLIB_LIB` 指向的自编译同版本 1.8.46 同为 Boost Software License 1.0。
