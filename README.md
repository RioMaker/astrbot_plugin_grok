# Grok AI 全能助手（UUAPI）

AstrBot 插件：通过 [UUAPI](https://uuapi.shop/docs)（OpenAI 兼容网关）调用 **Grok** 的文生图、
图生图、生视频与联网对话能力，并支持被聊天模型作为 **LLM Tool** 直接调用。

成本可控是设计重点：插件内置按人/按群的**调用次数窗口**、**成功配额**、**冷却时间**，
以及**每日刷新总次数**、每月与累计上限和**并发上限**，用于防止 API 费用失控。

## 功能

| 能力 | 指令 | LLM 工具 | 说明 |
| --- | --- | --- | --- |
| 文生图 | `/grok生图 [数量] [尺寸] 提示词` | `grok_generate_image` | 按文字描述生成图片 |
| 图生图 | `/grok生图 提示词` + 附带/引用图片 | `grok_generate_image` | 自动识别消息里的图片走编辑接口 |
| 生视频 | `/grok视频 [时长] [尺寸] 提示词` | `grok_generate_video` | 文生视频 / 图生视频 |
| 对话 | `/grok 内容` | `grok_chat` | 可联网，`auto` 模式由模型自行判断 |
| 额度查询 | `/grok额度` | `grok_quota_status` | 查看余量、冷却与并发 |
| 模型自查 | `/grok模型` | — | 列出当前 Key 实际可见的模型 |
| 帮助 | `/grok帮助` | — | 使用说明 |
| 重置配额 | `/grok重置 [all\|QQ号\|群号]` | — | 仅管理员 |

生成类任务是**异步**的：工具/指令立即返回「已受理」，图片或视频在后台生成，
完成后插件主动把结果发回原会话。这样不会被 AstrBot 默认 60 秒的工具调用超时打断。

## 环境要求

- AstrBot `>= 4.13.0`，Python 3.10+
- 一个 UUAPI API Key，且所在「图片分组」已开通对应的 Grok 模型
- 当前聊天模型支持 Function Calling（否则只会走指令，不会被自动调用）

## 安装

1. 把本仓库放到 AstrBot 的 `data/plugins/astrbot_plugin_grok_uuapi`，
   或在 WebUI 插件页通过仓库地址 / 压缩包安装。
2. 插件管理器会根据 `requirements.txt` 安装 `httpx`。
3. 重载插件后，在插件配置页填写 API Key 与模型名。

## 配置

### API 连接

| 配置项 | 默认值 | 说明 |
| --- | --- | --- |
| `base_url` | `https://uuapi.shop/v1` | 填到 `/v1`；省略会自动补齐，也能识别完整接口路径 |
| `api_key` | 空 | `sk-...` 或 `$环境变量名`（推荐后者，避免密钥落盘） |
| `image_model` | `grok-imagine-image` | 文生图模型 |
| `edit_model` | `grok-imagine-edit` | 图生图模型 |
| `video_model` | `grok-imagine-video` | 视频模型 |
| `chat_model` | `grok-4-fast` | 对话 / 联网模型 |
| `edit_image_field` | `image` | 参考图 multipart 字段名，个别网关要求 `image[]` |
| `extra_headers` | 空 | 额外请求头（JSON），部分中转站会校验 User-Agent |
| `image_timeout` / `video_timeout` / `chat_timeout` | 180 / 600 / 90 秒 | 各接口超时 |
| `max_media_mb` | 60 | 单个返回媒体大小上限 |

> **模型名必须和你的 Key 一致。** 网关的「图片分组」是按 **API Key** 绑定的渠道池，
> 不是请求参数。部署后先执行 `/grok模型` 查看该 Key 实际可见的模型名，再回填配置；
> 填错会在日志里看到 `HTTP 404 接口不存在` 或 `模型不存在` 一类错误。

**鉴权方式**：插件统一发送 `Authorization: Bearer <key>`（网关同时接受 `x-api-key`，
但不接受把密钥放在查询参数里）。

### 权限与群白名单

| 配置项 | 默认值 | 说明 |
| --- | --- | --- |
| `permission_mode` | `admin` | `admin`=仅管理员（**当前默认**）；`member`=白名单群内所有人；`everyone`=所有人 |
| `group_whitelist` | `[]` | 群白名单。**留空 = 不限制任何群（默认全开）** |
| `group_blacklist` | `[]` | 群黑名单，优先级高于白名单 |
| `user_whitelist` | `[]` | 用户白名单，留空 = 不限制 |
| `user_blacklist` | `[]` | 用户黑名单 |
| `admin_bypass` | `true` | 管理员跳过权限、白名单与冷却（全局并发上限仍生效） |
| `allow_private` | `true` | 是否允许私聊使用 |

指令权限与 LLM 工具权限使用同一套判定，不存在「指令被拦但模型仍可调用」的口子。

### 成本管控

四类能力各自有一组限额，另有三个全局总账。**点数即相对成本权重**：
默认生图 1 点、图生图 1.5 点、生视频 10 点、对话 0.2 点，
所以「一次视频 = 十张图」在额度上是等价消耗的。

每类能力的限额字段（`limits.image` / `edit` / `video` / `chat`）：

| 字段 | 默认（生图 / 图生图 / 视频 / 对话） | 说明 |
| --- | --- | --- |
| `cost` | 1 / 1.5 / 10 / 0.2 | 单次消耗点数 |
| `user_cooldown` | 30 / 45 / 300 / 5 秒 | **单人冷却**：两次调用之间的最短间隔 |
| `group_cooldown` | 10 / 15 / 120 / 3 秒 | **单群冷却**：群内所有人共享 |
| `user_attempts` + `user_attempt_window` | 5 次 / 10 分钟 | **单人调用次数窗口**（含失败与拒绝） |
| `group_attempts` + `group_attempt_window` | 20 次 / 10 分钟 | **单群调用次数窗口** |
| `user_quota` + `user_quota_window` | 5 点 / 1 小时 | **单人成功配额**（只有真正出图才计费） |
| `group_quota` + `group_quota_window` | 20 点 / 1 小时 | **单群成功配额** |
| `user_concurrency` / `group_concurrency` / `global_concurrency` | 1 / 2 / 3 | 在途任务并发上限 |

全局总账（`limits` 下，所有能力**合计**口径）：

| 配置项 | 默认值 | 说明 |
| --- | --- | --- |
| `timezone_offset` | `Asia/Shanghai` | **每日刷新的时区**，可填 `UTC`、`8`、`-5` |
| `daily_limit` | 200 点 | **每日总消耗上限**，按上面的时区在零点刷新 |
| `monthly_limit` | 3000 点 | 每月总消耗上限 |
| `total_limit` | 0（不限） | 永久累计上限，适合给试用 Key 设死额度 |

**计数口径**（重要）：

- **调用频率**（`*_attempts`、冷却）在请求受理时计数，**审核拒绝、上游失败也算**，
  避免用失败刷接口；
- **成功配额**（`*_quota`、每日/每月/累计）**只有真正拿到图片/视频/回答才计费**，
  失败、超时、被拒都会释放预留位；
- 所有限额填 `0` 表示不限制；把 `*_window` 设为 `0` 表示该上限按**累计**口径计算；
- 私聊不套用群限额。

<details>
<summary>推荐的几档配置（点击展开）</summary>

**省钱的公开群**

```text
limits.daily_limit            = 60
limits.video.daily 由全局控制，把 video.cost 设为 10
limits.video.user_attempts    = 2   （1 小时 2 次）
limits.video.group_attempts   = 5
limits.video.global_concurrency = 1
limits.image.user_quota       = 5   （每人每小时 5 点）
limits.image.group_quota      = 20
```

按默认值算，一个群每天最多约 20 张图 + 少量视频，成本可预估。

**只给自己用（默认）**

保持 `permission_mode = admin`、`admin_bypass = true` 即可，
此时限额只对非管理员生效，管理员本人不受冷却与配额约束。

**按人限量、不按群限**

把 `group_*` 相关字段设为 `0`，只保留 `user_*` 字段。

</details>

### 生成参数

| 配置项 | 默认值 | 说明 |
| --- | --- | --- |
| `default_image_size` | `1024x1024` | 未指定尺寸时使用 |
| `default_video_size` | `1280x720` | 视频默认尺寸 |
| `default_video_duration` | 6 | 视频默认时长（秒） |
| `video_durations` | `[6, 10, 15]` | 指令中只有出现在此清单的秒数会被识别为时长 |
| `enable_image_edit` | `true` | 自动把消息里的图片作为参考图走图生图 |
| `max_reference_images` | 2 | 单次最多携带参考图 |
| `max_image_size_mb` | 12 | 参考图大小上限 |
| `expected_minutes` / `expected_video_minutes` | 2 / 5 | 受理时告知用户的预计耗时 |

### 对话参数

`search_mode`（`auto`/`on`/`off`）、`system_prompt`、`temperature`、`max_tokens`、
`max_reply_chars`、`show_sources`、`max_sources`、`show_reasoning`、`extra_body`。

### 存储

生成文件写在 AstrBot 数据目录：

```text
data/plugin_data/astrbot_plugin_grok_uuapi/
├── quota.sqlite3          配额与冷却记录（重载/重启都不丢）
├── images/<日期>/          生成的图片
└── videos/<日期>/          生成的视频
```

`retention_days`（默认 7 天）控制媒体文件清理，`0` = 永不清理。
配额记录按 `event_retention_days`（默认 60 天）清理，但**已成功计费的记录会保留**，
以便长期统计成本。

## 使用

```text
/grok生图 一只戴宇航头盔的橘猫，儿童绘本风格
/grok生图 4 3:2 日落海滩风景
/grok生图 把背景换成森林        ← 同时发送或引用一张图片即走图生图
/grok视频 10 夜晚海边的慢镜头
/grok视频 16:9 让人物眨眼微笑   ← 附带图片则为图生视频
/grok 今天的 AI 新闻有哪些
/grok额度
/grok模型
```

尺寸支持比例写法 `1:1`、`2:3`、`3:2`、`9:16`、`16:9`，
或像素写法 `1024x1024`、`1024x1792`、`1792x1024`、`1280x720`、`720x1280` 等。
参数顺序任意。

### 让聊天模型自动调用

插件通过 AstrBot 的 `@filter.llm_tool` 注册了 4 个工具，正常聊天即可触发：

> 帮我画一张雨后车站、撑着透明伞的少女，竖图

模型会调用 `grok_generate_image(prompt="雨后火车站站台，少女手持透明雨伞，地面倒映暖色灯光，日系插画，竖向构图", size="9:16")`。

注意：

- 生成是异步的，工具返回「已受理」**不代表图片已完成**，模型被明确要求不得声称已生成；
- 若工具返回以 `❌` 开头，说明被权限、白名单或额度拒绝，模型会原样转述；
- 如果模型始终不调用工具，请在 WebUI 的 **Tool 管理**中确认
  `grok_generate_image`、`grok_generate_video`、`grok_chat`、`grok_quota_status`
  已启用，并确认当前聊天模型支持 Function Calling。

## 数据与安全

- API Key 支持 `$环境变量名` 写法；日志只记录提示词指纹（`P-xxxxxxxxxx`）与任务号，
  不输出密钥。
- 上游返回的媒体地址会校验协议、端口外的私网地址与文件大小，拒绝
  `file://`、`localhost`、`10.x`、`192.168.x` 等目标，避免被当成 SSRF 入口。
- 参考图仅支持 PNG/JPEG/WebP/GIF，超限会明确拒绝，不会静默退化成文生图。
- 后台任务在受理时冻结发起人、会话来源与参数，群聊里连续请求不会互相串用。

## 常见问题

| 现象 | 排查方向 |
| --- | --- |
| `鉴权失败` | 检查 API Key、是否被引号包裹、是否用了 `$环境变量` 而变量未设置 |
| `接口不存在（HTTP 404）` | 模型名或 base_url 不对；用 `/grok模型` 核对 |
| `上游服务暂时异常` | 网关侧问题，稍后重试；持续出现请查网关公告 |
| `视频生成失败：所有可用接口…` | 该分组未开通视频权限，或视频模型名不对 |
| 一直提示冷却 / 额度不足 | `/grok额度` 查看，管理员可用 `/grok重置` 清零 |
| 模型不调用工具 | WebUI Tool 管理里启用；确认聊天模型支持 Function Calling |
| 图片发不出来 | 确认协议端与 Bot 同机（`fromFileSystem` 需要本地可读） |

## 开发验证

```powershell
python -m pip install -r requirements.txt
python -m pip install pytest
python -m pytest -q
python -m compileall -q .
python -m json.tool _conf_schema.json
```

单元测试使用假的 AstrBot 运行时与假的 UUAPI 客户端，
**不会发出真实网络请求，也不会产生费用**。真实计费链路的验证请先把配额调小，
再用 `/grok生图` 做一次低质量测试。

## 文件结构

```text
main.py           插件入口：指令、LLM 工具、后台任务编排与额度展示
uuapi.py          UUAPI 客户端：图片/视频/对话与响应解析、媒体下载校验
quota.py          SQLite 配额引擎：窗口、冷却、每日/每月/累计、并发
permissions.py    权限、群白名单与管理员门槛判定
media.py          事件图片提取与尺寸/数量/时长参数解析
jobs.py           后台任务池（并发上限、优雅关闭）
storage.py        生成结果落盘与保留期清理
config.py         配置读取与归一化
errors.py         统一错误类型（可展示信息 + 日志详情）
tests/            单元测试与 AstrBot 测试替身
```

## 致谢

接口形状与异步生成编排参考了 [grok2api](https://github.com/chenyme/grok2api) 与
[astrbot_plugin_grok_suite](https://github.com/muqing-kg/astrbot_plugin_grok_suite) 的公开设计；
配额引擎的分层思路参考了同工作区的 `astrbot_plugin_img_gener`。
