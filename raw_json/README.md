# Raw-JSON TDLib 上传/下载工具

这一目录是 **不依赖 aiotdlib、也不依赖任何生成的 td_api 类型** 的 TDLib 工具：

- 用 `ctypes` 直接加载 `libtdjson.so`
- 所有请求都是 JSON dict（`sendMessage`、`getMessageThreadHistory`、`downloadFile`……）
- 上传/下载业务层（扫描、目录标记、分卷、状态文件、进度、断点续传）独立于传输层
- 已在 **TDLib 1.8.71** 上实测通过

> 为什么需要这个版本：TDLib 1.8.71 把论坛话题字段从 `message_thread_id` 改成了 `topic_id: MessageTopic`；aiotdlib 0.27.6 仍然按旧 schema 生成类型，直接配 1.8.71 会报 schema 错误。Raw JSON 方式不经过生成类型，所以不受影响。

## 文件

| 文件 | 作用 |
|---|---|
| `raw_td.py` | ctypes 封装：请求/响应、登录、代理、发送文本/文档/文件组（相册）、历史枚举、文件下载 |
| `upload_core.py` | 与传输层无关的上传业务：扫描目录、📁 目录标记、分卷、状态、进度 |
| `upload_raw.py` | 上传 CLI + RawBackend |
| `shutdown_guard.py` | 上传完成后的关机倒计时窗口 |
| `download_raw.py` | 下载 CLI：枚举话题历史、按 📁 重建目录、下载/合并分卷、状态续传、并发 |
| `run_upload.sh` / `run_download.sh` | 进入本目录后调用 Python 的薄封装 |

## 依赖

1. **Python 3.9+**，只用标准库；不需要 pip 安装 aiotdlib/telethon。
2. **libtdjson.so**：可来自 TDLib 源码编译，或系统已有动态库。官方构建页面是 <https://tdlib.github.io/td/build.html?language=Python>：语言选 Python、系统选 Linux，按页面生成的 `git clone` + `cmake` + `cmake --build . --target install` 命令构建即可，产物在 `td/tdlib/lib/libtdjson.so`。已验证版本为 **TDLib 1.8.46**（兼容 aiotdlib 0.27.6）和 **1.8.71**（raw 工具实测）。如果系统没有 root，可把依赖装到用户态工具链（例如 micromamba 的 gxx/cmake/openssl/zlib），再把 `CC/CXX/CPATH/LIBRARY_PATH/CMAKE_PREFIX_PATH` 指过去。
3. 如果 libtdjson 链接的是用户态工具链里的 OpenSSL，运行时需要：
   ```bash
   export LD_LIBRARY_PATH=/path/to/conda/env/lib:$LD_LIBRARY_PATH
   ```
   否则可能报 `version OPENSSL_3.6.0 not found`。
4. Telegram API 凭据：https://my.telegram.org 申请 `api_id` / `api_hash`。
5. 首次登录需要手机号/验证码/2FA；之后复用 TDLib data 目录即可。

## 快速开始：下载

```bash
cd raw_json

./run_download.sh \
  --chat -1001234567890 \
  --topic 42 \
  --dest /data/download \
  --data-dir /path/to/tdlib_data \
  --tdlib-lib /path/to/libtdjson.so \
  --db-key 'YWlvdGRsaWI=' \
  --api-id 123456 \
  --api-hash 'your_api_hash' \
  --parallel 2 \
  --yes
```

常用操作：

```bash
# 只看目录树/清单，不下载
./run_download.sh --chat -1001234567890 --topic 42 --tree \
  --dest /data/download --data-dir ... --tdlib-lib ... --api-id ... --api-hash ...

# 只下载前 20 个文件
./run_download.sh ... --limit 20 --yes

# 枚举最近 500 条消息（0=全部；大话题建议显式限制）
./run_download.sh ... --max-messages 500 --tree

# 按消息 id 精确下载；topic 下小于 10000000 的值会自动左移 20 位
./run_download.sh ... --ids 100-200,305 --yes

# 按扩展名/体积/时间过滤
./run_download.sh ... --ext jpg,mp4 --min-size 1M --since 2026-01-01 --yes

# 忽略 📁 标记，全部平铺
./run_download.sh ... --flat --yes
```

### 下载行为

- 目标话题用 `getMessageThreadHistory`，`message_id = topic_id << 20`。
  **不要**用 `getChatHistory` 加 `topic_id`：在 1.8.71 中 `from_message_id=0` 只会返回 1 条，分页语义不对。
- 上传器发出的 `📁 relative/path` 文本会重建目录；`--flat` 关闭重建。
- 文件名后缀 `.partNNN`（不区分大小写）按 base 分组，下载完所有分卷后按序拼回原文件；支持跨文件系统移动。
- 状态文件默认 `download_state_raw.jsonl`，每行一个 `file:<相对路径>`；已存在且大小一致直接跳过。
- `--parallel N` 同时下载多个文件；单个文件内部不分块并行。
- 失败项会记录并以退出码 2 结束；`--shutdown` 只在全部成功后才关机。

## 快速开始：上传

```bash
cd raw_json

./run_upload.sh \
  --src /data/photos \
  --chat -1001234567890 \
  --topic 42 \
  --data-dir /path/to/tdlib_data \
  --tdlib-lib /path/to/libtdjson.so \
  --db-key 'YWlvdGRsaWI=' \
  --api-id 123456 \
  --api-hash 'your_api_hash' \
  --parallel 4 \
  --yes
```

常用选项：

- `--limit 1992294400`：单文件超过该字节数就切 `.part001`、`.part002`……默认 1900 MiB（给 Telegram 2 GiB 上限留余量）。
- `--max-files N`：本轮最多上传多少个完整文件，便于试跑。
- `--dry-run`：只扫描/统计，不连接 Telegram。
- `--no-pin`：不置顶每个 📁 目录标记。
- `--album-size N`：把同一目录的普通文件按 N 个一组发成 Telegram 文件组（相册），默认 10，可用 2-10；`0/1` 关闭。每组 2-10 条；超过 `--limit` 的大文件仍单独分卷。相册由 Telegram 一次性发送，已经发过的单条消息不能事后合并，只能重新上传。
- `--no-clean-pins`、`--clean-pins-scope`、`--clean-pins-mode`：保留参数兼容，但**当前实际不执行自动清理**，不会取消置顶，也不会删除目录标记。置顶通知气泡请用单独的清理脚本确认后处理。
- `--shutdown`：全部完成后弹出 60 秒倒计时窗口，窗口内可取消；`--shutdown-delay N` 可改秒数。没有图形会话/zenity 时跳过自动关机。
- `--thread-id 44040192`：兼容旧参数，等价于 `--topic 42`（`thread_id >> 20`）。

上传行为与 `tdlib_uploader` 一致：目录之间串行；同一目录内最多 `--parallel` 个普通任务并发；每个目录先发 `📁 path`；启用 `--album-size` 时，同目录普通文件按 2-10 条一组发相册，组内顺序即扫描/文件顺序；大文件先切分卷再逐卷发送，发完删除临时卷；状态文件支持断点续传。上传结束后**不自动取消置顶、不删除目录标记**；需要清理置顶通知气泡时，用独立脚本先确认目标再执行。

## 连接与登录

- `--proxy host:port:secret[:sni]`：MTProxy。`sni` 只用于 fake-TLS 场景，raw 客户端目前只使用前三段；SOCKS/HTTP 代理不支持。
- 首次运行：设置 `--phone`、`--password`（2FA）；验证码可写入文件后用 `--code-file`。登录成功后 TDLib data 目录会保存授权，后续不需要再传验证码。
- `--db-key`：TDLib 数据库加密密钥。aiotdlib 旧库默认是 `YWlvdGRsaWI=`（`aiotdlib` 的 base64）。
- **同一个 `data-dir` 同时只能被一个进程打开**。上传和下载并发时请各用一份 data 副本；不要在生产数据上直接跑测试。

## 环境变量

两个脚本都支持同名环境变量，优先级低于显式 CLI：

```
TG_SRC TG_CHAT TG_TOPIC TG_STATE TG_PART_DIR TG_ALBUM
TG_TDLIB_DATA TG_TDLIB_LIB TG_DB_KEY
TG_API_ID TG_API_HASH TG_PHONE TG_2FA TG_CODE_FILE
TG_PROXY TG_TDLIB_LOG TG_PART_LIMIT TG_PARALLEL
下载额外：TG_DEST TG_LIMIT TG_MAX_MESSAGES TG_EXT TG_MIN_SIZE TG_MAX_SIZE
          TG_SINCE TG_UNTIL TG_MIN_ID TG_MAX_ID TG_IDS TG_FLAT
          TG_SHUTDOWN TG_SHUTDOWN_DELAY TG_SHUTDOWN_CMD
```

## 与 aiotdlib 版本的关系

- `raw_json/` 只关心 JSON 方法和字段；TDLib 升级时通常只需要改请求字段，不需要等绑定作者发版。
- 现有 `tdlib_uploader/`、`tdlib_downloader/` 仍使用 aiotdlib 0.27.6；**1.8.46** 是与其 schema 匹配的版本。
- 若使用 TDLib 1.8.71，请用本目录的 raw 工具，不要把它和 aiotdlib 0.27.6 混用。
- raw 工具已在 1.8.71 实测：文本/文档发送、论坛话题、历史枚举、单文件下载、分卷合并、断点续传。

## 安全提示

- 不要把 `api_hash`、手机号、2FA、`db-key` 提交到 git。
- TDLib data 目录包含账号会话，按敏感数据处理。
- 建议先在 Saved Messages / 小号或 `--max-files 1` 上验证，再对生产话题运行。
