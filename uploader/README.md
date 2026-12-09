# Telegram 批量上传器

把本地目录按原结构批量上传到 Telegram 会话或论坛话题，适合把群组当作“私有网盘”。
基于 Telethon（MTProto），不是 Bot API；单文件上限按账号类型为 2GB 或 4GB。

> 可选 TDLib 上传引擎见 ../tdlib_uploader/README.md；它和本工具共用状态格式，可互相续传。

## 特性

- 递归扫描目录，按路径排序上传；默认先把 **目录树.md** 和 **清单.csv** 发到目标会话，方便核对。
- 每个目录前发一条 “📁 相对/路径” 分隔消息，并自动置顶；不会取消之前已置顶的标记（需要清理时手动取消）。
- 超过上限的文件自动流式分卷：原名.part001、part002……，传完即删临时卷，磁盘峰值只占 1 卷。
- 大文件 512KB 分块、多连接并行上传，缓解单连接限速。
- 默认 force_document：图片/视频按原始字节上传，不压缩、不转码、不改文件名。
- 断点续传：每条成功记录写入 upload_state.jsonl，重跑同一条命令自动跳过已完成项。
- 可选传完自动关机（--shutdown：弹 60 秒倒计时窗口，可临时取消），适合挂机整夜上传。
- 支持 MTProxy（Fake-TLS）、SOCKS5、HTTP 代理；可配置多个代理，每条并发连接绑定一个。

## 环境

- Python 3.9+
- 仓库自带 vendor/，**无需 pip install**；用 run.sh / run.bat 启动即可。
- 也可以不用 vendor：pip install -r requirements.txt，然后 python3 tg_upload.py ...

## 首次配置

1. 打开 https://my.telegram.org → API development tools，创建应用，得到 api_id 和 api_hash。
2. 设置环境变量（推荐写进 shell 配置）：

        export TG_API_ID=123456
        export TG_API_HASH=0123456789abcdef0123456789abcdef
        # 可选：首次登录默认手机号
        export TG_PHONE='+8613800138000'

3. 第一次运行会提示输入手机号和验证码；登录成功后 session 保存在 session/upload.session，之后免登录。

> session 等同于账号登录态，**不要提交到 Git、不要发给别人**。仓库的 .gitignore 已默认忽略。

## 用法

    # 只看目录树（不登录、不上传）
    ./run.sh --src /data/photos --tree

    # 目录树存成文件，核对范围
    ./run.sh --src /data/photos --tree-file tree.md

    # 上传到群的话题 12345
    ./run.sh --src /data/photos --chat -1001234567890 --topic 12345

    # 上传到自己的收藏夹
    ./run.sh --src /data/photos --chat me

    # 传单个文件
    ./run.sh --file /data/movie.mp4 --chat me

    # 全自动：先发目录树/清单、目录标记置顶、传完关机
    ./run.sh --src /data/photos --chat -1001234567890 --topic 12345 --yes --shutdown

    # 不要先发目录树/清单，不置顶
    ./run.sh --src /data/photos --chat me --no-tree-upload --no-manifest --no-pin

    # 测试分卷（上限调成 1MB）
    ./run.sh --src /data/big --chat me --limit 1000000

    # MTProxy（Fake-TLS）
    TG_PROXY='proxy.example.com:443:0123456789abcdef0123456789abcdef:www.microsoft.com' \
      ./run.sh --src /data/photos --chat me

    # 多个代理 + 多文件并发：每条连接轮询绑定一个代理，最多 2 个文件同时传
    TG_PROXIES='proxy1.example.com:443:0123456789abcdef0123456789abcdef:www.microsoft.com;socks5://user:pass@127.0.0.1:1080' \
      ./run.sh --src /data/photos --chat -1001234567890 --topic 12345 --parallel 2

## 配置项

优先级：**命令行 > 环境变量 > 脚本默认值**。

| 环境变量 | 命令行 | 含义 | 默认 |
|---|---|---|---|
| TG_API_ID | — | Telegram api_id（必填） | 无 |
| TG_API_HASH | — | Telegram api_hash（必填） | 无 |
| TG_SESSION | — | session 文件路径 | ./session/upload |
| TG_PHONE | — | 首次登录默认手机号（含区号） | 空 |
| TG_CHAT | --chat | 目标会话：@username、t.me/xxx、-100xxxxxxxxxx | 无（上传时必填） |
| TG_TOPIC | --topic | 论坛话题 id（话题根消息 id）；留空=主区 | 空 |
| TG_SRC | --src / --file | 源目录或文件 | 无 |
| TG_TREE_FILE | --tree-file | 额外导出目录树到 .md（不影响上传前自动发送） | 空 |
| TG_TREE_UPLOAD | --no-tree-upload 取反 | 1=上传前先发目录树 | 1 |
| TG_MANIFEST_UPLOAD | --no-manifest 取反 | 1=上传前先发清单 CSV | 1 |
| TG_PIN_MARKERS | --no-pin 取反 | 1=目录标记自动置顶，不取消旧置顶 | 1 |
| TG_SHUTDOWN | --shutdown | 1=全部完成后弹窗倒计时关机 | 0 |
| TG_SHUTDOWN_DELAY | --shutdown-delay | 关机倒计时秒数；窗口内可取消 | 60 |
| TG_SHUTDOWN_CMD | — | 关机命令 | systemctl poweroff |
| TG_STATE | — | 续传记录 | ./upload_state.jsonl |
| TG_PART_DIR | — | 分卷临时目录 | ./parts |
| TG_LIMIT | --limit | 单文件上限（字节） | 1.9 GiB |
| TG_CONNS | --conns | 连接池大小；只给代理池时=代理数，1=单连接 | 6 |
| TG_PARALLEL | --parallel | 同时上传的文件数；0=自动（有代理池=代理数，否则 1） | 0 |
| TG_ALBUM | --album-size | 同目录文件组（相册）每组文件数；2-10 启用，0/1 关闭 | 10 |
| TG_BIG_THRESHOLD | — | 走分块并行的最小字节数 | 1048576 |
| TG_FORCE_DOCUMENT | --as-media 取反 | 1=按原文件发送，保原名原字节 | 1 |
| TG_SKIP_HIDDEN | — | 1=跳过 . 开头的隐藏文件 | 1 |
| TG_PROXIES | --proxies | 多代理，换行或分号分隔；每条连接绑定一个 | 空 |
| TG_PROXY | — | 单代理 MTProxy：host:port:secret[:sni] | 空=直连 |
| TG_PROXY_HOST / PORT / SECRET / SNI | — | 拆分设置 MTProxy，SNI 默认 www.microsoft.com | 空 / 0 / 空 / 通用值 |
| TG_SOCKS | — | SOCKS5：host:port[:user:pass] | 空 |
| TG_RETRY | — | 单文件失败重试次数 | 5 |
| TG_CONNECT_RETRIES | — | 连接失败重试次数 | 6 |

## 上传行为

1. 扫描并按路径排序，生成目录树（表 + 逐文件体积，超限标注分卷数）。
2. 非 --yes 时打印目录树并要求输入 yes 确认。
3. 先发 “源目录名-目录树.md” 和 “源目录名-清单.csv”（已发过则跳过）。
4. 每个目录先发 “📁 相对/路径” 并置顶（保留之前的置顶），再按文件名顺序排队上传；`--parallel>1` 时同目录并发完成顺序不保证。
5. `--album-size` 为 2-10 时，同目录普通文件按该数量发成 Telegram 文件组；相册一次发送 2-10 条，组内保持文件名顺序；大于 TG_LIMIT 的大文件仍单独分卷。已经发过的单条消息无法事后合并，只能重新上传。
6. 超过 TG_LIMIT 的文件切成 原名.partNNN，逐卷上传后删除临时卷。
7. >1MB 的文件按 512KB 分块、多连接并行；<1MB 普通上传。--parallel>1 时改为多文件并发，每个文件独占一条连接，大文件分卷顺序上传；只有 --parallel=1 才启用分块并行。--as-media 时为保证按媒体处理（可能转码），分块并行关闭，改单连接发送。
8. 每条成功记录写入状态文件，重跑自动续传。
9. FloodWait 自动等待，网络错误指数退避；--shutdown 时全部完成后弹出 60 秒倒计时窗口，倒计时结束才关机，窗口内可点「取消本次关机」；--shutdown-delay 可改秒数。
10. 没有图形会话或没有 zenity 时跳过自动关机（避免无法取消）；无人值守可用 TG_SHUTDOWN_DIALOG=0 恢复无窗口倒计时。

## 常见问题

- **缺少 API 凭据**：按“首次配置”申请并设置 TG_API_ID / TG_API_HASH。
- **连接超时**：Telegram 直连在部分网络不可用，换 MTProxy/SOCKS 或换线路；程序会自动退避重试。
- **上传很慢**：非 Premium 账号存在账号级限速。单个大文件用 `--parallel 1 --conns N` 才会分块并行；`--parallel>1` 时不启用分块，多文件并发可用 `--proxies` 把连接分散到不同线路。最终仍受账号总限速与线路限制。
- **多代理注意**：同一 session 的 auth key 经不同出口 IP 并发连接，可能触发 Telegram AuthKeyDuplicated 并使 session 失效；首次先小文件验证，生产建议不同出口用独立账号/session。
- **database is locked**：同一个 session 被两个进程同时使用，不要并发跑两个上传任务。
- **置顶没有生效**：普通私聊、小群或权限不足时会失败，不影响文件上传。
- **关机没执行**：桌面环境的 polkit 可能拒绝；可手动关机，或用 TG_SHUTDOWN_CMD 指定命令。若没有图形会话/zenity，程序会跳过自动关机，这是为了避免出现无法取消的关机。

## 安全

- session/、config.json、upload_state.jsonl、parts/ 已在 .gitignore 中，请勿提交。
- 只上传你拥有版权或已获授权的内容，并遵守 Telegram 服务条款与当地法律。
