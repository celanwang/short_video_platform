# short_video_platform

Short video playback, search, recommendations, and ads.

单机短视频平台，当前提供可播放的搜索结果和推荐流。浏览器用 HTML5 video 播放本地 MP4，FastAPI 提供列表和事件接口，PostgreSQL 保存视频、列表快照和播放事件。搜索和自然推荐使用单节点 Vespa，广告由本地规则提供。[视频搜索设计](https://q0kyes8lnt5.feishu.cn/wiki/CkJBwLE37iLRDikwNIzcTQfznIc) · [播放器设计](https://q0kyes8lnt5.feishu.cn/wiki/Ms3Qw6zqbiWigCk8aYqcNntdnXA) · [会话推荐设计](https://q0kyes8lnt5.feishu.cn/wiki/VCIRwAuGVi2GtEkiXeLcRW5Gn6e)

## 项目目录

- `short_video_platform/player/` 包含浏览器播放器、待发事件队列及事件写入接口。
- `short_video_platform/lists.py` 编排搜索与推荐列表，`recommendation.py` 读取反馈并生成自然队列，`decisions.py` 处理广告展示。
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

打开 [播放器](http://127.0.0.1:8000/)。`init` 初始化 PostgreSQL 表、写入种子数据，并用依赖内的 FFmpeg 生成四条可拖动的无声 MP4。媒体保存在 `var/media-v1/`。重复执行会复用已有媒体，并保留已经编辑的视频记录。服务端签名密钥默认也保存在 `var/`。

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

1. 打开页面，推荐流从外帐教程 A 开始播放，下一条显示自然对比 C。此时 C 已开始预取。
2. 输入 “雨天怎么搭外帐”，点击搜索，打开标有 `0:35` 的结果。教程 A 共 60 秒，从第 35 秒开始播放。
3. 播到约 `0:48` 时，把 **播放进度** 向后拖到 `0:35`，然后点 **返回推荐流**。原展示项和离开时的位置恢复，下一条按本次搜索和已确认观看重新排序。
4. 点击 **下一条** 消费新队列。商品视频 B 的广告标识在标题上方，**查看商品** 打开本地落地页。播放器的播放、暂停和滑块照常可用。
5. 搜索 “装备包” 可看到同一条商品视频的两种展示。带广告标识的结果在列表和播放页都显示标识，自然结果使用普通播放入口。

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

回放从数据库读取当时的 `items`、素材和排序版本、来源搜索、原词与已采用的改写、候选来源、分数贡献和过滤原因。自然顺序保存在 `decision.natural_order`，包含广告的实际展示顺序保存在 `items`。

`decision.feedback` 冻结同一条 PostgreSQL 查询实际看到的事件。已发生但查询时仍不可见的事件可在 `late_feedback_events` 中诊断，历史顺序保持原样。旧决策仍使用原有的 `late_rewatch_events` 字段。回放直接读取快照。

### 会话推荐评测

```sh
uv run --locked pytest -q -s tests/test_recommendation_replay.py
```

评测在独立 Vespa 命名空间写入营绳、收纳箱和价格素材，用同一组观看证据生成三种会话，并对固定候选比较基础、只看原词、只看观看和联合排序。输出逐案的观看覆盖、重看毫秒数、分数贡献，以及自然队列的 Hit@3、首条命中和本轮 `/feed` P95。搜索改写使用可重复的替身，生成推荐和回放时读取保存的改写。输出中的请求 ID 属于本次测试的临时 schema。

## 接口与本地规则

| 接口 | 请求 |
| --- | --- |
| `POST /search` | `query`，可选 `source_entry_id` |
| `POST /feed` | 初次传 `{}`，从搜索返回时可传 `source_request_id` |
| `POST /events` | `events` 数组，每批 1–100 条，提交后返回 204 |

- 会话由服务端签名 Cookie 识别。并发调用列表前，先通过 `GET /` 或一次成功的列表请求建立会话。
- 列表请求携带 `Idempotency-Key`。相同会话、接口、键和请求内容会取回原列表，且保留广告令牌。同键内容改变返回 409。可选字段缺省与 `null` 等价。
- 展示项以原样 `entry_id` 关联保存的列表位置。客户端发送 `event_id`、`entry_id`、`type`、带时区的 `occurred_at`，并按类型提供 `from_ms`、`to_ms` 或 `ad_token`。一次事务写入整批。已保存的事件 ID 内容冲突返回 409，每个展示项只保存一次有效曝光。
- 搜索返回自然项的起播点，回放记录素材版本、证据区间及文字、排名依据和索引版本。无证据时返回 200 和空列表，索引故障返回 503 与一个可回放的失败请求 ID，原键可以重试。
- 推荐合并原词、已看动作和已采用的搜索改写三路 BM25 结果，再用可播放的基础候选补足。正常权重为原词 0.60、观看 0.30、基础 0.10。缺少信号时按请求归一化。同一动作的分段 watch 先合并覆盖，再计算回拖后实际再次播过的部分。改写只参与召回。当前、已曝光、下架或无法播放的素材从自然队列中排除。
- 广告在自然排序之后混排。每个候选展示可选关联创意，有创意才签发广告令牌。令牌绑定会话、展示项、视频和创意。
- 返回时事件发送窗口为 900 毫秒。超时后先用服务端已确认状态取推荐，浏览器保留原 ID 并自动重试。待发队列保存在同会话的当前浏览器标签页中，刷新页面可恢复。
- 搜后刷新推荐失败时，播放器保留恢复后的视频与播放状态，并显示重试入口。新的待播列表成功加载后，切换和预取才恢复。
