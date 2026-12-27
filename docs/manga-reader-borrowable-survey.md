# 漫画阅读器功能调查（阅读体验优化）

> 调查目的：为 atv-player 的漫画阅读窗口（`src/atv_player/ui/manga_window.py`，PySide6）找出值得借鉴的功能，按"桌面端键盘 + 鼠标"的使用场景做差距分析。
> 调查对象：移动端 Mihon / Komikku / Kotatsu / TachiyomiJ2K / Pica Comic / legado；桌面端 YACReader / CDisplayEx / MComix / NeeView / openComic；网页端 Komga / Kavita / Suwayomi-WebUI；国内漫画产品（哔哩哔哩漫画、腾讯动漫、快看漫画、拷贝漫画）。
> 来源：各仓库源码、README 与官方帮助页（2026-12 抓取，当时各仓库的默认分支）。国内产品没有公开的阅读器帮助页，涉及它们的条目是二手信息，已标"未核实"。Koodo Reader、Readest、Honeyview 只确认了存在漫画/CBZ 支持，未深入。
> 日期：2026-12-27

## atv-player 现状（调查起点）

- **布局**：单页 / 连读（默认）。高宽比 ≥ 2.2 的图按条漫处理（适应宽度 + 纵向滚动）；长页按 4096px 分块渲染，像素总量封顶。没有页间距、侧边留白、双页、阅读方向。
- **缩放**：自动 / 适应窗口 / 适应宽度 × 倍率（25%–400%，步进 1.25，`+` `-` `0`）。
- **导航**：`←/→` 跳整张；`Space` / `Backspace`、点击阅读区左右三分之一、翻页按钮 翻一屏（0.9 视口高），到头才翻页或跨章；`PgUp/PgDn`、`Ctrl+←/→` 换章；`Home/End` 首末页；滚轮滚动，到头继续滚翻页（整格立即翻，触控板须停留 0.4s）；左键拖动；页码滑块。
- **界面**：标题栏、底栏、侧栏（标题、卷、章节列表、详情与收藏）；`H` 隐藏界面；`F11` 全屏；阅读区右键菜单；隐藏界面或全屏时，显式翻页会在顶部报"章节 · 页码"。
- **加载**：向前预取 12 张（本章不足时从下一章开头补齐，只到下一章）；内存 LRU 256MB、磁盘 512MB；失败的页点击重试。
- **进度**：只存本机，按"章节 + 页"续读。

## 各家功能清单

括号里是实现该功能的产品；出处只列关键文件，均为各仓库内的路径。

### 1. 阅读模式与布局

| 功能 | 谁有 | 出处 / 备注 |
| --- | --- | --- |
| 双页并排 | YACReader、CDisplayEx、MComix、NeeView、Komga、Kavita、Suwayomi、Kotatsu、Pica Comic、Komikku、Mihon（新渲染器 `DualPageView`） | Komga 布局 `DOUBLE_PAGES` / `DOUBLE_NO_COVER`；Kavita `LayoutMode` Single / Double / DoubleReversed；NeeView `IsSupportedSingleFirstPage` / `IsSupportedSingleLastPage` |
| 宽页单独显示或对半切分 | YACReader（缝隙检测 `doublePageSeamRatio`）、MComix（`SHOW_DOUBLE_AS_ONE_WIDE`）、NeeView（`IsSupportedWidePage` / `IsSupportedDividePage`）、Komga、Mihon（`pref_dual_page_split`） | NeeView 是唯一把"单页模式切分宽页"与"双页模式把宽页当两页"做成两个独立开关的 |
| 日漫方向（从右到左） | 全部桌面/网页端；移动端 Mihon、Kotatsu、Pica Comic、legado | Komga 在 RTL 下直接互换 `←/→`；YACReader 的 `←/→` 不随方向互换（`J` 只影响双页拼合顺序） |
| 竖向连读（条漫） | YACReader（`FileType.WebComic` 自动开启）、CDisplayEx 移动版、NeeView（全景）、openComic、Komga、Kavita、Suwayomi、Mihon、Pica Comic、legado | Suwayomi 分 `WEBTOON` 与 `CONTINUOUS_VERTICAL` 两种 |
| 按内容自动选模式 | YACReader（`FileType` Comic / Manga / WesternManga / WebComic / Yonkoma）、Suwayomi（`shouldUseAutoWebtoonMode`，默认开）、Kotatsu（`isReaderModeDetectionEnabled`，默认开） | |
| 页间距 / 侧边留白 | Komga（留白 0–40%）、Suwayomi（`pageGap` 0–20px）、MComix（2px）、NeeView、Mihon（`pref_webtoon_side_padding` 0–25%） | |

### 2. 缩放与适配

| 功能 | 谁有 | 出处 / 备注 |
| --- | --- | --- |
| 适应宽度 / 高度 / 整页 / 原始尺寸 | 全部 | YACReader `FitMode { ToWidth, ToHeight, FullRes, FullPage }`；Komga `ScaleType { SCREEN, WIDTH, HEIGHT, ORIGINAL, WIDTH_SHRINK_ONLY }`；Mihon 另有 `STRETCH`、`SMART_FIT` |
| 以鼠标位置为锚点缩放 | YACReader（`applyZoomAtAnchor`，缩放时先出低清预览，250ms 后重绘）、Mihon（Ctrl+滚轮，每格 1.25 倍） | Mihon 的步进与 atv-player 现用的 1.25 相同 |
| 放大小图 | YACReader（`ENLARGE_IMAGES`，默认开）、MComix（`stretch`） | |
| 放大后翻页先平移 | Mihon（`pref_navigate_pan`） | 平移到头才翻页 |
| 裁边（去白边） | Mihon、Kotatsu、CDisplayEx、Suwayomi（`shouldCropBorders`，默认关）、NeeView | Mihon 算法在 `mihonapp/subsampling-scale-image-view` 的 `library/src/main/cpp/crop/borders.cpp`：灰度化后按 0.75 阈值判定黑/白，先取边缘主色，再从四边向内找第一条有内容的行/列；边缘黑白混杂则该侧不裁 |
| 缩放算法可选 | YACReader（Nearest / Bilinear / Bicubic / Lanczos，默认 Lanczos）、MComix、NeeView | |

### 3. 导航（键盘 + 鼠标）

**各家快捷键（默认值）：**

| 产品 | 翻页 | 滚动 | 换章/换本 | 其它相关键 |
| --- | --- | --- | --- | --- |
| YACReader | `←/→` | `↑/↓`；`Space` / `B` = 单步平滑滚动约 80% 视口 | `Ctrl+←/→` 上一本/下一本 | `A` 循环适配模式，`+ -` / `Ctrl+0` 缩放，`I` 信息条，`S` 封面流跳页，`G` 跳页，`Z` 放大镜，`D` / `J` 双页 / 日漫双页，`F` 全屏，`H` 隐藏工具栏；`PgUp/PgDn` 默认无绑定 |
| CDisplayEx | `PgDn/PgUp`，双击左键 = 下一页 | 滚轮（页尾再滚才翻页，可配尝试次数） | `XButton1/XButton2` 下一文件/上一文件 | `Home/End`，`F11`，Ctrl+滚轮缩放，Shift+滚轮横向滚动，中键拖动 |
| MComix | `PgDn/PgUp`、`Backspace`；`Alt+←/→` 按阅读方向翻页 | `↑↓←→` 逐像素滚动（默认 50px） | `Shift+PgUp/PgDn` ±10 页 | `G` 跳页，小键盘 1–9 滚到九宫格方位，`b/w/h` 适宽/适高/适配 |
| Komga | `←/→`（竖排模式 `↑/↓`） | — | — | `L/R/V/W` 切换方向，`C/D` 循环缩放/布局，`P/N` 留白/页间距，`T` 缩略图，`H` 帮助 |
| Kavita | `←/→`、`↑/↓` | — | — | `G` 跳页，`B` 或双击加书签，`Space` 开关菜单 |
| Suwayomi | `←/→` 或 `A/D` | `↑/↓` 或 `W/S` | `,` / `.` 上一章/下一章 | `Space` 开关定时自动滚动，`B/V` 调速，`M` 菜单，`I/F` 循环缩放，`R/T` 循环模式/方向；每个键可改、可绑多个 |
| Mihon（外接键盘） | `←/→`（跟随点击分区语义）、`Ctrl+←/→` 固定翻页、`↓/PgDn`、`↑/PgUp` | 按住方向键条漫匀速滚动（约 5 秒一屏） | `N` / `P` | Ctrl+滚轮缩放 |
| Pica Comic（桌面） | `←/↑` 上一页，`→/↓` 下一页 | — | — | `F12` 全屏 |

**共识与分歧：**

- 共识：`←/→`（或 `↑/↓`）翻页；`Home/End` 首末页；`+ -` 缩放；`F` 或 `F11` 全屏；`Esc` 退出；鼠标侧键 = 前进/后退；Ctrl+滚轮缩放。
- `Space` 没有共识：YACReader 是单步滚动，Kavita 是开关菜单，Suwayomi 是开关定时自动滚动，MComix 未绑定。atv-player 现在的"翻一屏"与 YACReader 最接近（0.9 对 0.8 视口高）。
- `↑/↓` 除 CDisplayEx 外都有绑定（滚动或翻页）。
- 双击：CDisplayEx = 下一页，Kavita = 加书签，Mihon = 缩放（可关）。
- 桌面端（YACReader / MComix / CDisplayEx / NeeView）快捷键全部可重定义；网页端基本写死。

**其它导航机制：**

| 功能 | 谁有 | 出处 / 备注 |
| --- | --- | --- |
| 滚轮到页尾再滚才翻页 | YACReader（`wheelStop` 二段式，可改为"滚一格即翻页"或禁用）、CDisplayEx（`Scrolling attempts before changing page`）、MComix（`number of key presses before page turn`，默认 3） | atv-player 已有同类机制 |
| 自动滚动 / 自动翻页 | Suwayomi（`autoScroll` 间隔 0.5–60 秒，可平滑）、Mihon（间隔 1–30 秒，触摸即停）、legado（"自动滚动"与"自动翻页"二选一）、Kotatsu（速度 0–1）、NeeView（`ToggleAutoScroll`）、MComix（幻灯片，滚动式，可跨文件） | 国内条漫产品的"自动播放"同类（未核实） |
| 鼠标侧键 | YACReader（Back / Forward 翻页）、CDisplayEx（跨文件）、MComix / NeeView（可绑） | |
| 点击分区可配置 | Mihon（`NavigationMode` 五种 + 水平/垂直反转 + 首次使用显示分区图）、Kotatsu（3×3 宫格，单击与长按各选动作）、legado（9 宫格，14 种动作）、Pica Comic（翻页区宽度 0–50% + 反转）、Suwayomi（`tapZoneLayout`） | |
| 条漫点击滚动步长 | Mihon（3/4 屏） | atv-player 是 0.9 屏 |
| 手柄 | TachiyomiJ2K（`GamepadInput.kt`）、openComic | |

### 4. 阅读时的覆盖层与信息

| 功能 | 谁有 | 出处 / 备注 |
| --- | --- | --- |
| 页码覆盖层 | YACReader（`I` 开关，可带时间）、Suwayomi（`shouldShowPageNumber` + 可选进度条）、Mihon、Pica Comic、legado（页脚：章节 / 页码 / 总进度可逐项开关） | atv-player 只在显式翻页时短暂提示 |
| 缩略图总览 / 跳页 | YACReader（`S` 封面流）、Komga（`T`）、MComix（缩略图栏）、NeeView（FilmStrip）、CDisplayEx 移动版 | |
| 书签 | YACReader（`Ctrl+M` 加，`M` 列表）、Kavita（`B` 或双击）、Mihon（章级）、Kotatsu（页级，可在详情页浏览） | |
| 全屏时自动隐藏全部界面 | MComix（默认开）、Suwayomi（`shouldEnterFullscreen`） | atv-player 进全屏即隐藏界面，已有 |
| 保持屏幕常亮 | Mihon（`pref_keep_screen_on_key`） | 桌面阅读器未见同类设置（未核实） |

### 5. 外观与滤镜

| 功能 | 谁有 | 出处 / 备注 |
| --- | --- | --- |
| 阅读区背景色 | YACReader（自定义色）、Komga（预设，默认黑）、Kavita、Suwayomi（`THEME/BLACK/GRAY/WHITE/AUTO`）、MComix（从页面取色）、CDisplayEx（自动）、NeeView（自动/黑/白/棋盘格）、Mihon（`WHITE/BLACK/GRAY/AUTOMATIC`） | 全部 |
| 亮度 / 对比度 / 伽马 | YACReader（三滑杆，按漫画存库）、MComix（亮度/对比度/饱和度/锐化/自动对比度）、Suwayomi（亮度/对比度/饱和度/色相/褐色/灰度/反色 + 混合模式）、Mihon（亮度 −75..100，负值叠黑遮罩）、Kotatsu（亮度/对比度/灰度/反色/纸色）、legado（亮度、灰度、墨水屏） | |
| 夜间 / 反色 | openComic、Koodo、Suwayomi、CDisplayEx、Pica Comic（深色模式下压暗图片 20%） | |
| 翻页过渡动画 | Komga、CDisplayEx 移动版、YACReader（可关）、Kavita（`noTransitions`） | 滚动阅读下意义不大 |

### 6. 工具

| 功能 | 谁有 | 出处 / 备注 |
| --- | --- | --- |
| 保存 / 复制单页 | YACReader（另存、提取）、MComix（另存）、Komga（下载当前页、设为封面）、NeeView（导出 / 复制图片）、Mihon（设为封面 / 复制 / 分享 / 保存）、Kotatsu、Pica Comic | |
| 放大镜 | YACReader（`Z`，可调大小与倍率）、MComix（`L`）、NeeView（Loupe）、openComic | 桌面特有，看小字用 |
| 旋转 / 镜像 | YACReader、MComix、NeeView | |
| 外部命令 | MComix（9 条）、NeeView（外部应用 + 脚本） | |

### 7. 进度与书签

| 功能 | 谁有 | 备注 |
| --- | --- | --- |
| 按"章 + 页"续读 | 全部 | atv-player 已有 |
| 章节已读标记 | Mihon（`lastPageRead` + `read`）、YACReader（库界面）、Pica Comic（`readEpisode`） | 需要逐章存状态 |
| 页内滚动位置续读 | 无（都按章 + 页） | Kotatsu 的页级书签可部分替代 |
| 隐身模式（不记历史） | Mihon、Kotatsu、legado | |
| 定时关闭 | Kotatsu | |
| 阅读统计 / 时长 | Kotatsu | |

### 8. 性能与缓存

| 功能 | 谁有 | 备注 |
| --- | --- | --- |
| 预加载页数可配 | Suwayomi（1–20，默认 5）、Kavita（5）、Pica Comic、legado（`mangaPreDownloadNum`）、Komikku（EH 源） | atv-player 固定 12 张（用户指定） |
| 超长图不整张进位图 | Mihon（`WebtoonStripImageView`：按字节量切条，只上传屏幕上的条带）、Komga / Kavita / Suwayomi（原图 + 懒加载） | atv-player 分块渲染 + 像素封顶，已有 |
| 缓存上限 | MComix（页数 / 线程数）、CDisplayEx（按百万像素） | |

## 差距分析与分级建议

分级标准：S = 小改动、桌面阅读流直接受益、不涉及新的交互取舍；A = 各家普遍有、改动中等、每项需要定一次交互；B = 有明确价值但改动较大或偏小众；C = 大件，需要先出设计。

### S 级

1. **对齐主窗口 / 播放窗口的既有约定**：`F1` 快捷键帮助、`Ctrl+Q` 退出、`docs/help.md` 补漫画阅读章节。——已做。
2. **章节列表回车 / 双击打开章节**：原来只接了 `itemClicked`，方向键移过高亮后按回车没反应；连点会重复请求源站。——已做。
3. **`↑/↓` 翻一屏**：现状是窗口刚打开时 `↑/↓` 没有反应，用鼠标点过阅读区后滚动容器拿到焦点，才一次滚 120px（离屏探针实测）。建议与 `Space/Backspace` 同义：先翻一屏，到头才翻页或跨章。
4. **沉浸模式下的页码**：隐藏界面或全屏时，滚轮跨页不报页码，只有空格、方向键这类显式翻页才报（离屏探针实测）。可选做法：滚轮跨页也报一次，或页角常驻一个小页码。
5. **沉浸模式下鼠标指针自动隐藏**：播放窗口有（借助 mpv），漫画窗口没有；全屏读图时指针一直压在画面上。
6. **阅读时阻止屏幕休眠 / 屏保**：整个应用目前没有这类机制（视频播放靠 mpv 自己处理）。读长页几分钟不动键鼠，屏幕会被系统熄掉。Mihon 等移动端都有"保持屏幕常亮"。

### A 级

7. **阅读区背景色可选**（深色 / 黑 / 白 / 灰 / 跟随页面）：被调查的阅读器全部支持，atv-player 写死 `#101216`。
8. **亮度调暗 + 灰度 / 反色**：夜间压暗画面只需一层半透明遮罩；灰度、反色在分块渲染时处理。
9. **页间距 + 两侧留白**：连读布局里页与页现在首尾紧贴，没有间距可调。
10. **复制 / 保存当前页**：右键菜单加"复制图片""保存图片…"；原图字节加载器已缓存，改动很小。
11. **自动滚动**：快捷键开关、速度可调、任何操作即停（Suwayomi / Mihon / legado 的做法）。条漫长页不用一直滚滚轮。
12. **鼠标侧键与双击**：后退 / 前进侧键翻页（YACReader）；双击切换缩放而不是连翻两页（现在是连翻两页，单页模式下会跳过一张）。

### B 级

13. **裁边（去白边）**：对带白边的扫描版日漫有效；图床条漫不需要。Mihon 的算法可直接移植。
14. **适应高度 / 原始尺寸两种缩放模式**，以及以鼠标位置为锚点的缩放。
15. **放大镜**：看扫描版小字用。
16. **缩略图跳页条**：YACReader `S` / Komga `T`。
17. **章节列表增强**：已读标记、搜索过滤、倒序。已读标记需要逐章存状态（现在一部作品只存最后位置）。
18. **长条漫的页内续读位置**：现在按"章 + 页"续读，一页很长的条漫会回到页首。各家也都只按章 + 页，属于超越参照的改进。

### C 级

19. **双页模式**（可含日漫从右到左）：桌面 / 网页端全部支持，改动涉及排版引擎（配对、封面单独、宽页处理）。
20. **宽页对半切分**（条漫模式下的跨页）：Mihon `pref_dual_page_split`、NeeView。
21. **书签**（章级或页级）。
22. **快捷键自定义、点击分区自定义**：桌面阅读器普遍支持，属于全应用范围的工作。
23. **遥控器 / 电视模式阅读**：`↑/↓` 滚动、确认键翻屏。

### 沿用既有决定，不重提

- Ctrl+滚轮缩放、从右到左阅读方向：2026-12-19 的选项里用户没有选。
- 向前预取 12 张、跨章只到下一章：用户 2026-12-18 指定，不加设置项。
- 翻页过渡动画、音效 / 背景音乐、AI 增强（超分 / 去网纹 / 上色）、追踪服务同步：与滚动阅读或本应用定位不符，不做。

## 落地记录

### 2026-12-27

用户在分档建议里选了本轮要做的六项，另有三件较大件进了 `docs/TODO.md`（双页模式、缩略图跳页条、章节已读标记）。以下均已实现、未提交。

- **对齐其它窗口**（S 级 1、2）：漫画窗口 `F1` 打开本窗口的快捷键帮助（`HelpContext` 增加 `manga_window`）、`Ctrl+Q` 退出应用、`Esc` 先关帮助对话框、回主窗口 / 真关闭时一并关掉帮助对话框；章节列表接 `itemActivated`，同一章 1 秒内连点不重复请求源站；`docs/help.md` 新增 6.8 漫画阅读。
- **`↑/↓` 翻一屏**（S 级 3）：与空格 / Backspace 同义，先翻一屏、到头才翻页或跨章；章节列表有焦点时这两个键仍是移动高亮（`_scroll_key`）。
- **指针自动隐藏**（S 级 5）：隐藏界面或全屏时鼠标停住 2 秒隐藏指针，一动即恢复；内容在静止的指针下滚动时 Qt 补发的 MouseMove 位置不变，不算动（`_ReaderSurface.set_cursor_autohide`）。
- **阅读背景**（A 级 7）：右键菜单"阅读背景"深色 / 黑色 / 白色 / 灰色，每个背景配一套文字、提示条、滚动条颜色（`_ReaderPalette`）；配置 `manga_background`。
- **亮度调暗**（A 级 8，只做了压暗）：右键菜单"亮度"100% / 80% / 60% / 40% / 20%，是压在内容上的半透明黑遮罩，不改系统亮度，加载 / 失败提示条仍在遮罩之上；配置 `manga_brightness`。
- **自动滚动**（A 级 11）：`A` 开关，匀速下滚，页底接下一张、章底接下一章，跨章加载期间暂停不丢；任何按键、鼠标按下或滚轮即停（挂在应用上的事件过滤器，只在滚动期间安装，停下后下一轮事件循环摘掉）；整页可见、没得滚的页停满"滚过一屏"的时间再翻。速度分五档（慢 / 中 / 快 / 很快 / 极快），`]` / `[` 加减一档，也可在右键菜单"自动滚动速度"里选；配置 `manga_auto_scroll_speed`。最初的三档按每秒像素定（40 / 80 / 160），用户试过说慢；同日改成按"每秒滚过视口高度的百分比"定（8 / 15 / 25 / 40 / 60，约 12.5 / 6.7 / 4 / 2.5 / 1.7 秒一屏），窗口大小、分辨率不同时同一档节奏一致，默认"中"比原来快约一倍。
- **复制 / 保存当前页**（A 级 10）：右键菜单"复制图片""保存图片…"，作用于右键点中的那一页（连读里按纵向位置找）；保存用解码后的位图另存为 PNG / JPEG / WebP，不用缓存里的原始字节——有的图床会伪装文件头，原样存出去扩展名对不上内容。

本轮没选、留作候选：沉浸模式滚轮跨页报页码（S 级 4）、阅读时阻止屏幕休眠（S 级 6）、灰度 / 反色、页间距与两侧留白、鼠标侧键与双击缩放、裁边、适应高度 / 原始尺寸、放大镜、长条漫页内续读位置。

测试坑：离屏平台下 `QKeySequence.StandardKey.Quit` 解析成 `Exit` 而不是 `Ctrl+Q`，测试要按快捷键对象实际绑定的键来发；单页视图在测试里要靠加载器"送达"图片（`FakePageLoader.deliver`），提前放进内存只对之后才翻到的章有效。
