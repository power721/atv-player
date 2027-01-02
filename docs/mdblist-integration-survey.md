# MDBList 接入调查

2027-01-01 · atv-player `024bec8b` · 接口调研 + 首版（只读片单浏览）已实现；2027-01-02 补上详情页多平台评分

**「全球片单」中的 MDBList 分类首版已实现（只读）。** 用户在高级设置填写自己的 MDBList API Key，可选粘贴一条或多条用户片单链接，浏览官方趋势榜或用户片单，按原顺序混排或单独浏览电影、剧集。点海报沿用 TMDB 详情（演职员、分集、推荐仍来自 TMDB），同时按 TMDB ID 向 MDBList 取单片详情，把 IMDb、烂番茄影评人/观众、Metacritic/用户、Letterboxd、Trakt、MAL、Roger Ebert 和 MDBList 综合分并进评分栏；再选「搜索播放」或「加入追更」。MDBList 提供片单和评分，实际播放仍由现有搜索源负责。我的片单和待看未做，播放历史上传与双向同步另行设计。[官方功能](https://docs.mdblist.com/docs/api) · [播放器现有操作](../src/atv_player/ui/main_window.py#L6858)

**配置位置：key 放客户端，不放后端 alist-tvbox。** 理由：消费方只有客户端（全球片单本就是客户端直连 TMDB，从不读后端的 `tmdb_api_key`）；MDBList key 是账户身份（个人片单、配额都挂在账户上），而后端 `Setting` 是全服务器一张键值表；配额按账户算，放后端不会多出额度；明文风险两头一样。到「多站评分」那一期再放后端：按作品取、对所有用户相同，且官方要求向未连接账户的用户展示评分时必须由后端集中请求、共享缓存、同一作品 ≥48 小时刷新。想让手机/TVBox 端也有 MDBList 片单，则给后端 `PianDanService` 加一个 `mdblist:` 源（缓存、`tmdb:` id、详情→搜索链路现成）。

## 使用个人 Key 的实测结果

用个人 Key 向 `https://api.mdblist.com` 发出 12 次只读 GET，均返回 HTTP 200。只验证了账户与公开内容，没有读取个人片单、历史或收藏。以下数值是本次样本，榜单和评分会变化。接口路径见 [OpenAPI](https://api.mdblist.com/schema/?format=json)。

**建议混排默认用 `unified=true`，保留 HTTP 响应头。** 下列请求省略 `apikey`。把 `limit` 设为 6 可复测两页混排。加 `mediatype=movie` 或 `mediatype=show` 可限定类型。

```http
GET /lists/official/trending/items?unified=true&lang=zh-CN&limit=6&sort=rank&append_to_response=poster,description,ratings_all
```

| 请求 | 实测结果 | 客户端处理 |
| --- | --- | --- |
| `GET /user` | 个人 Key 有效，免费档日限额 1,000 | 仅在用户测试连接时调用，日常读取业务请求的配额头。 |
| 趋势榜默认分组 | JSON 对象含 `movies`、`shows` 和 `pagination`。不限制类型时 `limit=6` 返回电影、剧集各 3 条。 | 读 `pagination.total`、`has_more` 和 `next_cursor`。两组直接拼接会改变混排顺序。 |
| 分别限定电影和剧集 | 两类各 100 条，每类用 `limit=2` 连取两页，排名均从 0、1 变为 2、3，第二页 `offset` 仍为 0。 | 下一页用 `cursor` 参数传入上一页的 `next_cursor`，保持筛选和排序。自行记录页码。 |
| 趋势榜混排 | `unified=true` 返回顶层数组，响应头 `X-Total-Items: 200`、`X-Has-More: true`、`X-Next-Cursor`。将头中游标传给下一页，两页共 12 项无重复，排名为 0、0、1、1 至 5、5。 | 缺少 JSON 分页对象时读取响应头。保留返回顺序，不按排名去重。 |
| 电影榜末页 | 首批 2 条，用其游标取余下 98 条，合计 100 个不同 TMDB ID。末页 `has_more=false`，没有 `next_cursor` 或 `X-Next-Cursor`。 | 停止翻页，避免重新拉回第一页。 |
| `/lists/snoak/imdb-top-250-movies/items` | 总数 250，前两项为《肖申克的救赎》和《教父》，排名值为 1000、2000。 | 名次显示按分页顺序计算，保留原始 `rank` 供排序参考。 |

**中文、海报和身份。** 100 条趋势电影均有简介、海报和非空评分数组，93 个标题含汉字。部分未翻译条目仅有拉丁字母标题且无可用的 `title_en`。优先用 `title`，有 `title_en` 时可作备用搜索词。列表海报已是完整的 `https://image.tmdb.org/t/p/w200/…` 链接，单片详情样本用 `original`。合并本次片单样本后，108 条不同作品的 `ids.tmdb` 均等于顶层 `id`，`ids.mdblist` 是另一套标识。以 `(mediatype, ids.tmdb)` 去重后，102 部电影、6 部剧集均通过下文的本地模拟详情路由验证。

**评分解析。** 列表参数 `append_to_response=ratings_all` 返回的字段名是 `ratings`。用 `source` 匹配来源。下表对照同一部影片的用户片单项和 `GET /tmdb/movie/278/?lang=zh-CN` 详情，列出部分样本。

| 来源 | 列表 `value` | 列表 `score` | 显示建议 |
| --- | ---: | ---: | --- |
| `imdb` | 9.3 | 93 | IMDb 9.3/10 |
| `letterboxd` | 4.6 | 92 | Letterboxd 4.6/5 |
| `tomatoes` / `popcorn` | 89 / 98 | 89 / 98 | 烂番茄影评人 89%、观众 98% |
| `tmdb` | 87 | 87 | 已有原生 TMDB 评分时沿用它，避免重复显示。 |
| `mdblist` | `null` | 89 | MDBList 89/100，详情改读顶层 `score`。 |

详情的 `ratings` 还可能包含 `value` 和 `score` 均为 `null` 的来源。只跳过缺失值，保留有效零分。不要将所有来源的 `value` 套用同一量表。

## 公开片单能否免 Key

**两份公开片单可匿名导出，正式 API 要鉴权。** 以下均为本次无凭据 GET 实测。官网导出地址与 API 是两套响应格式。

| 样本 | 结果 |
| --- | --- |
| [IMDb Top 250 电影](https://mdblist.com/lists/snoak/imdb-top-250-movies) · [JSON](https://mdblist.com/lists/snoak/imdb-top-250-movies/json) | HTTP 200，250 条 `movie`。首项《肖申克的救赎》有 `id=278`、`imdb_id=tt0111161`、`rank=1000`。 |
| [最新剧集](https://mdblist.com/lists/garycrawfordgc/latest-tv-shows) · [JSON](https://mdblist.com/lists/garycrawfordgc/latest-tv-shows/json) | HTTP 200，300 条 `show`。首项 `id=224377`、`rank=20`。 |
| [电影榜导出加语言和扩展字段](https://mdblist.com/lists/snoak/imdb-top-250-movies/json?lang=zh-CN&limit=2&append_to_response=poster,description,ratings_all) | 返回 2 条，仍是英文片名，没有海报、简介和评分。不要把 `rank` 当作连续名次。 |
| [同一电影榜的 API](https://api.mdblist.com/lists/snoak/imdb-top-250-movies/items?lang=zh-CN&limit=2&append_to_response=poster,description,ratings_all) · [官方趋势榜](https://api.mdblist.com/lists/official/trending/items?limit=1) · [单片详情](https://api.mdblist.com/tmdb/movie/278/) | 均返回 HTTP 401，要求 Bearer token 或 `apikey`。 |

**本地验证。** 两个网页各有 48 个 TMDB 作品链接，链接中的类型与编号和各自 JSON 的前 48 项逐项一致。将 550 条导出记录的 `movie` / `show` 转为 `movie` / `tv`，用顶层 `id` 构造 [VodItem](../src/atv_player/models.py#L553)，调用 [MediaDetailController.load_from_vod](../src/atv_player/controllers/media_detail_controller.py#L97)。模拟 TMDB 客户端仅提供详情和空推荐，未提供片名搜索。250 条调用电影详情，300 条调用剧集第一季详情，类型与编号均按输入保留。此验证只覆盖路由，未逐项联网核实 550 个作品身份。

官网 `/json` 适合验证映射。查到的 [OpenAPI](https://api.mdblist.com/schema/?format=json) 没有将该导出列为正式片单接口，也未确认公开发行应用匿名使用它的条件。建议正式版走下述 API，避免依赖网页结构或逐卡向 TMDB 请求中文名和海报。

## 授权和使用条件

建议让每位用户连接自己的 MDBList 账户。按[官方使用规则](https://docs.mdblist.com/docs/api_usage)，公开发行的客户端应在[开发者中心](https://mdblist.com/developer/)免费注册，明确告知用户正在连接 MDBList，允许用户自行输入个人 API key 或通过 OAuth 授权。请求消耗该用户的额度，安装包里不能放共享 key。

- **先验证个人 key。** 在[偏好设置 → API](https://mdblist.com/preferences/#api)领取，作为查询参数 `apikey` 传入。用 `GET /user` 验证账户和剩余配额。日志、异常和缓存键要去掉认证信息。[获取方式](https://docs.mdblist.com/docs/api) · [接口定义](https://api.mdblist.com/schema/?format=json)
- **桌面端一键授权。** 官方推荐 Public PKCE（S256、本地回调、校验 `state`，无需客户端密钥），无法接收回调可选 Device Code。访问令牌有效期 30 天，可刷新。所有 OAuth 应用目前都使用 `write` 范围，能访问用户的列表、历史和播放状态等。即使首版只读，也要告知用户实际授权范围。[认证流程及权限](https://api.mdblist.com/docs/authentication/)
- **未连接账户的用户。** 如果要向他们公开展示 API 评分，官方要求 VIP 20 开发者账户、由自建后端集中请求和共享缓存、同一作品刷新间隔至少 48 小时、合并并发请求、在评分处链接标注 “Data via MDBList”，且禁止独立转售或分发数据。各评分来源要单独注明，第三方数据与标志的授权需另行确认。个人及家庭使用允许本地缓存最多 7 天。两条缓存规则各有适用场景。[使用与署名规则](https://docs.mdblist.com/docs/api_usage)

## 只读 API

以下路径均相对于 `https://api.mdblist.com`，省略鉴权参数。依据[官方交互文档](https://api.mdblist.com/docs/)及其 [OpenAPI 定义](https://api.mdblist.com/schema/?format=json)中的 Lists、Media、Watchlist 等操作。

| 需求 | 请求与注意事项 |
| --- | --- |
| 导入片单 | 从 `https://mdblist.com/lists/{username}/{listname}` 取用户名和片单短名，`GET /lists/{username}/{listname}` 获取数字 ID、名称及条目数。可直接在此路径后加 `/items`，也可按 ID 读取 `GET /lists/{listid}/items`。 |
| 发现 | `GET /lists/official` 列出官方榜，`GET /lists/official/trending/items` 取趋势榜。`GET /lists/top` 返回热门非静态公开片单，`GET /lists/search?query=...` 按名称搜索公开片单。后两者的目录分页使用 `limit` 和 `offset`。 |
| 个人内容 | `GET /lists/user` 自建片单，`GET /lists/liked` 点赞的片单，`GET /watchlist/items` 待看作品。三者含义和响应结构不同。 |
| 补充作品详情 | `GET /tmdb/movie/278/` 或 `GET /imdb/show/{imdb_id}/` 可取 `score` 和 `ratings` 等。类型用 `movie` 或 `show`。查平台可用性时 `region` 默认美国。 |
| 批量查询 | `POST /tmdb/movie/` 提交 `{"ids":[278,238]}`，一次最多 200 个 ID。只需单一评分来源时可用 `POST /rating/movie/imdb`，正文 `{"provider":"tmdb","ids":[278,238]}`，普通账户最多 10 个，支持者最多 100 个。 |

单独取电影时可用 `GET /lists/official/trending/items?mediatype=movie&limit=40&lang=zh-CN&sort=rank&append_to_response=poster,description,ratings_all`。缺少本地化内容时回退英文。`ratings` 仅取 IMDb、TMDb、MDBList，`ratings_all` 增加烂番茄、Metacritic、Letterboxd 等，有数据才返回。首版不展示评分时省去 `ratings_all`。以每页 40 项计算，随页取评分只需 1 次列表请求，逐项查询则要 41 次。[片单条目参数与示例](https://api.mdblist.com/schema/?format=json)

- 默认按 `movies`、`shows`、`seasons`、`episodes` 分组。可加 `mediatype=movie` 或 `mediatype=show`，混排用 `unified=true`。官方示例的电影与剧集各自都有 `rank=1`，直接拼接两组无法还原跨类型顺序。
- 官方示例节选为 `{"mediatype":"movie","title":"Beetlejuice Beetlejuice","release_year":2024,"ids":{"mdblist":"m917496","imdb":"tt2049403","tmdb":917496}}`。同一示例中剧集只有顶层 `id`、`imdb_id` 等，缺少 `ids`。用 `ids.tmdb` 打开 TMDB 详情。`ids.imdb` 或 `imdb_id` 可用于 IMDb 查询。
- 片单条目按 `limit` 和 `cursor` 向后翻页，默认 100 条，最多 1,000 条。把响应的 `next_cursor` 原样传给下一页，缺失时停止，可参考 `X-Has-More`。条目接口已弃用 `offset`。分组与混排的两种响应格式见上方实测。

**配额。** 免费账户每天 1,000 次，UTC 00:00 重置，账户下各 key 和 OAuth 应用共享。所有等级每个固定 5 分钟窗口最多读 1,000 次、写 300 次。检查 `X-RateLimit-Remaining` 和 `X-RateLimit-Reset`，遇到 429 按 `Retry-After` 指定的秒数等待。[限额说明](https://docs.mdblist.com/docs/api) · [响应头及错误定义](https://api.mdblist.com/schema/?format=json)

## 在 atv-player 中接入（首版已按此落地）

实现落在这几处：[mdblist_client.py](../src/atv_player/metadata/mdblist_client.py)（只读 API 客户端）、[mdblist_catalog.py](../src/atv_player/controllers/mdblist_catalog.py)（分类、游标链、条目映射、多平台评分解析与缓存）、[global_catalog_controller.py](../src/atv_player/controllers/global_catalog_controller.py)（挂载进「全球片单」，并把片单源交给详情页）、[media_detail_controller.py](../src/atv_player/controllers/media_detail_controller.py)（详情加载时并行取评分）、高级设置的元数据区。下面是接入要点，与原计划的差异单独列出。

1. **连接和配置。** 在[高级设置](../src/atv_player/ui/advanced_settings_dialog.py#L718)增加独立的 MDBList 密钥输入框（密码回显）、测试连接和片单地址（多行，每行一条）。沿用 [AppConfig](../src/atv_player/models.py#L35) 和 [设置存储](../src/atv_player/storage.py#L749)的迁移、读写流程：`metadata_mdblist_api_key` 落 SQLite 文本列（与现有 TMDB key 同样是本地明文），`metadata_mdblist_lists` 存 JSON 数组。片单地址原样保存，解析时只取路径里的用户名与短名两段，固定向 `api.mdblist.com` 发请求，丢弃原查询串。独立的 `MDBListClient` 复用 [httpx](../pyproject.toml) 和 [ProxyDecider](../src/atv_player/network_proxy.py#L32)，不经 TMDB 镜像转发密钥。保存设置后即时生效（换账户/片单清空游标链、重载分类），不用重启。
2. **入口和加载。** 配置了 key 就给 [GlobalCatalogController](../src/atv_player/controllers/global_catalog_controller.py#L666) 追加一个 `mdblist` 分类，筛选项为片单（官方趋势榜 + 已配置片单，没有用户片单时不出现该组）与媒体类型。未配置时保持[原有七类](../tests/test_global_catalog_controller.py#L13)，其他分类不请求 MDBList。
3. **卡片和点击。** 取 `ids.tmdb`，缺失时用顶层 `id`，输出 `tmdb:movie:278` 或 `tmdb:tv:224377`，同步填 `vod_tag`。片名、年份、简介、海报映射到 `vod_name`、`vod_year`、`vod_content`、`vod_pic` 与 `poster_candidates`；`image.tmdb.org` 的海报换成 TMDB 镜像池的 w500 地址，其它图床原样保留。名次按原始下标算（被跳过的条目也占位），显示 `TOP n`。季、集条目跳过。未配置 TMDB 接入时点击回退为按片名全局搜索，其它分类行为不变。
4. **翻页。** [PosterGridPage](../src/atv_player/ui/poster_grid_page.py#L702) 只认页码与总页数，所以每个（账户摘要、片单、类型）存一条游标链：早于最新页的页直接回放缓存，再要最新页就是刷新（沿该页自己的游标重取），更后面的页用上一页的 `next_cursor` 逐页补齐。总页数 = 条目总数 / 40 向上取整；总数未知时按「最新页 + 有无下一游标」给，保证「下一页」按钮可用性正确。游标耗尽后不再拉回第一页。40 条一页，一页只花 1 次配额。
5. **错误隔离。** 401、403、404、429、5xx、超时、网络错误分别转成不带 URL 的提示文字，以普通 [ApiError](../src/atv_player/ui/poster_grid_page.py#L407) 显示在状态栏；`MDBListError` 自身是 `RuntimeError`，且不透传 httpx 异常文本（查询串里有 `apikey`）。尤其不会抛 `UnauthorizedError`，不会触发[播放器主账户退出](../src/atv_player/ui/main_window.py#L2329)。实测未带密钥时 `/user` 回 403、片单端点回 401，两种状态码都按「检查密钥/权限」提示。
6. **多平台评分（2027-01-02 已做，只对从 MDBList 片单点进来的详情）。** 点 MDBList 卡片时主窗口给 `load_from_vod` 传 `mdblist_ratings=True`，[MediaDetailController](../src/atv_player/controllers/media_detail_controller.py) 另起线程调 `GET /tmdb/{movie|show}/{id}/?lang=zh-CN`，与 TMDB 详情并行；TMDB 回来后最多再等 3 秒，超时先出详情，后台那次请求照常填进缓存，下次「更新元数据」/换季（标记记在 `MediaDetailView.mdblist_ratings` 上）就能带上。失败只记日志（`MDBListError` 记提示文字，其它异常只记类型，都不带 URL），详情照常打开。评分在 `parse_mdblist_ratings` 里按固定来源顺序映射成评分栏条目：各来源用各自的原生量表（IMDb/MAL/Metacritic 用户 十分制、Letterboxd `/5`、Roger Ebert `/4`、烂番茄/爆米花/Trakt 百分比、Metacritic 与 MDBList 综合分百分制），只跳过空值、保留 0 分；MDBList 自己的分数读顶层 `score`（详情的 `ratings` 里没有 `mdblist` 条目）；同一来源已有原生条目时跳过 MDBList 的（TMDB 评分本来就有），MDBList 综合分不写进 `view.rating`。同一作品 48 小时内只请求一次（内存缓存，换 key 清空），其它分类的卡片不多花这份配额。详情控制器拿到的是 `GlobalCatalogController.mdblist_source` 这个取值方法而不是固定引用：启动时没配 key、之后在设置里配上也取得到同一个片单源。实测 MDBList 单片 0.7 秒、TMDB 详情 3.7 秒，评分不占详情的时间；《肖申克的救赎》评分栏为「TMDB 8.7 · IMDb 9.3 · 烂番茄影评人 89% · 烂番茄观众 98% · Metacritic 82 · Letterboxd 4.6/5 · Trakt 91% · Roger Ebert 3.5/4 · MDBList 89」。**评分栏的样式（2027-01-02 同日改）**：从纯文本改成 [rating_badges.py](../src/atv_player/ui/rating_badges.py) 的徽章卡片——每个来源一枚，来源色圆点 + 来源名在上、分值加粗在下，`_FlowLayout` 按宽度自动换行，没有评分时整条隐藏；媒体详情页与追更详情页共用（`MediaDetailScaffold.rating_strip` 现在接任意控件）。对比过三种形态：宽松两行卡片在 1280 宽窗口的元数据面板（只有 450 多像素，右边海报轮播占 720）里要 3 行 187px，单行药丸 3 行 106px，紧凑两行卡片 2 行 104px 且最像卡片，取后者。未做：关联推荐、片名搜索等其它入口的详情不带评分（每开一个详情多花 1 次配额，要全开就把主窗口的标记改成常开）；没有 TMDB 接入时 MDBList 卡片仍回退片名搜索，没有 MDBList 单独驱动的详情页。

**与原计划的差异。** 原计划「缺少可靠 ID 时提供片名搜索」改为直接跳过：全球片单的点击链路会对无 ID 条目自动按片名搜 TMDB 并绑定第一部同名作品，要避开它需要另开一条点击通路，而抽样 108 条全部带 `ids.tmdb`，首版不值得为此加通路。片单地址支持多条（原计划一条），筛选组直接列出。「测试连接」只调 `GET /user` 校验密钥并显示剩余额度，不逐条访问片单，只统计地址能否解析，避免耗配额。

## 实施时的回归测试

精简的 [httpx.MockTransport 测试](../tests/test_mdblist_catalog.py)覆盖地址解析、分组/混排/末页/回翻/刷新/切换片单、账户与筛选隔离、条目映射、401/403/404/429/超时的提示文字（断言不含密钥与 URL），以及单片详情的路由、评分解析（各来源原生量表、跳过空值保留 0 分、顶层 `score`）、评分缓存与换 key 清空、片单卡片→详情评分栏的端到端接线。[设置与存储测试](../tests/test_mdblist_settings.py)覆盖对话框加载/保存、测试连接的后台函数、配置读写与旧库迁移。[主窗口测试](../tests/test_main_window_ui.py)覆盖无 TMDB 接入时 MDBList 卡片回退片名搜索、其它分类不受影响、保存设置后分类即时出现/消失、只有 MDBList 分类的卡片带评分标记。[详情控制器测试](../tests/test_media_detail_controller.py)覆盖带/不带标记、TMDB 条目去重、片单源缺失/未配置/429/其它异常都不影响详情且日志不含密钥、MDBList 超时不拖详情、更新元数据与换季沿用评分。[评分徽章测试](../tests/test_rating_badges.py)覆盖逐条建徽章与顺序、跳过空值保留 0 分、无评分隐藏、内容不变不重建、品牌色与未知来源回退、深浅主题重刷、窄宽度换行变高。测试里只有构造的响应，没有真实认证请求或账户响应。

```bash
QT_QPA_PLATFORM=offscreen .venv/bin/python -m pytest -q \
  tests/test_mdblist_catalog.py tests/test_mdblist_settings.py \
  tests/test_global_catalog_controller.py tests/test_media_detail_controller.py \
  tests/test_media_detail_page_ui.py tests/test_poster_grid_page_ui.py tests/test_storage.py \
  tests/test_main_window_ui.py -k "global_catalog"
```
