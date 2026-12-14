# Telegram 批量上传 / 下载工具

用 Telegram 当私有网盘：把本地目录按原结构批量上传到会话或论坛话题，之后按目录结构原样下载回来。

仓库包含两个零依赖的 Telethon 工具，以及两个可选的 TDLib 引擎：

- uploader/ — 功能完整的批量上传器，零 pip 依赖；
- downloader/ — 批量下载器，零 pip 依赖；
- tdlib_uploader/ — TDLib 上传引擎，需要 pip 安装 aiotdlib，适合论坛话题和想尝试 TDLib 的场景；
- tdlib_downloader/ — TDLib 下载引擎，同样需要 aiotdlib，按话题/目录标记下载并可自动关机。

都是 MTProto 客户端，不是 Bot API。

## 四个工具

| 目录 | 脚本 | 用途 |
|---|---|---|
| uploader/ | tg_upload.py | 递归上传目录，自动发目录树/清单、目录标记置顶、大文件分卷、多连接并行、断点续传、传完关机 |
| downloader/ | tg_download.py | 按会话/话题下载，按上传时的 “📁 路径” 标记重建目录，过滤、并行、断点续传、导出目录树/清单、下完关机 |
| tdlib_uploader/ | td_upload.py | TDLib 上传：论坛话题、递归目录、目录标记自动置顶、同目录多文件并发、断点续传、大文件分卷、传完关机；需要 pip 安装 aiotdlib |
| tdlib_downloader/ | td_download.py | TDLib 下载：话题/会话、按 📁 标记重建目录、原名原字节、断点续传、多文件并行、导出目录树/清单、下完关机；需要 pip 安装 aiotdlib |

典型流程：先用 uploader 上传，目录结构和清单会留在会话里；需要恢复时用 downloader 指向同一会话或话题，目录会自动重建。TDLib 上传器与 uploader 共用同一套状态文件，可以在两者之间续传；TDLib 下载器用 file:相对路径 状态键记录完成项；Telethon downloader 不读状态文件，按目标文件是否存在跳过，两者不要混用同一个状态文件。

## 仓库结构

    tg-batch-tools/
    ├── uploader/
    │   ├── tg_upload.py            # 上传主程序
    │   ├── faketls_conn.py         # MTProxy Fake-TLS 连接
    │   ├── run.sh / run.bat        # 零依赖启动器
    │   ├── requirements.txt        # 不使用 vendor 时的依赖
    │   ├── vendor/                 # 内置依赖（Telethon 等）
    │   ├── THIRD-PARTY-LICENSES.md
    │   └── README.md               # 上传完整文档
    ├── downloader/
    │   ├── tg_download.py          # 下载主程序
    │   ├── faketls_conn.py
    │   ├── run.sh / run.bat
    │   ├── vendor/
    │   ├── THIRD-PARTY-LICENSES.md
    │   └── README.md               # 下载完整文档
    ├── tdlib_uploader/
    │   ├── td_upload.py            # TDLib 上传主程序
    │   ├── requirements.txt        # aiotdlib
    │   ├── run.sh / run.bat
    │   ├── THIRD-PARTY-LICENSES.md
    │   └── README.md               # TDLib 上传用法
    ├── tdlib_downloader/
    │   ├── td_download.py          # TDLib 下载主程序
    │   ├── requirements.txt        # aiotdlib
    │   ├── run.sh / run.bat
    │   ├── THIRD-PARTY-LICENSES.md
    │   └── README.md               # TDLib 下载用法
    └── README.md

## 快速开始

1. 申请 API 凭据：https://my.telegram.org → API development tools，得到 api_id / api_hash。
2. 设置环境变量：

        export TG_API_ID=123456
        export TG_API_HASH=0123456789abcdef0123456789abcdef

3. 上传：

        cd uploader
        ./run.sh --src /data/photos --chat me

4. 下载：

        cd downloader
        ./run.sh --setup                 # 首次可用向导写入 config.json
        ./run.sh --chat me --dest ./downloads

5. 可选：TDLib 上传器：

        cd tdlib_uploader
        python3 -m venv .venv
        . .venv/bin/activate
        python3 -m pip install -r requirements.txt
        ./run.sh --src /data/photos --chat -1001234567890 --topic 12345 --parallel 4

6. 可选：TDLib 下载器：

        cd tdlib_downloader
        python3 -m venv .venv
        . .venv/bin/activate
        python3 -m pip install -r requirements.txt
        ./run.sh --chat -1001234567890 --topic 12345 --dest ./downloads --dry-run
        ./run.sh --chat -1001234567890 --topic 12345 --dest ./downloads --parallel 4

Windows 用 run.bat 代替 ./run.sh；也可以 python3 tg_upload.py / tg_download.py / td_upload.py 直接运行。

从 GitHub 的 ZIP 下载解压后，如果 run.sh 提示权限不够，用 bash run.sh 启动，或执行 chmod +x run.sh。

## 运行日志

四个工具默认只把日志打印到终端，不会自动创建日志文件。要保存日志，启动时自己重定向 stdout/stderr：

    # 以 uploader 为例；其他工具换成自己的参数即可
    # 重定向/后台运行要加 --yes，否则确认提示会写进 run.log，终端看不到
    cd uploader
    ./run.sh --src /data/photos --chat me --yes > run.log 2>&1

**日志保存在哪里、文件名叫什么，完全由这条重定向命令决定，工具本身不指定。** 上例中 `> run.log` 会在执行命令时的当前目录生成 `run.log`，即 `uploader/run.log`；如果先 `cd` 到别的目录再执行，或者把目标写成绝对路径，日志就跟着那个路径走。

- 换文件名或目录：直接改重定向目标，例如 `> /data/logs/tg-upload-20261214.log 2>&1`。
- `2>&1` 把 stderr 也写进同一个文件，避免只留下 stdout、丢掉错误信息。
- 不加 `--yes` 时，工具会等待输入 `yes` 确认。在 `> run.log 2>&1` 下这个提示会被写进日志，终端看不到；直接按回车等于空答案，脚本会记录“已取消”后退出，看起来像“卡住/停了”。所以非交互写日志要加 `--yes`。
- 想同时在终端看确认提示并交互，用 `2>&1 | tee run.log`；看到提示后输入 `yes`（不能只按回车）。`tee` 同样按当前目录和给定文件名写。
- Windows 下可用 `run.bat ... > run.log 2>&1`；`tee` 不是 cmd 内置命令，需要时改用 PowerShell 的 `Tee-Object`。

这个文件只是 shell 生成的普通文本，工具不会读取它，也不会自动上传它。断点续传仍写在 `upload_state.jsonl` / `download_state.jsonl` 等状态文件里，和运行日志是两回事。

## 常用参数

上传：

    ./run.sh --src /data/photos --chat -1001234567890 --topic 12345
    ./run.sh --src /data/photos --chat me --tree          # 只看目录树
    ./run.sh --src /data/photos --chat me --dry-run       # 只扫描，不上传
    ./run.sh --src /data/photos --chat me --yes --shutdown

下载：

    ./run.sh --chat -1001234567890 --topic 12345 --dest ./downloads --dry-run
    ./run.sh --chat -1001234567890 --topic 12345 --dest ./downloads
    ./run.sh --chat me --dest ./saved --ids 100,200-300
    ./run.sh --chat me --dry-run --show-ids

TDLib 上传：

    cd tdlib_uploader
    ./run.sh --src /data/photos --chat me --tree
    ./run.sh --src /data/photos --chat -1001234567890 --topic 12345 --dry-run
    ./run.sh --src /data/photos --chat -1001234567890 --topic 12345
    ./run.sh --src /data/photos --chat -1001234567890 --topic 12345 --parallel 4  # 同目录并发，目录间串行
    ./run.sh --src /data/photos --chat me --yes --shutdown

TDLib 下载：

    cd tdlib_downloader
    ./run.sh --chat -1001234567890 --topic 12345 --dest ./downloads --tree
    ./run.sh --chat -1001234567890 --topic 12345 --dest ./downloads --dry-run
    ./run.sh --chat -1001234567890 --topic 12345 --dest ./downloads --ids 100,200-300
    ./run.sh --chat -1001234567890 --topic 12345 --dest ./downloads --parallel 4
    ./run.sh --chat -1001234567890 --topic 12345 --dest ./downloads --yes --shutdown

TDLib 两个版本的 --topic 都填话题根消息 id（t.me/c/.../123 的最后一段），脚本会在内部换算成 TDLib 的 message_thread_id。下载器的 --ids / --min-id / --max-id 用的是服务器消息 id，脚本内部再左移 20 位。详细说明见 tdlib_uploader/README.md 与 tdlib_downloader/README.md。

完整参数、配置项、目录重建规则和常见问题见：

- uploader/README.md
- downloader/README.md
- tdlib_uploader/README.md
- tdlib_downloader/README.md

## 代理

Telegram 在部分网络无法直连，四个工具都支持 MTProxy；uploader/downloader 还支持 SOCKS5：

- MTProxy（Fake-TLS）：host:port:secret[:sni]，或直接粘 t.me/proxy 链接
- SOCKS5：host:port[:user:pass]

示例：

    TG_PROXY='proxy.example.com:443:0123456789abcdef0123456789abcdef:www.microsoft.com' \
      ./run.sh --src /data/photos --chat me

TDLib 版本也读 TG_PROXY，或使用 TG_PROXY_HOST / TG_PROXY_PORT / TG_PROXY_SECRET / TG_PROXY_SNI。Fake-TLS 的 secret 需要是 TDLib 能接受的完整形式；具体见 tdlib_uploader/README.md。

代理地址与 secret 请自行获取，仓库不包含任何可用代理。

## 隐私与安全

本仓库是脱敏副本：

- 不含 api_id / api_hash、手机号、验证码、2FA 密码或登录后的 session。
- 不含真实会话 id、话题 id、代理地址、账号用户名。
- 默认 SNI 使用通用值 www.microsoft.com，不指向任何私人线路。
- session/、config.json、upload_state.jsonl、download_state.jsonl、parts/、downloads/、tdlib_data/、code.txt 已在 .gitignore 中忽略。

注意：

- session 文件和 TDLib 数据库都等同于账号登录态，**绝不要提交或分享**。
- 不要把 api_id / api_hash 硬编码进脚本；用环境变量或本地 config.json。
- 只上传/下载你拥有版权或已获授权的内容，并遵守 Telegram 服务条款与当地法律。

## 运行环境

- Python 3.9+
- Linux / macOS / Windows
- 文件上限：普通账号单文件 2GB，Premium 4GB；超过上限自动分卷
- 论坛话题：--topic 需要话题根消息 id（t.me/c/.../123 的最后一段通常就是）
- TDLib 版本需要 pip install -r tdlib_uploader/requirements.txt；Linux x86_64 的 aiotdlib wheel 自带预编译 libtdjson，可能需要 libc++ / libunwind 运行库；其他平台通常需自行构建 TDLib

## 第三方组件

vendor/ 内含 Telethon、pyaes、rsa、pyasn1、python-socks、TelethonFakeTLS 等，许可证见各目录 THIRD-PARTY-LICENSES.md。

tdlib_uploader 使用 aiotdlib（MIT）和 TDLib（Boost Software License 1.0），见 tdlib_uploader/THIRD-PARTY-LICENSES.md。
