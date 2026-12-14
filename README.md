# Telegram 批量上传 / 下载工具

用 Telegram 当私有网盘：把本地目录按原结构批量上传到会话或论坛话题，之后按目录结构原样下载回来。

仓库包含两个零依赖的 Telethon 工具，以及两个可选的 TDLib 引擎：

- uploader/ — 功能完整的批量上传器，零 pip 依赖；
- downloader/ — 批量下载器，零 pip 依赖；
- tdlib_uploader/ — TDLib 上传引擎，需要 pip 安装 aiotdlib，适合论坛话题和想尝试 TDLib 的场景；默认用 aiotdlib 自带的 libtdjson，也可指向自编译 TDLib；
- tdlib_downloader/ — TDLib 下载引擎，同样需要 aiotdlib，按话题/目录标记下载并可自动关机；同样支持自编译 TDLib。

都是 MTProto 客户端，不是 Bot API。

## 四个工具

| 目录 | 脚本 | 用途 |
|---|---|---|
| uploader/ | tg_upload.py | 递归上传目录，自动发目录树/清单、目录标记置顶、同目录文件组（相册）、大文件分卷、多连接并行、断点续传、传完弹窗倒计时关机（可取消） |
| downloader/ | tg_download.py | 按会话/话题下载，按上传时的 “📁 路径” 标记重建目录，过滤、并行、断点续传、导出目录树/清单、下完关机 |
| tdlib_uploader/ | td_upload.py | TDLib 上传：论坛话题、递归目录、目录标记自动置顶、同目录多文件并发、断点续传、大文件分卷、传完弹窗倒计时关机（可取消）；需要 pip 安装 aiotdlib（暂不支持文件组相册） |
| tdlib_downloader/ | td_download.py | TDLib 下载：话题/会话、按 📁 标记重建目录、原名原字节、断点续传、多文件并行、导出目录树/清单、下完关机；需要 pip 安装 aiotdlib |

典型流程：先用 uploader 上传，目录结构和清单会留在会话里；需要恢复时用 downloader 指向同一会话或话题，目录会自动重建。TDLib 上传器与 uploader 共用同一套状态文件，可以在两者之间续传；TDLib 下载器用 file:相对路径 状态键记录完成项；Telethon downloader 不读状态文件，按目标文件是否存在跳过，两者不要混用同一个状态文件。

## 仓库结构

    tg-batch-tools/
    ├── uploader/
    │   ├── tg_upload.py            # 上传主程序
    │   ├── faketls_conn.py         # MTProxy Fake-TLS 连接
    │   ├── shutdown_guard.py       # 关机倒计时窗口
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
    │   ├── shutdown_guard.py       # 关机倒计时窗口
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

TDLib 两个版本默认使用 aiotdlib 自带的 libtdjson（TDLib 1.8.46）。想换成自己编译的 TDLib，设置 `TG_TDLIB_LIB` 或命令行 `--tdlib-lib` 即可，不需要替换 wheel 里的文件；完整步骤见下文“自编译 TDLib（可选）”。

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

上传器的 `--shutdown` 默认在完成后弹 60 秒倒计时窗口，窗口内可点「取消本次关机」；`--shutdown-delay N` 可改秒数。没有图形会话或没有 zenity 时会跳过自动关机，避免无法取消。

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

Telegram 在部分网络无法直连，四个工具都支持 MTProxy；uploader/downloader 还支持 SOCKS5。

- MTProxy（Fake-TLS）：host:port:secret[:sni]，或直接粘 t.me/proxy 链接
- SOCKS5：host:port[:user:pass]，或 socks5://user:pass@host:port
- HTTP 代理：http://host:port（仅 uploader/downloader）

**uploader / downloader 支持多代理。** 用 TG_PROXIES（或 --proxies）写多个代理，换行或分号分隔；每条并发连接绑定一个代理，按列表顺序轮询：

    TG_PROXIES=$'proxy1.example.com:443:0123456789abcdef0123456789abcdef:www.microsoft.com\nsocks5://user:pass@127.0.0.1:1080' \
      ./run.sh --src /data/photos --chat -1001234567890 --topic 12345 --parallel 2

- --parallel N：最多 N 个文件同时上传/下载，每个文件占用一条连接，也就占用一个代理。
- --conns N：连接池大小；多代理时至少等于代理数量。只给 --proxies 不给 --conns 时自动按代理数量开连接，--parallel 也默认等于代理数量。
- --parallel 1 时（未配置代理池时的默认值）不并发文件，只对大文件用 --conns 条连接分块并行；分块连接同样按代理列表轮询。
- 代理池里的条目可以全是 MTProxy、全是 SOCKS5，或混用；某条代理连接失败时只跳过该连接，其余连接继续。
- **注意**：同一个账号/session 的 auth key 经不同出口 IP 并发连接时，Telegram 可能触发 AuthKeyDuplicated 并使 session 失效。多代理首次使用请先用小文件验证；生产环境建议不同出口 IP 使用独立账号/session。
- --proxies 与 --proxy / --socks 互斥；单代理继续用 TG_PROXY / TG_PROXY_HOST 等原变量。

单代理示例：

    TG_PROXY='proxy.example.com:443:0123456789abcdef0123456789abcdef:www.microsoft.com' \
      ./run.sh --src /data/photos --chat me

**TDLib 两个版本只支持单代理**：TDLib 的 EnableProxy 同一时间只能启用一个代理，不能像 Telethon 版那样每个连接绑一个。仍读 TG_PROXY，或使用 TG_PROXY_HOST / TG_PROXY_PORT / TG_PROXY_SECRET / TG_PROXY_SNI。Fake-TLS 的 secret 需要是 TDLib 能接受的完整形式；具体见 tdlib_uploader/README.md。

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
- TDLib 版本需要 pip install -r tdlib_uploader/requirements.txt；默认使用 aiotdlib wheel 自带的 libtdjson（TDLib 1.8.46，可能需要 libc++ / libunwind）；Linux 上想自己编译时按下一节构建与 aiotdlib 匹配的 TDLib 1.8.46，并用 TG_TDLIB_LIB 指过去；其他平台按官方页面选择对应系统构建

## 自编译 TDLib（可选）

两个 TDLib 工具默认使用 aiotdlib 0.27.6 自带的 `libtdjson`（TDLib 1.8.46）。以下情况适合自编译：

- 想用源码构建、自己控制 OpenSSL / zlib 版本；
- 系统没有 `libc++.so.1` / `libunwind.so.1`；
- Linux x86_64 以外的平台，aiotdlib wheel 没有对应预编译库。

**版本必须与 aiotdlib 0.27.6 匹配：TDLib 1.8.46（commit `d266c7c5fdd9d121ba951cf9885b6eb70d262063`）。** 自编译只替换 `libtdjson`，不改变 aiotdlib 的 Python API。两个 TDLib 脚本都支持 `TG_TDLIB_LIB` 环境变量和 `--tdlib-lib` 参数，不需要覆盖 wheel 里的文件。

> 不要用 TDLib 1.8.71 跑这两个工具。1.8.71 能加载并执行低层 JSON API，但 aiotdlib 0.27.6 的类型定义按 1.8.46 生成：`Message.message_thread_id` 已被移除、`sendMessage` 改为 `topic_id`、新增 update 也无法解析，完整上传/下载会失败。详见第 6 节。

### 1. 用官方页面生成命令

打开：

    https://tdlib.github.io/td/build.html?language=Python

选择 `Python`、`Linux`、`Debian 10+`、`g++`；不要勾选 debug、安装到 /usr/local、低内存、root。页面会生成类似下面的命令：

    git clone https://github.com/tdlib/td.git
    cd td
    rm -rf build
    mkdir build
    cd build
    cmake -DCMAKE_BUILD_TYPE=Release -DCMAKE_INSTALL_PREFIX:PATH=../tdlib ..
    cmake --build . --target install
    cd ..
    cd ..
    ls -l td/tdlib

页面还会给出 `su -` / `apt-get` 安装系统包的步骤。没有 root 时跳过系统包，改用下一节的用户态工具链。

### 2. 无 root 工具链（micromamba）

下面命令把工具链装在 `$HOME/tdlib_build`，不写系统目录：

    mkdir -p "$HOME/tdlib_build/tools"
    curl -Ls https://micro.mamba.pm/api/micromamba/linux-64/latest \
      | tar -xj -C "$HOME/tdlib_build/tools" bin/micromamba

    export MAMBA_ROOT_PREFIX="$HOME/tdlib_build/mamba"
    export E="$HOME/tdlib_build/env"
    "$HOME/tdlib_build/tools/bin/micromamba" create -y -p "$E" -c conda-forge \
      gxx_linux-64 cmake make ninja pkg-config git openssl zlib gperf

    export PATH="$E/bin:$PATH"
    export CC="$E/bin/x86_64-conda-linux-gnu-gcc"
    export CXX="$E/bin/x86_64-conda-linux-gnu-g++"
    export CPATH="$E/include"
    export LIBRARY_PATH="$E/lib"
    export LD_LIBRARY_PATH="$E/lib"
    export PKG_CONFIG_PATH="$E/lib/pkgconfig"
    export CMAKE_PREFIX_PATH="$E"

说明：

- conda 的 `g++` 实际文件名是 `x86_64-conda-linux-gnu-g++`，所以必须显式设置 `CC` / `CXX`；
- 不加 `CPATH` / `LIBRARY_PATH` 时，CMake 的测试程序常报 `fatal error: openssl/ssl.h: No such file or directory`；
- 本文实测版本：GCC 16.2.0、CMake 4.5.1、OpenSSL 3.6.5、zlib 1.3.2。

### 3. 配置和编译

先取与 aiotdlib 0.27.6 匹配的源码版本：

    git clone https://github.com/tdlib/td.git "$HOME/tdlib_build/td146"
    cd "$HOME/tdlib_build/td146"
    git checkout d266c7c5fdd9d121ba951cf9885b6eb70d262063

然后配置、编译：

    cd "$HOME/tdlib_build/td146"
    rm -rf build
    mkdir build
    cd build
    cmake -DCMAKE_BUILD_TYPE=Release -DCMAKE_INSTALL_PREFIX:PATH=../tdlib146 \
      -DOPENSSL_ROOT_DIR="$E" -DZLIB_ROOT="$E" ..
    cmake --build . --target install -j"$(nproc)"

安装结果是：

    $HOME/tdlib_build/td146/tdlib146/lib/libtdjson.so -> libtdjson.so.1.8.46

本次实测：TDLib 1.8.46、commit `d266c7c5fdd9d121ba951cf9885b6eb70d262063`，`libtdjson.so.1.8.46` 约 41MB，12 线程约 9 分钟。CMake 会把 conda 运行库路径写进 RPATH，所以在这台机器上直接加载不需要再设 `LD_LIBRARY_PATH`；把库复制到别的机器时，要连同 `$E/lib` 下的 OpenSSL/zlib/libstdc++ 或系统对应版本一起准备。

### 4. 让 TDLib 工具使用自编译库

临时指定（两个 TDLib 工具通用）：

    export TG_TDLIB_LIB="$HOME/tdlib_build/td146/tdlib146/lib/libtdjson.so"

    cd tdlib_uploader
    ./run.sh --src /data/photos --chat -1001234567890 --topic 12345

或者只给本次命令：

    ./run.sh --tdlib-lib "$HOME/tdlib_build/td146/tdlib146/lib/libtdjson.so" \
      --src /data/photos --chat -1001234567890 --topic 12345

下载器同理：

    cd tdlib_downloader
    ./run.sh --tdlib-lib "$HOME/tdlib_build/td146/tdlib146/lib/libtdjson.so" \
      --chat -1001234567890 --topic 12345 --dest ./downloads

不设置时仍使用 aiotdlib 自带的 TDLib 1.8.46，行为和旧版一致。脚本启动日志会打印 `TDLib 二进制: ...`，可确认实际加载的是哪一个。

### 5. 验证

先看动态库依赖：

    ldd "$HOME/tdlib_build/td146/tdlib146/lib/libtdjson.so"

应没有 `not found`。再用 aiotdlib 的加载器做一次不登录的 JSON API 调用：

    python3 - <<'PY'
    import asyncio
    from aiotdlib.tdjson import TDJsonClient

    async def main():
        c = TDJsonClient.create("/home/user/tdlib_build/td146/tdlib146/lib/libtdjson.so")
        print(await c.execute({"@type": "getTextEntities", "text": "hello @test"}))
        await c.close()

    asyncio.run(main())
    PY

预期返回 `textEntities`，其中包含一个 `textEntityTypeMention`。也可以直接用 ctypes 检查 `td_json_client_create` / `td_json_client_execute` 是否存在。

完整上传/下载闭环也已用这个 1.8.46 库实测通过：

- 上传一个 128KB 随机文件到 Saved Messages，再按消息 id 下载；
- 上传日志：`已传 1 个新文件 ... 128.0KB / 1.4s`，消息 id `23653777408`；
- 下载日志：`完成：新下载 1，跳过 0，失败 0`；
- 源文件与下载文件 sha256 均为 `231b370c19ed6c47afc7c4b850b73b0e1764ff432b11e34d4521448d705fc319`。

对应命令：

    # 上传（只传 1 个文件，先小批量验证）
    python3 -u td_upload.py --src /path/to/test.bin --chat me \
      --data-dir /path/to/tdlib_data --tdlib-lib "$TG_TDLIB_LIB" \
      --state /tmp/tdlib-test-state.jsonl --max-files 1 --no-pin --yes

    # 下载（把 <message_id> 换成上传日志/状态文件里的 id）
    python3 -u td_download.py --chat me --ids <message_id> --dest /tmp/dl-test \
      --data-dir /path/to/tdlib_data --tdlib-lib "$TG_TDLIB_LIB" \
      --state /tmp/tdlib-dl-state.jsonl --flat --limit 1 --yes --no-tree --no-manifest

### 6. 兼容性说明

- **推荐版本：TDLib 1.8.46 + aiotdlib 0.27.6**，上面已用自编译 1.8.46 完成真实上传/下载闭环。
- **TDLib 1.8.71 不适用于这两个工具。** 实测 1.8.71 能登录、`get_me` / `get_chat` / `getTextEntities` 可用，但完整链路失败：`Message` 不再有 `message_thread_id`（aiotdlib 模型仍必填），`sendMessage` 的参数从 `message_thread_id` 改为 `topic_id`，新增的 `updateGroupCallMessageLevels` / `updateEmojiChatThemes` / `updateTextCompositionStyles` / `updateWebBrowserSettings` 也无法解析。给 aiotdlib 打临时补丁只能让部分调用通过，不能作为生产方案。
- TDLib 的新版本可能新增字段或接口；如果 aiotdlib 在解析某些新返回类型时报错，先回退到自带 1.8.46，或使用与 TDLib 版本匹配的 aiotdlib。
- 不要用新 TDLib 打开旧 TDLib 正在使用的 `tdlib_data/`；升级前先停进程并备份数据目录。TDLib 数据库版本不兼容时，换一个新的 `--data-dir` 重新登录最稳妥。
- 自编译库只影响 TDLib 两个工具；uploader / downloader 是 Telethon 实现，不使用 `libtdjson`。

## 第三方组件

vendor/ 内含 Telethon、pyaes、rsa、pyasn1、python-socks、TelethonFakeTLS 等，许可证见各目录 THIRD-PARTY-LICENSES.md。

tdlib_uploader 使用 aiotdlib（MIT）和 TDLib（Boost Software License 1.0），见 tdlib_uploader/THIRD-PARTY-LICENSES.md。默认 wheel 内含 TDLib 1.8.46；通过 TG_TDLIB_LIB 指向的自编译版本（推荐同为 1.8.46）同样采用 Boost Software License 1.0。
