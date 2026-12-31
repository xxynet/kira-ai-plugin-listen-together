# 一起听歌（Listen Together）

插件 ID / 目录名：`kira-ai-plugin-listen-together`。作者：`xxynet`。

这是 KiraAI 的「一起听歌」插件。安装后，KiraAI 会加入一个 Aura Music 房间，和用户一起搜歌、点歌、控制播放，并在对话里知道当前正在听什么。

KiraAI 自己不播放声音。声音仍由房间里各用户设备上的浏览器播放；本插件负责同步和控制房间状态。

## 依赖

- KiraAI `>= 3.0.0`（开发时对照 `v3.5.6`）
- Aura Music：使用支持房间命令回执和 Agent token 的版本。

## 安装

1. 将本仓库放到 KiraAI 的 `data/plugins/kira-ai-plugin-listen-together/`，或在 WebUI 中用仓库 URL / ZIP 安装。
2. 在 Aura Music 中准备好房间。账号模式需要一个普通登录账号；如果希望长期稳定在线，可在服务端为该账号创建 Agent token。
3. 打开 KiraAI WebUI → 插件 → 一起听歌，填写配置并启用。

运行时数据写在 `data/plugin_data/kira-ai-plugin-listen-together/`，包括持久化的 `client_id` 和登录令牌，不会写进插件源码目录。

## 配置项

| 配置 | 默认 | 说明 |
| --- | --- | --- |
| `server_url` | 空 | Aura Music 地址，例如 `http://127.0.0.1:5237` |
| `room_id` | 空 | 全局房间号。所有会话共用这一个房间 |
| `identity` | `account` | `account` 登录账号，或 `guest` 游客 |
| `username` / `password` | 空 | 账号模式的登录凭据 |
| `agent_token` | 空 | 可选。Aura Music 签发的 `aura_agt_...`，填写后不必保存密码 |
| `display_name` | `KiraAI` | 游客模式在成员列表中的显示名 |
| `allowed_sessions` | 空 | 留空表示所有会话可用 |
| `auto_connect` | 开 | 启动后自动连接 |
| `command_timeout` | `5` | 等待命令结果的秒数 |
| `allow_remove` | 开 | 是否允许删歌 |
| `announce_track_change` | `off` | `notice` 时在切歌后通知指定会话 |
| `announce_session` | 空 | 切歌通知的目标会话 |

## 两种身份模式

### 登录账号（默认）

插件使用普通 Aura Music 账号加入房间，显示名为该账号的用户名。

优先使用 `agent_token`；否则登录并在 access token 到期前自动刷新。刷新失败后，下一次重连会重新校验身份；过期或无效凭据会被服务端明确拒绝，不会假装仍是登录成员。

房主始终拥有控制权。普通成员能否播放或点歌，取决于房间的 `permissions.member`。

### 游客

不提交任何凭据，只带 `display_name` 加入。能否搜到歌以外的操作，取决于房主给游客的 `control` / `edit` 权限。权限不足时，KiraAI 会直接说明没有权限，而不会声称已经切歌或点歌成功。

游客仍然可以调用搜索接口，因为 Aura Music 的网易云搜索不要求登录。

## 工具

能力全部通过 LLM 工具暴露，没有斜杠命令：

- `aura_search_song`：搜索歌曲
- `aura_play_song`：点歌并播放；已在队列中则跳到该首
- `aura_add_to_queue`：只加入队列
- `aura_playback`：播放 / 暂停 / 下一首 / 上一首
- `aura_seek`：跳转进度
- `aura_set_play_mode`：列表循环 / 单曲循环 / 随机
- `aura_remove_song`：删歌（可在配置中关闭）
- `aura_now_playing`：查看当前播放
- `aura_room`：查看连接、加入或离开房间

每次 LLM 请求时，如果当前会话允许且已经连上房间，插件会在最新一条用户消息的开头添加独立的 `<system_reminder>` 块，包含当前歌曲、进度、模式、成员和队列摘要。该块仅用于本次请求，不写入系统提示词或聊天历史。

## 开发与测试

```bash
python -m pip install pytest pytest-asyncio httpx websockets ruff fastapi uvicorn
python -m pytest tests -v
python -m ruff check .
python -m ruff format --check .
```

单元测试不需要启动 KiraAI。

### 真实 KiraAI 加载与工具调用

1. 克隆 KiraAI `main`，把本仓库放到 `data/plugins/kira-ai-plugin-listen-together/`。
2. 启动 Aura Music，并准备好房间和登录账号。
3. 启动本地模拟 LLM，再按 KiraAI 的方式启动：

```bash
python scripts/mock_openai.py --port 18080 --log /tmp/listen-together-mock-llm.jsonl
# 在 KiraAI 目录
python main.py --env dev
python /path/to/kira-ai-plugin-listen-together/scripts/verify_kiraai.py \
  --kiraai http://127.0.0.1:5267 \
  --aura http://127.0.0.1:5237 \
  --room listen1 \
  --username kira \
  --password kira-pass \
  --kiraai-log /tmp/kiraai-runtime.log \
  --webui-json /path/to/KiraAI/data/webui.json
```

`verify_kiraai.py` 会登录 WebUI，确认插件被发现并启用，读写配置 schema，检查 9 个工具已注册，再用 WebChat 走一遍模拟 LLM 的 tool call，并核对发给模型的请求里出现了 `llm_request` 注入的正在播放上下文。WebChat 不需要真实聊天平台账号。

### 短时 access token 刷新与重启重连

下面的脚本会单独拉起一份测试用 aura-music，只在该进程设置 `AURA_ACCESS_TOKEN_MINUTES=1`，不会改变服务端默认的 30 分钟有效期：

```bash
python scripts/verify_token_refresh.py --start-server \
  --backend-dir /path/to/aura-music/backend
```

它会让插件在 60 秒 token 下保持登录并连续执行命令，跨过多次过期后仍是原账号；然后再重启测试服务端，确认插件能重新连上房间。
