# Mini Player Design

## Summary

桌面播放器新增 `Mini Player` 模式，用于“长期挂着看”的轻量播放场景。该模式在现有 `PlayerWindow` 内切换，不新建独立播放窗口。进入后窗口切为 `always on top + 无边框`，隐藏侧栏和现有大控制区，只保留鼠标移入时出现的悬浮小控制栏；双击视频区域或点击恢复按钮可返回普通播放器模式。

第一版目标是把它做成稳定、轻量、适合 Linux 桌面常驻的小窗能力，不尝试把完整播放器能力压缩进小窗。

## Goals

- 提供播放器内可切换的 `Mini Player` 模式。
- 进入 Mini Player 时保持当前播放不中断。
- 让 Mini Player 具备 `置顶`、`无边框`、`小控制栏`、`双击恢复`。
- 小控制栏默认隐藏，鼠标移入视频区域时显示，移出后隐藏。
- 记住 Mini Player 上次的位置和尺寸。
- 保持该能力主要封装在 `PlayerWindow` 内，尽量不扩散到主窗口恢复链路。

## Non-Goals

- 新建独立的第二个播放器窗口。
- 在 Mini Player 中保留完整的音量、宽屏、全屏、弹幕、刮削、日志、详情等控制。
- 启动应用时自动恢复到 Mini Player。
- 第一版同时提供多个入口形态。
- 改变当前普通模式下视频双击进入全屏的行为。

## Scope

主要改动：

- `src/atv_player/ui/player_window.py`
- `src/atv_player/models.py`
- `src/atv_player/storage.py`

主要验证：

- `tests/test_player_window_ui.py`

## Design

### Mode Model

`Mini Player` 作为 `PlayerWindow` 的独立显示模式存在，不与当前 `wide mode` 或 `fullscreen` 并存。

建议新增显式状态与入口方法：

- `enter_mini_player()`
- `exit_mini_player()`
- `toggle_mini_player()`
- `_is_mini_player`

所有按钮、双击、`Esc`、关闭恢复逻辑都统一走这组入口，避免分散修改窗口 flags 和显隐状态。

模式关系约束：

- 进入 Mini Player 前，如果当前处于 `fullscreen`，先退出 fullscreen 视觉状态。
- 进入 Mini Player 前，如果当前处于 `wide mode`，保留配置值不重要，直接退出该视觉状态。
- Mini Player 内不允许继续切换 `fullscreen` 或 `wide mode`。
- 从 Mini Player 恢复时，只恢复到普通播放器模式，不自动返回 fullscreen。

这样可以把 Mini Player 视为更高优先级的窗口显示模式，避免状态嵌套。

### Entry and Exit

第一版入口只做成播放器底部控制区中的独立按钮，不同时扩展到右键菜单。

原因：

- 当前 `PlayerWindow` 已有稳定的底部按钮区和按钮测试模式。
- 第一版先把核心窗口模式做稳，比扩入口更重要。
- 菜单项可以在后续迭代补充，不影响内部状态设计。

退出入口包括：

- 再次点击 Mini Player 按钮
- Mini Player 内悬浮小控制栏中的“恢复普通模式”按钮
- Mini Player 内双击视频区域
- Mini Player 内按 `Esc`

其中：

- 普通模式下视频双击仍保持当前行为：切 fullscreen
- Mini Player 下视频双击改为：恢复普通模式
- `Esc` 在 Mini Player 下优先退出 Mini Player，不直接返回主窗口

### Window Behavior

进入 Mini Player 时：

- 保持当前播放状态和进度，不重建 session
- 保存普通播放器当前几何信息，供恢复使用
- 应用 `Qt.WindowStaysOnTopHint`
- 应用 `Qt.FramelessWindowHint`
- 隐藏窗口的普通侧栏、底部控制区、详情区、日志区
- 应用 Mini Player 几何信息

退出 Mini Player 时：

- 移除置顶和无边框 flags
- 恢复普通播放器窗口几何
- 恢复普通模式下的控件显示规则

实现上应避免直接破坏现有 `player_window_geometry` 语义。普通模式和 Mini Player 需要分开保存几何信息。

### UI Composition

Mini Player 只保留两层界面：

1. `纯视频层`
2. `悬浮小控制栏`

默认状态下只显示视频层。悬浮小控制栏在鼠标移入视频区域时出现，移出后隐藏。

第一版小控制栏仅保留：

- 播放/暂停
- 上一集
- 下一集
- 进度条
- 恢复普通模式
- 关闭播放器

以下控件在 Mini Player 第一版不保留：

- 音量
- 宽屏
- 全屏
- 播放列表切换
- 详情 / 日志
- 弹幕源与弹幕设置
- 刮削
- 字幕 / 音轨 / 清晰度 / 解析器 / 片头片尾设置

这样可以避免小窗变成“把大控制栏硬缩小”的结果，保持长期悬挂场景的清爽度。

### Hover Behavior

Mini Player 沿用现有视频区域鼠标活动检测能力，但目标从“仅控制鼠标隐藏”扩展为“同时控制悬浮小控制栏显隐”。

行为规则：

- 鼠标进入视频区域：显示悬浮小控制栏
- 鼠标持续停留：控制栏保持可见
- 鼠标移出视频区域：隐藏悬浮小控制栏
- 播放时的 cursor auto-hide 逻辑继续工作，但不应与控制栏显隐相互打架

实现上建议把悬浮控制栏放在视频栈上层，作为独立 overlay，而不是复用当前 `bottom_area`。这是因为 `bottom_area` 依附整体窗口布局，不适合 frameless 小窗的 hover 体验。

### Persistence

新增 Mini Player 专用持久化字段：

- `mini_player_geometry`

不新增“启动后自动回到 Mini Player”的配置。即使用户关闭应用时身处 Mini Player，下次启动也不应直接恢复到小窗，以免影响可发现性和启动体验。

几何持久化策略：

- 普通播放器继续使用现有 `player_window_geometry`
- Mini Player 使用独立的 `mini_player_geometry`
- 两者互不覆盖

### Visibility Rules

Mini Player 激活时，`_apply_visibility_state()` 或其后续拆分逻辑需要显式感知 `_is_mini_player`。

Mini Player 下应满足：

- 侧栏隐藏
- 现有底部大控制栏隐藏
- playlist / details / log 全部隐藏
- 普通模式下依赖 `toggle_playlist_button`、`toggle_details_button`、`toggle_log_button` 的可见性规则暂不生效

普通模式恢复后再回到现有显示规则。

### Testing

补充 `PlayerWindow` UI 测试覆盖：

- 进入 Mini Player 后窗口 flags 包含置顶和无边框
- 进入 Mini Player 后侧栏和现有底部大控制区被隐藏
- Mini Player 下双击视频区域会恢复普通模式，而不是切 fullscreen
- Mini Player 下 `Esc` 只退出 Mini Player，不触发返回主窗口
- 退出 Mini Player 后普通模式可见性恢复正常
- Mini Player 几何信息可保存并在下次进入时恢复
- 悬浮小控制栏会随鼠标进入 / 移出视频区域显示和隐藏

不把第一版重点放在 `MainWindow` 相关恢复链路测试，因为这个能力应尽量局部封装在 `PlayerWindow` 内。

## Risks

- Qt 窗口 flags 在运行时切换后可能需要重新 `show()` 才能稳定生效，恢复顺序如果处理不好，容易出现窗口尺寸或焦点异常。
- 如果 Mini Player 和 fullscreen / wide mode 没有清晰的互斥规则，后续会产生难以维护的状态组合。
- 如果复用现有 `bottom_area` 而不是独立 overlay，小控制栏 hover 体验会被当前整体布局约束拖累。
- 如果 Mini Player 几何和普通播放器几何混用，用户在两种模式之间来回切换后窗口尺寸会互相污染。

## Implementation Notes (2026-12-30)

已按本设计实现，与原稿的差异和当时未预见的落地事实：

- **零窗口 flags 切换**：设计稿里的 `FramelessWindowHint` 步骤不需要——播放窗口出厂即无边框自绘（`window_chrome`），进入/退出小窗只改几何与可见性。这也绕开了 Qt flags 重建原生窗口层级连带杀死 wid 嵌入 libmpv 的问题（该坑后来由 907fdf58 的"播放时置顶"功能踩到并解决：xcb 上用 `set_x11_window_above` 直接发 `_NET_WM_STATE_ABOVE`）。
- **置顶**：小窗是窗口形态而非播放状态，暂停也置顶（`_should_apply_always_on_top` 对 mini 恒真）。进入时记住用户"播放时置顶"开关、强制置顶，退出还原并对账应用态（防暂停态进入/小窗内右键关置顶造成的漂移）。
- **悬浮控制栏**：独立 overlay 挂 `video_stack`（skip banner 同款挂法），置于视频顶部；空白区域按住拖动=移动小窗（窗口边缘 6px 优先归 chrome 的缩放热区）。显隐节律与光标自动隐藏一致：鼠标活动唤出、静止 2 秒或移出小窗隐藏。
- **直播/电视会话**：上一集/下一集/进度条/时间对直播无意义，小窗里换成频道名（复用 `_current_tv_channel_name`）。
- **抑制的浮层**：播放遥测徽章、播完相关推荐、互动视频提示、B站弹幕输入条（B 键）、跳过横幅。片尾倒计时横幅不显示但计时照走、到点仍自动切下一集。
- **互斥**：小窗内 `Enter`（全屏）/`W`（宽屏）失效；宽屏开关状态保持不动（退出小窗后按原状态恢复可见性）。`_return_to_main`/`open_session` 兜底先退出小窗。
- **"最大化后进小窗还是最大化"的真因（真 X11 实测，2026-12-31）**：xcb 上标题栏"最大化"是伪最大化（`setGeometry` 到可用区），Muffin 对这类几何≈整屏的请求有**晚到的自动全屏判定**（实测 31~80ms 落地且不定）。最大化后 0~600ms 内进入小窗，WM 的判定/收尾会把客户端刚发的几何变更整个作废——窗口停在伪最大化尺寸永不缩小；此刻退出，`_persist_geometry` 又把这个大窗口当成"上次的小窗"存进 `mini_player_geometry`，之后每次进入都忠实地恢复它（用户库里的污染记录实测为 2558×1400）。纯 Qt 窗口上"真最大化/WM 全屏 → showNormal + setGeometry"都即时生效，早先"异步协商"的推断不成立。三层修复：
  1. **恢复前校验**：`_decode_saved_window_geometry` 解析 `saveGeometry` 载荷（Qt 6.11：矩形按 QRect 序列化存 left/top/right/bottom，`[44]`/`[45]` 是最大化/全屏标志），带窗口状态标志或尺寸超出小窗范围（`_mini_geometry_is_acceptable`：不小于最小尺寸、不超过所在屏可用区六成）的记录直接弃用、落默认位置，不再先把大窗口恢复出来。
  2. **落库拦截**：`_persist_geometry` 小窗分支仅在非最大化/全屏/最小化且尺寸合法时写库，污染不可再生。
  3. **结果导向的收敛守卫**：WM 内部时序无法建模，进入/退出后按 `_GEOMETRY_GUARD_DELAYS_MS` 逐次核对实际几何——仍处全屏/最大化就再 `showNormal()`，尺寸不对就重发，连续两次通过才收手，间隔用完（约 4.5 秒）放弃；用户拖动/缩放中不插手，退出后的守卫遇用户自己最大化即收手。真机六档延迟全部在 56~475ms 内收敛。
- **拖动**：视频区的事件被 mpv 子窗口吃掉，Qt 收不到——左键按下/抬起改由 mpv 按键绑定转发（`MpvWidget.left_pressed/left_released`，python-mpv 回调首参是按键状态），悬浮栏空白区走 Qt 事件；两条来源都只提供起停，位移由 16ms 定时器轮询 `QCursor.pos()`（向 X 服务器查全局指针）驱动。安全网：`query_x11_button1_pressed`（XQueryPointer）问物理左键，抬起事件丢了也不让窗口黏着鼠标；拖动途中 `_hide_mini_control_bar` 早退（栏一隐藏 X 的指针自动抓取即断）。上一集/下一集按钮补齐 `previous.svg`/`next.svg` 图标。
- **小窗关弹幕（用户定稿，2026-12-31）**：进入即关——`_clear_active_danmaku()` 卸轨/还原字幕属性/作废在途异步渲染，`_stop_live_danmaku()` 停直播轮询；**不动用户偏好**。自动加载路径统一靠 `_mini_player_suppresses_danmaku()` 拦：`_preferred_danmaku_combo_index()` 在小窗里返回"关"（覆盖起播/换集/在途任务完成回调走的 `_configure_danmaku_for_current_item`），直播的 `_sync_live_danmaku_for_current_item` 直接停。退出（`exit_mini_player(restore_danmaku=True)`）按偏好重挂；返回主窗口/开新会话两条路径传 False，随后的播放流程自己配，不白挂一遍。显式意图（下拉框/右键菜单选行数、数字键、开直播弹幕）清掉抑制标志，本次会议内不再自动关；弹幕源对话框（D）在小窗里拦截。
- **暂停时常显（用户定稿，2026-12-31）**：小窗里暂停/停止时悬浮栏常显——暂停多半就是要操作它；光标静止、移出小窗这两类"播放中才收起"的隐藏请求在非播放态一律拦下，暂停的瞬间把藏着的栏唤出，恢复播放时指针不在小窗里则直接收起。统一挂在 `is_playing` 的 setter 上（mpv pause 事件与按钮两条翻转路径都经过它）。
- **几何**：进入时记下普通几何的内存快照（真最大化取 `normalGeometry()`，伪最大化取进入伪最大化前的记录），小窗期间 `_persist_geometry` 只更新 `mini_player_geometry`（带校验）；退出用内存快照恢复普通几何（不自动回全屏/最大化，与设计一致）。恢复的小窗几何落在不存在的屏幕上时回退默认位置（右下角）。
- **入口**：按设计 v1 只做底部控制栏按钮（新增 `mini-player.svg` 图标）；退出路径=按钮/悬浮栏"恢复"/双击/Esc。未加右键菜单项和快捷键。
- **持久化**：新增 `mini_player_geometry` 字段（models/storage 六触点 + user_profiles `_RESUME_STATE_COLUMNS`），不跨 profile 复制。
- **文档**：`docs/help.md` 8.2.1 小窗模式 + 17.2 快捷键表 Esc 说明。
