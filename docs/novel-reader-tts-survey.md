# 小说阅读与在线朗读调查

2027-01-01 · atv-player `8fdb4330` · 方案与可行性验证，尚未实现产品功能

**建议先交付本地 TXT 阅读、在线 Edge TTS 朗读和按句续读。** 用户选中一句即可从这里听，听到哪句就高亮哪句，暂停后可以接着看。用现有 PySide6 做独立阅读窗口，用独立的 libmpv 音频实例播放合成结果。第二步让 Spider 小说源接入同一个阅读器，再加无 DRM 的 EPUB。现有有声书音频继续沿用播放器。

项目以 Linux 为主，兼顾 macOS 和 Windows。[项目说明](../README.md) · [现有依赖](../pyproject.toml) · [小说阅读待办](TODO.md#L549)

## Edge TTS 实测

在本机 Linux 使用第三方 Python 库 [edge-tts 7.4.3](https://pypi.org/project/edge-tts/7.4.3/) 调用 Microsoft Edge 在线语音。只发送自拟短句，未上传书籍。音色查询返回 6 个 `zh-CN` 声音，分别为晓晓、晓伊、云健、云希、云夏、云扬。建议默认 `zh-CN-XiaoxiaoNeural`，提供 `zh-CN-YunxiNeural` 试听，后台刷新列表并缓存上次成功结果。列表请求失败时仍可尝试已选声音。

| 语音与样本 | Python | 首包 | 收完整段 | MP3 大小 | 句界数 |
| --- | --- | ---: | ---: | ---: | ---: |
| 晓晓，两句短文 | 3.11 | 1.56 秒 | 2.04 秒 | 28,800 字节 | 2 |
| 云希，对话和重复句 | 3.12.13 | 1.95 秒 | 2.78 秒 | 36,720 字节 | 4 |
| 晓晓，换行、时刻和页码 | 3.12.13 | 2.10 秒 | 5.10 秒 | 57,888 字节 | 3 |

每组测一次，从创建请求计时。首包只代表收到第一块音频。项目环境的 `mpv.MPV(ao="null", vo="null", video=False)` 读取首个 MP3 得到 4.80 秒，1.5 倍速推进后暂停，两次读取位置均为 0.792 秒。没有实际外放、评测听感、测长时间限流或验证三平台发行包。短句实测支持先做分段播放，无法保证长篇无间隙。

### 用自拟文本复测

临时环境运行 `uv run --no-project --python 3.12 --with edge-tts==7.4.3 python probe.py`。下列探针只打印事件和长度。实现时应把音频块按顺序写入临时文件。接口和时间单位见 [Communicate 源码](https://github.com/rany2/edge-tts/blob/7.4.3/src/edge_tts/communicate.py) 和 [常量](https://github.com/rany2/edge-tts/blob/7.4.3/src/edge_tts/constants.py)。

```python
import asyncio
import time

import edge_tts


async def main():
    start = time.perf_counter()
    request = edge_tts.Communicate(
        "“等一下！”他喊道。小猫回头了。小猫回头了。",
        voice="zh-CN-YunxiNeural",
        boundary="SentenceBoundary",
        max_retries=1,
    )
    size = 0
    async with asyncio.timeout(20):
        async for event in request.stream():
            if event["type"] == "audio":
                if not size:
                    print("首包秒数", time.perf_counter() - start)
                size += len(event["data"])
            elif event["type"] == "SentenceBoundary":
                print(event["offset"] / 10_000_000, event["duration"] / 10_000_000)
    print("字节数", size, "总秒数", time.perf_counter() - start)


asyncio.run(main())
```

## 阅读和朗读如何衔接

1. **统一正文。** 以书、章、章内原文区间为基础。换行统一为 LF，保留段落和标点。位置用 Python 字符下标，区间左闭右开。分句时保留引号和省略号，遇到超长无标点段落按短语或长度拆分。只对送去朗读的副本做替换，保留到原文的映射。
2. **排版。** 只读 [QTextEdit](https://doc.qt.io/qt-6/qtextedit.html) 用 `setPlainText` 加载当前章，提供目录、按屏滚动、字号、行距、阅读宽度、浅深色及全屏。用 `cursorForPosition` 定位点击处，`ExtraSelection` 高亮，保留用户选区。用户手动滚走后暂停跟随，点“回到朗读位置”再跟随。
3. **调度。** 在专用工作线程里运行 asyncio 循环，向 Qt 主线程发信号。首段取一两句，后续尝试按段落合并约 80–160 字，最多提前合成下一段。长度是待调参数。每段收全 MP3 和句界后原子提交，边播边准备下一段。先验证段间停顿，再决定是否需要流式播放。用项目已有的 [python-mpv](../src/atv_player/player/mpv_widget.py#L645) 单独建音频实例，避免视频窗口、弹幕和视频历史副作用。
4. **同步。** 按播放器的媒体时间 `time-pos` 查找起点不晚于当前位置的最后一个句界。暂停、倍速、回跳都按同一时间轴重新定位。在线返回事件的时刻不能充当播放时刻。优先由 mpv 调整倍速和音量，换音色或改变合成参数才需要重新合成。切章、跳读、换音色或关闭时取消旧请求，按会话序号丢弃迟到的音频、信号和结束事件。只在自然播完时前进。
5. **交互。** 提供“从这里朗读”、暂停/继续、上一句/下一句、上一章/下一章、自动续章和本章结束停止。已合成段内跳句直接定位，未合成时从目标句请求。切换到视频播放时先暂停朗读。重启恢复阅读位置，等待用户主动开始朗读。

**实测发现两个容易错位的地方。**

- 云希样本返回的文本依次为“等一下！”、“他喊道。”和两次“小猫回头了。”，首句原有的外层引号被省略。四个起点为 0.100、1.2375、2.500、4.125 秒。第一句按时长计算到 1.2875 秒，与下一句重叠 50 毫秒。应按起点切换高亮，匹配时从上次匹配末尾向前扫描，跳过服务省略的引号和空白并映射回原文。切勿从章首反复查找相同文字。对不齐时只高亮本段。
- PySide6 6.11.1 离屏实测，`序章\n他向前走。🌙她回头。` 中“她”的 Python 下标为 9，[QTextCursor](https://doc.qt.io/qt-6/qtextcursor.html#setPosition) 所需位置为 10。应在渲染边界做 UTF-16 双向换算。另用 720×600 窗口重复 90 个中文字符加换行，调用 `setPlainText`、取文档高度并处理事件，9,100 / 91,000 / 910,000 字符单次约 9 / 32 / 284 毫秒。无章节长文也要分段显示，避免整本反复排版。

## 内容从哪里来

| 入口 | 建议做法 | 依据 |
| --- | --- | --- |
| 本地 TXT | “打开小说”单独选择文件，后台建目录。按 BOM、严格 UTF-8、GB18030 尝试，提供编码预览和手选。识别章、节、卷、回，保留首章前的序言，无标题时按段落分块 | 当前 [直播源](../README.md) 和 [插件导入](../src/atv_player/ui/plugin_manager_dialog.py#L939) 已使用 TXT，需区分入口 |
| Spider 小说 | 沿用分类、搜索、收藏和分卷目录，按章请求纯文本。小说标签直达独立窗口 | [漫画协议](python-spider-plugin-development-guide.md#L423)、[目录解析](../src/atv_player/plugins/controller.py#L1386)、[窗口分流](../src/atv_player/ui/main_window.py#L7716) |
| EPUB | 先支持无 DRM、可重排的文字书。以 spine 确定默认阅读顺序，导航目录用于标题和锚点。提取段落，禁止运行脚本或自动取外部资源 | [W3C EPUB 3.3](https://www.w3.org/TR/epub-33/#sec-spine-elem)、[EPUB 导航文档](https://www.w3.org/TR/epub-33/#sec-nav) |

**拟议的 Spider 扩展**。下例尚未在宿主实现。列表、搜索和详情都声明 `vod_tag="novel"`，章节用稳定的非 URL 标识。沿用 `playerContent`，正文走独立字段，避免正文中的 `#`、`$` 和换行被目录解析器拆开。

```python
# 详情中的书目
book = {
    "vod_id": "book42",
    "vod_name": "河湾",
    "vod_tag": "novel",
    "vod_play_from": "第一卷",
    "vod_play_url": "第一章$ch01#第二章$ch02",
}
# playerContent("第一卷", "ch01", []) 的返回值
chapter = {"type": "novel", "text": "雨停了。\n小船驶入河湾。"}
```

[列表映射](../src/atv_player/controllers/browse_controller.py#L203)已保留标签。需在[占位窗口选择](../src/atv_player/ui/main_window.py#L5830)和详情返回时各判断一次。在 [SpiderPluginController](../src/atv_player/plugins/controller.py#L3056) 中先提取并校验正文，再走相应分支。现有方法会把整个响应传给[日志格式化函数](../src/atv_player/plugins/controller.py#L115)，因此必须在记录响应前移除正文，只记类型、长度、耗时和错误类别。空章给出重试或跳过，音频链接依旧交给原播放器。

同工作区 `novel-reader@0fca640` 可参考 `novel_reader/utils/parser.py`、`utils/ebook_converter.py`、`core/edge_tts.py` 和 `core/player.py`。实际默认调用 Edge TTS 和 QMediaPlayer。用自拟样本复测，`parse_txt_preserve_format` 丢弃了首章前的文字，`smart_split_chunks` 对 501 字符单句即使设 60 仍返回整句。借鉴分章和后台任务设计时要覆盖这两个边界。该项目仅作本地对照，运行 atv-player 无需依赖其目录。

## 进度、隐私与失败恢复

- **分开记住看到哪和听到哪。** 建议在当前用户的 `app_data_dir()` 下建 `novel.sqlite3`，用来源、作品 ID、稳定章 ID 定位，保存章内容摘要、视口首字、当前朗读句起点、最近操作模式。章节重排按 ID 找回。正文改版时先校验段落摘要，无法定位就提示并回章首。暂停、切章、关闭立即落盘，预合成不推进进度。
- **历史要有显式类型。** 首版可从“最近阅读”恢复。合入统一历史前要扩展 [HistoryRecord](../src/atv_player/models.py#L619) 和 [SQLite 仓储](../src/atv_player/local_playback_history.py#L21)，为旧记录迁移类型。当前 [历史页](../src/atv_player/ui/history_page.py#L1248) 把 `no_sync` 显示为页码，[主窗口](../src/atv_player/ui/main_window.py#L7166) 据此打开漫画。小说按章和百分比展示，`no_sync` 只管[同步排除](../src/atv_player/playback_sync_service.py#L245)。同时更新[启动恢复](../src/atv_player/app.py#L2821)。
- **在线范围透明。** 第一次点朗读时说明将发送当前及预读片段至微软在线服务。仅阅读、打开目录和恢复历史均不发送正文。默认只保留会话临时音频，结束清理。若增加持久缓存，按用户隔离，键包含文本摘要、语音、合成参数及版本，音频与句界一起清除。项目的 [app_cache_dir](../src/atv_player/paths.py) 由各用户共用，需格外注意。
- **网络失败留在原句。** 连接超时、限流或缺音频时有限退避，避免与库内重试叠加。中途失败丢弃半段，重新创建请求。仍失败则暂停并给出“重试本段 / 继续阅读”。提供可选的本地语音切换。第三方客户端的[许可及依赖](https://pypi.org/project/edge-tts/7.4.3/)与在线服务的使用条件需分别核实，发布前检查分发条款、代理、TLS 证书及打包后的实际连接。

## 可选离线后备

本机 [Qt TextToSpeech](https://doc.qt.io/qt-6/qttexttospeech-engines.html) 的 `speechd` 在桌面会话报告朗读和暂停恢复能力，普通话声音出现在 `C` 列表，直接指定 `zh_CN` 出错。应允许试听和手选。另用本机 eSpeak NG 的 `cmn`、Piper 1.4.0 的旧版华言模型分别合成了 WAV，并通过 libmpv 静音解码。实测模型和配置摘要与 [v1.0.0 文件](https://huggingface.co/rhasspy/piper-voices/tree/v1.0.0/zh/zh_CN/huayan/medium)一致，[模型卡](https://huggingface.co/rhasspy/piper-voices/blob/v1.0.0/zh/zh_CN/huayan/medium/MODEL_CARD)标注训练数据许可未知。首版无需捆绑引擎和模型。

## 建议交付次序和验收

1. **本地阅读。** 两本 TXT、不同编码、带序言和无标题长文均可打开。改字号、调窗口、切用户、重启后回到对应原文。停网仍能阅读。
2. **在线朗读。** 加入并锁定 `edge-tts`。用模拟事件测试重复句、引号、emoji、缺句界、断网、取消、切音色、关窗和跨章。用真实晓晓与云希做独立联网验收，记录按下到出声、段间停顿、连续半小时失败次数和跳读延迟。确认暂停与回跳时高亮准确，停止后不会再出声。
3. **来源和历史。** 用最小测试插件验证列表、详情、点章、空章、收藏和历史恢复。再测 EPUB 目录与正文次序。复查诊断包无书籍正文，旧漫画和视频历史仍正常，三个系统的发行包均能试听。

本次已运行 `QT_QPA_PLATFORM=offscreen .venv/bin/python -m pytest -q tests/test_manga.py tests/test_manga_routing_ui.py`，36 项通过。覆盖现有漫画逻辑和窗口路由，小说功能仍待开发。
