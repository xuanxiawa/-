# 抖音的眼睛（astrbot_plugin_douyin_eye）

主人发抖音分享链接时，她不再回「我打不开」，而是**真的看一遍，然后说自己怎么想**。

## 它做什么

1. 从消息里认出抖音链接（`v.douyin.com` 短链、`douyin.com/video|note|slides/<id>`、`iesdouyin` 分享页）。
2. 解析出标题 / 作者 / 发布时间 / 视频直链（解析器复用 `astrbot_plugin_media_parser` 的
   `DouyinParser`，它自带 a_bogus 签名与 ttwid 注册）。
3. 下载 mp4 到插件数据目录，ffmpeg 抽 4 帧。
4. 把 4 帧交给 `zhipu_vision`（glm-4.6v）写一段画面描述。
5. 把「标题 + 作者 + 时长 + 画面」拼成临时块（`mark_as_temp`，不进历史）挂到本轮用户消息尾部，
   末尾附一句：用你自己的语气说看法，别复述标题、别念简介、别把链接再发一遍。

**不发送任何视频/文件给主人**——要的是她的想法，不是转发。

## 依赖

- `astrbot_plugin_media_parser` 目录必须存在（只当解析库用，平台开关保持全关）。
  目录被删/改名 → 解析器加载失败，她只会回「这个链接我打不开」（启动日志里能看到）。
- `ffmpeg`：`D:\大肥鱼\插件\ffmpeg\bin\ffmpeg.exe` 或 PATH 里的 `ffmpeg`。
- AstrBot 里要有 id 为 `zhipu_vision` 的视觉 provider。

## 数据

`<AstrBot data>/plugin_data/douyin_eye/`

| 文件 | 内容 |
|---|---|
| `cache.json` | 链接 → 标题/作者/时长/描述（6 小时有效） |
| `videos/` | 下载的 mp4，最多留 30 个、总量超 800MB 从最旧的删 |
| `frames/` | 抽出来的 4 帧，最多留 40 个视频的 |

## 已知限制

- 图文作品（图集）只拿得到标题，没有画面描述。
- 解析失败会缓存 5 分钟，期间不再重试，避免每轮都卡一遍。
- 首轮解析 + 视觉约 10–15 秒，回话会慢一点。
- 同一会话 20 秒内只处理一次新链接（连发多条时只认第一条）。
