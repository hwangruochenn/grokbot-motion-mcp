# M1 录音、字幕与底片

M1 用口播稿作为字幕文案的依据，用确认后的录音确定时间。Grokbot 可以负责写稿、听审、调整补录时间和制作最终 SRT。Perihelion 接收字幕，创作者随后确认正式底片。

## Grokbot 回传最终 SRT

用下文的 `init` 将稿件和最终音轨导入新项目。已经用本地 `repair` 完成补录的项目可以直接确认补录后的音轨。试听后运行 `confirm-audio`，再运行 `brief`，把返回的 `project_id`、`audio_sha256` 和 `revision` 给 Grokbot。

为当前期项目启动 MCP 服务。远程连接用现有 HTTPS 隧道和 Token。

```powershell
$python = '.\.venv\Scripts\python.exe'
$project = 'E:\workspace\my-video'
& $python -m perihelion.mcp_server --m1-project $project --no-auto-seed
# Grokbot 通过现有 HTTPS 隧道连接时
& $python -m perihelion.mcp_server --m1-project $project --no-auto-seed --transport streamable-http --port 8001 --require-token
```

Grokbot 调用 `submit_m1_subtitles`。SRT 本身包含字幕正文和时间码，直接传文件内容即可。

| 参数 | 来源 |
|---|---|
| `project_id` | 确认音轨后最新 `brief` 的 `project_id` |
| `audio_sha256` | 同一份 `brief` 的 `audio_sha256` |
| `expected_revision` | 同一份 `brief` 的 `revision` |
| `srt_text` | Grokbot 生成的完整 SRT 正文，保留换行 |
| `request_id` | 每次新提交生成一个 UUID，超时后保留同一个 ID 和全部原始参数 |

回执包含项目修订号、字幕条数和底片确认状态。同一个请求重复提交会返回当时的回执。收到回执后，可用 `export-srt` 导出字幕，再按第 4 节确认正式底片。若重新编辑了录音，确认新版本并给 Grokbot 最新 `brief`。

超时或连接中断时，先用 `get_m1_subtitle_request` 传 `project_id` 和 `request_id` 查询。返回 `committed` 即可使用回执。`not_found` 表示当前还没有提交记录，可以保留全部原始参数重试。数据库会在同一事务内保存字幕修订和回执。重复使用同一 ID 传不同参数会被拒绝。

使用仓库里的发送端时，将上表五个参数保存为 UTF-8 JSON，运行下方命令。它会对暂时性故障做有上限的指数退避与随机抖动，在重发之前查询历史结果。若用 Grokbot 自己的 MCP 客户端，按相同协议查询与重传。

```powershell
& $python -m perihelion.projects.subtitle_delivery --endpoint 'http://127.0.0.1:8001/mcp' .\submit.json
```

以下是本地导入、补录和手工对齐的命令。走 Grokbot 回传时，可以跳过第 3 节的手工对齐。

## 1. 导入录音和稿件

在 Perihelion 仓库中使用 PowerShell。准备 UTF-8 稿件，每句一行。已有的识别字幕可以通过 `--draft-srt` 一起导入，方便比较误读和漏读。

```powershell
$python = '.\.venv\Scripts\python.exe'
$project = 'E:\workspace\my-video'
& $python -m perihelion.projects --project $project init --audio .\voice.wav --script .\script.txt
& $python -m perihelion.projects --project $project brief
```

`brief` 输出当前录音路径、文件哈希、稿件和可选识别字幕。把这些信息与录音交给能听音频的助手，请它标出漏读、需要重录的句子和建议裁剪区间。识别错词时，先听录音确认原话，能听清的就按稿件校对。

## 2. 应用补录并确认录音

下面的 `repair.json` 把当前录音的 `[1000, 2000)` 毫秒替换为补录文件的 `[200, 2200)` 毫秒。文件路径可相对于计划文件，录音哈希取自 `brief`。对漏读句子做插入时，起点和终点写成同一个时间。

```json
{
  "audio_sha256": "当前录音哈希",
  "edits": [
    {
      "line_id": "L002",
      "start_ms": 1000,
      "end_ms": 2000,
      "replacement_file": "pickup.wav",
      "replacement_span": {"start_ms": 200, "end_ms": 2200}
    }
  ]
}
```

```powershell
& $python -m perihelion.projects --project $project repair .\repair.json
& $python -m perihelion.projects --project $project brief
& $python -m perihelion.projects --project $project confirm-audio '<试听通过的录音哈希>'
```

试听 `brief` 中的 `audio_path`。补录比原句长时，后续录音随之推迟。需要再次补录时，用当前音轨重新制定计划。每次变更保存在项目的 SQLite 库中，可以用 `show --revision 1` 查看初次导入。不需要补录时，可以直接试听并确认原始录音。

## 3. 对齐最终字幕

听最终录音，给每句填写实际区间。按稿件顺序列出所有句子，确认舍弃的句子把 `span` 写为 `null`。下面的 `alignment.json` 使用确认后录音的哈希。

```json
{
  "audio_sha256": "确认后的录音哈希",
  "lines": [
    {"line_id": "L001", "span": {"start_ms": 0, "end_ms": 1000}},
    {"line_id": "L002", "span": {"start_ms": 1000, "end_ms": 3000}},
    {"line_id": "L003", "span": null}
  ]
}
```

```powershell
& $python -m perihelion.projects --project $project align .\alignment.json
& $python -m perihelion.projects --project $project export-srt .\final.srt
```

## 4. 确认底片并交给 M2

`visuals.json` 的 `timeline` 决定素材放在全片哪里，`source` 决定截取原视频哪一段。视频源区间与全片区间需等长。底片类型支持真人 `presenter`、录屏 `screen`、其他视频 `video`、图片 `image`、纯色 `background` 和留空 `empty`。固定背景用 `color`，图片只填 `file`。全片都先留空时，提交 `"shots": []`。

```json
{
  "audio_sha256": "确认后的录音哈希",
  "shots": [
    {
      "kind": "presenter",
      "timeline": {"start_ms": 1000, "end_ms": 3000},
      "file": "presenter.mp4",
      "source": {"start_ms": 5000, "end_ms": 7000},
      "locked": true
    }
  ]
}
```

```powershell
& $python -m perihelion.projects --project $project confirm-visuals .\visuals.json
& $python -m perihelion.projects --project $project handoff
```

`handoff` 输出最终录音、带 ID 的逐句字幕、稿件、底片区间和锁定状态，供 M2 使用。
