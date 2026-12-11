# short_video_platform

Short video playback, search, recommendations, and ads.

单机短视频平台，当前提供可播放的搜索结果和推荐流。浏览器用 HTML5 video 播放本地 MP4，FastAPI 提供列表和事件接口，PostgreSQL 保存视频、列表快照和播放事件。搜索和自然推荐使用单节点 Vespa，广告在同一服务内独立召回、整页混排，并使用 PostgreSQL 模拟 CPC。[视频搜索设计](https://q0kyes8lnt5.feishu.cn/wiki/CkJBwLE37iLRDikwNIzcTQfznIc) · [播放器设计](https://q0kyes8lnt5.feishu.cn/wiki/Ms3Qw6zqbiWigCk8aYqcNntdnXA) · [会话推荐设计](https://q0kyes8lnt5.feishu.cn/wiki/VCIRwAuGVi2GtEkiXeLcRW5Gn6e) · [广告与混排设计](https://q0kyes8lnt5.feishu.cn/wiki/KWmDw77v4ioF0Fk5Ndkc8DTXnSh)

## 项目目录

- `short_video_platform/player/` 包含浏览器播放器、待发事件队列及事件写入接口。
- `short_video_platform/lists.py` 编排搜索与推荐列表，`recommendation.py` 读取反馈并生成自然队列，`advertising.py` 校验广告证据和资格，`mixing.py` 比较整页，`ad_ledger.py` 处理预留和结算。
- `short_video_platform/search/` 包含索引、中文词法检索、证据校验和起播定位。
- `catalog.py`、`db.py`、`schema.sql` 和 `replay.py` 管理素材、存储与请求回放，位于平台包根目录。
- `tests/` 覆盖接口、数据库和真实浏览器交互。

## 从干净环境启动

准备 Python 3.11+、[uv](https://docs.astral.sh/uv/)、Docker Compose v2，以及支持 H.264 的浏览器。在仓库根目录运行：

```sh
uv sync --locked
docker compose up -d --wait db vespa
uv run --locked python -m short_video_platform init
uv run --locked python -m short_video_platform search-deploy
uv run --locked python -m short_video_platform search-index
uv run --locked uvicorn short_video_platform.app:app --host 127.0.0.1 --port 8000
```

打开 [播放器](http://127.0.0.1:8000/)。`init` 初始化 PostgreSQL 表、写入种子数据，并用依赖内的 FFmpeg 生成四条可拖动的无声 MP4。媒体保存在 `var/media-v1/`。重复执行会复用已有媒体、保留已编辑的视频和计划，并为旧库安装广告计划和账本表。服务端签名密钥默认也保存在 `var/`，旧列表重试和旧广告令牌继续使用原来的密钥。

Docker Hub 无法连接时，可以在启动数据库前运行 `export POSTGRES_IMAGE=mirror.gcr.io/library/postgres:17-alpine`。默认数据库地址是 `postgresql://player:player@127.0.0.1:55432/video_player`。已有本地 PostgreSQL 实例时，可跳过 Compose 并在初始化、启动、测试和回放前设置 `DATABASE_URL`。如果调整 Compose 的 `POSTGRES_PORT`，请同步更新连接地址。

从旧目录迁移时，连同 `var/` 保留媒体和签名密钥，在新目录运行 `uv sync --locked` 重建虚拟环境。Compose 继续使用项目名 `video_player`，默认沿用 `video_player_postgres_data` 数据卷；原有 `DATABASE_URL`、`PLAYER_DATA_DIR` 和 `PLAYER_SECRET` 配置仍然有效。

停止服务使用 Ctrl-C，停止依赖服务使用 `docker compose stop db vespa`。PostgreSQL 和 Vespa 各自使用持久卷。

该流程只使用中文 BM25，无需模型权重。更新标题、字幕、动作描述或上下架后，运行 `search-index` 发布新一代索引。使用 `search-rebuild` 重新写入同一份素材。Vespa 查询和部署默认绑定本机 58080 和 59071。使用其他端口时，同步设置 `VESPA_URL` 和 `VESPA_CONFIG_URL`。同一个 `SEARCH_NAMESPACE` 须由同一个 PostgreSQL 数据库管理。

## 可选的向量召回和重排

M1 使用 BM25。若要运行 BGE，在独立终端准备模型并启动本机推理进程：

```sh
uv run --locked --extra search-models python -m short_video_platform search-prepare-models
uv run --locked --extra search-models uvicorn short_video_platform.search.model_app:app_factory \
  --factory --host 127.0.0.1 --port 58081
```

在平台终端配置 `SEARCH_MODEL_URL=http://127.0.0.1:58081`，然后运行 `search-index --embeddings`。启动平台时使用 `SEARCH_RECALL=hybrid` 启用 RRF，或用 `SEARCH_RECALL=vector` 单独测向量。设置 `SEARCH_RERANK=1` 启用原问题与证据的交叉编码重排。模型及配置版本写入回放。辅助通道失败时保留可用结果，并记录降级原因。

## 来源上下文与生成式改写

播放器从当前展示项发起搜索，并先尝试结算观看区间。默认 `SEARCH_CONTEXT=source`，只对指代问句引用同一会话、当前素材版本中已确认的观看区间及其重叠片段。用 `SEARCH_CONTEXT=off` 运行原查询对照。回放保存读时点、当时可见的事件 ID、实际采用的区间、原查询和明确条件。

使用百炼生成搜索词时，在项目根目录的 `.env` 中设置 `SEARCH_CONTEXT=rewrite` 和 `DASHSCOPE_API_KEY`，然后启动平台。

```sh
uv run --locked --env-file .env uvicorn short_video_platform.app:app --host 127.0.0.1 --port 8000
```

平台通过百炼的 OpenAI 兼容接口调用 `qwen3.8-flash`，发送原问题、视频标题和已观看片段的字幕与动作描述。百炼默认使用北京接入地址，可通过 `DASHSCOPE_BASE_URL` 指定以 `/compatible-mode/v1` 结尾的业务空间地址。改写默认超时 4 秒，可用 `SEARCH_REWRITE_TIMEOUT_SECONDS` 调整。超时、接口失败或缺少依据时，按原查询和可用来源继续检索。回放通过 `original`、`context`、`verification`、`retrieval` 和 `rewrite` 分别保存原问、已确认的观看证据、核验文本、发给召回的文本和采用的改写。百炼尝试会记录提供方与模型，成功时还会记录服务返回的模型名（若提供）。[百炼模型说明](https://help.aliyun.com/zh/model-studio/qwen3-8-flash)

使用本机模型时，在模型终端运行：

```sh
uv run --locked --extra search-models python -m short_video_platform search-prepare-models --rewrite
uv run --locked --extra search-models uvicorn short_video_platform.search.model_app:app_factory \
  --factory --host 127.0.0.1 --port 58081
```

平台进程用 `SEARCH_CONTEXT=rewrite` 和 `SEARCH_REWRITE_URL=http://127.0.0.1:58081` 启用本机改写。设置 `SEARCH_REWRITE_URL` 时优先使用本机服务。首个请求会加载权重，默认超时 1.5 秒。生成式改写只补充能由原查询和已观看证据支持的词。已明确换题的查询直接使用新问题。

## 浏览器复现

1. 打开页面，推荐流从外帐教程 A 开始播放，下一条商品视频 B 以自然身份预取。
2. 搜索“雨天怎么搭外帐”，打开标有 `0:35` 的结果。教程 A 共 60 秒，从第 35 秒开始播放。
3. 播到约 `0:48` 时，把 **播放进度** 向后拖到 `0:35`，然后点 **返回推荐流**。原展示项和离开时的位置恢复，下一条按本次搜索和已确认观看重新排序。
4. 从原教程搜索“这套装备包多少钱”。在预算和频次允许时可看到与本地商品标价相符的 B。返回推荐流会恢复教程，混排作用在待播队列。滑到带广告标记的 B，实际曝光后点击 **查看商品**，可在该条的回放中查到 100 分结算。
5. 搜索“装备包，不要带货”可查看 B 的自然展示。同一页同一视频只出现一次。

进度条支持键盘调节。曝光要求当前视频在前台、至少 50% 可见且连续满足 1 秒，口径版本为 `visible-v1`。观看以整数毫秒记录。播放满 15 秒可分段上报，暂停、缓冲、切到后台、完全离开视口、拖动和切换时会结算当前区间。

## 测试

保持 PostgreSQL 与已部署应用的 Vespa 运行。在仓库根目录执行：

```sh
uv run --locked playwright install chromium
uv run --locked pytest -q
```

Linux 缺少浏览器系统依赖时，可用 `uv run --locked playwright install --with-deps chromium`。也可用 `PLAYWRIGHT_CHANNEL=chrome` 运行已安装的 Google Chrome。仅运行数据库、媒体和接口用例时，执行 `uv run --locked pytest -q --ignore=tests/test_browser.py`。

测试连接真实 PostgreSQL 和 Vespa，使用临时 schema、媒体目录和索引命名空间，结束后清理测试索引和 schema。数据库账号需要能创建 schema。Chromium 用例涵盖预取零曝光、搜索跳转的实际呈现帧、离屏时长排除、回拖与恢复、新列表曝光归因、广告点击和自然播完。故障用例可单独运行：

```sh
uv run --locked pytest -q -s tests/test_browser.py -k 'timed_out or late_list or failed_feed_refresh'
```

## 隔离验收与评测

在运行中的开发环境旁另建 Compose 项目。以下例子使用独立的数据库、Vespa 卷、媒体目录、签名密钥和端口。所有终端沿用同一组变量。

```sh
export POSTGRES_PORT=55436 VESPA_PORT=58082 VESPA_CONFIG_PORT=59072
export DATABASE_URL=postgresql://player:player@127.0.0.1:55436/video_player
export VESPA_URL=http://127.0.0.1:58082 VESPA_CONFIG_URL=http://127.0.0.1:59072
export SEARCH_NAMESPACE=acceptance-final PLAYER_DATA_DIR=/tmp/svp-search-final/player
docker compose -p svp-search-final up -d --wait db vespa
uv sync --locked
uv run --locked python -m short_video_platform init
uv run --locked python -m short_video_platform search-deploy
uv run --locked python -m short_video_platform search-index
uv run --locked playwright install chromium
```

在 35 秒的原始素材上，先比较三种证据配置。开启模型服务后，再用同一个带动作描述的索引比较三种召回策略和固定候选上的重排。

```sh
(
  for level in title transcript action; do
    export SEARCH_NAMESPACE="acceptance-eval-${level}"
    uv run --locked python -m short_video_platform search-index --evaluation --evidence "$level"
    uv run --locked python -m short_video_platform search-eval --budget 4 > "eval-${level}.json"
  done
  export SEARCH_NAMESPACE=acceptance-eval-action SEARCH_MODEL_URL=http://127.0.0.1:58081
  uv run --locked python -m short_video_platform search-index --evaluation --embeddings
  uv run --locked python -m short_video_platform search-eval \
    --recall lexical vector hybrid --rerank --budget 4 > eval-models.json
)
SEARCH_REAL_REWRITE_TEST_URL=http://127.0.0.1:58081 \
  uv run --locked pytest -q -s tests/test_search_context.py
```

比较旧筛选、经核实动作说明和判别式核验时，可在同一索引上运行 `search-eval --verify legacy action model --budget 4`。每题每轮召回一次，三种筛选共享候选和标注区间。

每种召回策略最多输出 4 个视频或片段候选。重排对照复用同一次召回及同一批通过证据筛选的候选。JSON 按开发集与留出集分组，保存各查询的候选来源、结果与耗时。实验索引加入雨中风景反例，并在三个证据配置中统一排除简介。可用 `--split holdout` 只复现留出集。[本地验收记录](docs/search-evaluation.md)

在平台终端启动服务，再从另一个配置了相同变量的终端复现修订：

```sh
uv run --locked uvicorn short_video_platform.app:app --host 127.0.0.1 --port 58083
```

```sh
uv run --locked python -m scripts.search_revision --base-url http://127.0.0.1:58083
```

脚本使用 Chromium 播放原始素材，生成带新动作位置的 MP4，将隔离库中 A 的片段从 35 秒移到 42 秒并重新索引。它验证新请求获得 42 秒，旧键重试和回放仍保留旧媒体与 35 秒证据，并输出两个可回放的请求 ID。脚本使用初始种子数据，每个干净环境运行一次。

## 回放

在浏览器开发者工具的 Network 面板中，找到返回推荐流时的 `POST /feed`，复制响应里的 `request_id`。

```sh
REQUEST_ID='替换为响应中的 request_id'
uv run --locked python -m short_video_platform replay "$REQUEST_ID"
```

回放从数据库读取当时的 `items`、素材和排序版本、来源搜索、原词与已采用的改写、候选来源、分数贡献和过滤原因。自然顺序保存在 `decision.natural_order`。新列表在 `decision.mixing` 保存自然起播点和证据、页面得分和位置比较，在 `decision.advertising` 保存候选依据与资格。实际展示顺序在 `items`，预留、实际曝光、结算或释放记录在 `ledger`。

```sh
uv run --locked python -m short_video_platform replay "$REQUEST_ID" --compare
```

两种策略共享同一份冻结余额和打分输入，输出各自模拟预留后的账户快照。成交结果来自同请求的实际 `ledger`。

`decision.feedback` 冻结同一条 PostgreSQL 查询实际看到的事件。已发生但查询时仍不可见的事件可在 `late_feedback_events` 中诊断，历史顺序保持原样。旧决策仍使用原有的 `late_rewatch_events` 字段。回放直接读取快照。

### 会话推荐评测

```sh
uv run --locked pytest -q -s tests/test_recommendation_replay.py
```

评测在独立 Vespa 命名空间写入营绳、收纳箱和价格素材，用同一组观看证据生成三种会话，并对固定候选比较基础、只看原词、只看观看和联合排序。输出逐案的观看覆盖、重看毫秒数、分数贡献，以及自然队列的 Hit@3、首条命中和本轮 `/feed` P95。搜索改写使用可重复的替身，生成推荐和回放时读取保存的改写。输出中的请求 ID 属于本次测试的临时 schema。

### 连续推荐流

在推荐流最后一条点击“下一条”，或让最后一条自然播完，即可加载下一页。续页前浏览器结算当前观看，最多等待约 900 毫秒确认。超时时服务端按当时已确认的反馈决策，浏览器稍后重发原事件。续页失败可点击“重试获取推荐”。收到空页后停止续页，仍可向前翻看。

```sh
uv run --locked pytest -q -s tests/test_feed_pagination.py tests/test_feed_browser.py tests/test_feed_journey.py
```

测试在独立命名空间中生成可区分的露营 MP4，使用 Chromium 跑完搭帐篷、搜索地钉、返回、重看营绳和刷到耗尽的路径。同一组候选分别在有无新观看时请求续页，逐页检查曝光、候选顺序和前页归因。回放中的 `previous_feed_request_id` 指向直接前页，`source_request_id` 指向继承的搜索，`decision.feedback.visible_watch_event_ids` 列出该页的决策实际读到的观看事件。`decision.pagination.prior_video_ids` 记录已送达且仍留在浏览器队列中的视频，`pending_video_ids` 记录其中尚未确认曝光的部分。

```sh
uv run --locked pytest -q -s tests/test_recommendation_deep_recall.py
```

深页测试逐页确认曝光，并对照固定的前 16 条索引命中。实际推荐按合格且不同的视频计数，候选不足时才向后补召。各路共用 600 毫秒 Vespa 预算，每路最多查询四次。原词一路最多检查 128 条原始命中，排序候选池仍为 8 条。索引耗尽、预算用完或检索失败时，保留已取得的候选，再用可播放的基础候选补足。`decision.retrieval` 保存各路的窗口偏移、原始命中数、排除原因、查询耗时和停止原因。

### 跨题材会话评测

在上文的隔离 PostgreSQL 和已部署的 Vespa 环境运行。仓库应包含稳定提交 `3da18b2`。回放入口核对产品代码，按题材创建临时数据库 schema 和索引；合成短片、脚本事件、虚拟商品与预算只用于开发验证。

```sh
uv run --locked python -m scripts.session_eval --output var/cross-domain/sessions.json
uv run --locked python -m scripts.cross_domain_report var/cross-domain/sessions.json > var/cross-domain/report.md
uv run --locked python -m scripts.cross_domain_report var/cross-domain/sessions.json --format json > var/cross-domain/metrics.json
```

咖啡和自行车各有六对回放，分别改变重看、商品指代、主动问价、拒绝广告、转看其他教程、再次问价。报告按题材、素材来源和开发/留出分区单独统计。固定候选对照使用两臂实际候选的交集，同时报告各自在线自然队列。搜索、选中广告与预算预占来自真实接口；脚本会话中的偏好标签用于比较策略，不能推断真实用户点击率。

单独比较原词、已观看片段和 Qwen 改写时，可运行以下入口。默认使用固定模型响应，选择百炼时读取本地凭据并记录实际调用。

```sh
uv run --locked python -m scripts.rewrite_sample_eval --output var/cross-domain/rewrite-fixture.json
uv run --locked --env-file .env python -m scripts.rewrite_sample_eval --provider bailian --output var/cross-domain/rewrite-bailian.json
```

有独立标注后，可把已授权的真实视频和片段装入单独的素材目录和数据库，按上文设置 `PLAYER_DATA_DIR`、`DATABASE_URL` 和独立 `SEARCH_NAMESPACE`，执行普通 `search-index`。每个题材使用单独的题单，沿用仓库的查询 JSONL 格式，每行含 `id/group/split/query/answers`。每个答案提供 `video_id/answer_ms/start_ms`，单位为毫秒；已核实无答案填 `[]`。先冻结划分，再运行留出评测。

```sh
uv run --locked python -m scripts.search_sample_eval /path/to/coffee-queries.jsonl \
  --domain coffee --source-kind real --split holdout --output var/cross-domain/coffee-holdout.json
uv run --locked python -m scripts.cross_domain_report var/cross-domain/coffee-holdout.json
```

该命令使用实际自然搜索路径，核对标注区间、索引指纹与题单哈希。它不写入用户会话或广告流水，适合只具备查询与片段标注的阶段。报告中的 N/A 表示没有相应的评分样本。

## 接口与本地规则

| 接口 | 请求 |
| --- | --- |
| `POST /search` | `query`，可选 `source_entry_id` |
| `POST /feed` | 首屏 `{}`，搜后返回 `{ "source_request_id": "…" }`，续页 `{ "previous_feed_request_id": "…" }` |
| `POST /events` | `events` 数组，每批 1–100 条，提交后返回 204 |

- 会话由服务端签名 Cookie 识别。并发调用列表前，先通过 `GET /` 或一次成功的列表请求建立会话。
- 列表请求携带 `Idempotency-Key`。相同会话、接口、键和请求内容会取回原列表，且保留广告令牌。同键内容改变返回 409。可选字段缺省与 `null` 等价。新列表的自然项与广告都要求 `/media/` 能读取非空文件，广告预占前再次复核。旧键返回的播放地址仍取决于文件当前状态。
- 续页引用同会话的推荐页，并继承该页的来源搜索。每个前页只生成一次续页决策。自动和手动重试复用同一个键，若换键再次续同一页则返回 409。空页是终点。
- 展示项以原样 `entry_id` 关联保存的列表位置。客户端发送 `event_id`、`entry_id`、`type`、带时区的 `occurred_at`，并按类型提供 `from_ms`、`to_ms` 或 `ad_token`。一次事务写入整批。已保存的事件 ID 内容冲突返回 409，每个展示项只保存一次有效曝光。
- 搜索返回自然项的起播点，回放记录素材版本、证据区间及文字、排名依据和索引版本。无证据时返回 200 和空列表，索引故障返回 503 与一个可回放的失败请求 ID，原键可以重试。
- 推荐合并原词、已看动作和已采用的搜索改写三路 BM25 结果，再用可播放的基础候选补足。正常权重为原词 0.60、观看 0.30、基础 0.10。缺少信号时按请求归一化。同一动作的分段 watch 先合并覆盖，再计算回拖后实际再次播过的部分。改写只参与召回。当前、已曝光、下架或无法播放的素材从自然队列中排除。
- 广告独立召回。搜索和搜后推荐分别使用自己的位置折扣，每页最多一条广告，严格超过自然页才投放。付费项的令牌绑定会话、展示项、视频、创意与计划。
- 种子计划 `camp-kit-cpc` 初始预算 300 分，每次按 100 分预留 5 分钟。同一会话 30 分钟内最多两次有效曝光或仍在有效期内的未曝光占位。播放器上报有效曝光后，占位转为实际曝光。预留期内的有效点击按冻结出价结算。点击先到时会等待曝光确认。服务每 5 秒扫描并释放到期的未结算预留，下一次投放也会复核到期记录。经济金额都是整数分，商品标价与模拟点击出价独立。
- 返回时事件发送窗口为 900 毫秒。超时后先用服务端已确认状态取推荐，浏览器保留原 ID 并自动重试。待发队列保存在同会话的当前浏览器标签页中，刷新页面可恢复。
- 搜后刷新推荐失败时，播放器保留恢复后的视频与播放状态，并显示重试入口。新的待播列表成功加载后，切换和预取才恢复。


## 广告与混排验收

```sh
uv run --locked pytest -q tests/test_advertising.py tests/test_lists.py tests/test_events.py
uv run --locked pytest -q tests/test_mixing.py
uv run --locked pytest -q tests/test_ad_ledger.py tests/test_browser.py
uv run --locked pytest -q -s tests/test_ad_acceptance.py tests/test_replay.py
uv run --locked pytest -q
```

验收使用真实 PostgreSQL、Vespa 和 Chromium。`test_mixing.py` 的三组 A/B/C 分数是固定策略样例。`test_ad_acceptance.py` 输出两入口的实际 HTTP 样本和一条结算回放。六组受控会话使用合成同款比价证据，返回流采样仅包括搜后请求。首条答案保留率以自然页有首条的请求为分母，并同时匹配视频与起播点。预留后曝光率和过期释放率以预留笔数为分母。P95 是本地串行列表请求的端到端耗时，按最近秩计算。

配置百炼凭据后可单独验证真实 Qwen 改写及其补召回：

```sh
SEARCH_TEST_BAILIAN=1 SEARCH_CONTEXT=source uv run --locked --env-file .env pytest -q -k 'bailian and (grounded or live)'
```
