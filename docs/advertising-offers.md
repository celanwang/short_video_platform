# 广告商品、报价和短页混排

`uv run --locked python -m short_video_platform init` 会为已有库添加商品目录、商品与素材关联，以及计划的商品和广告主标识。旧的山径计划会补上商品关联，原有报价、出价、预算、点击令牌和历史列表保留。

登记另一广告主时，先在 `ad_products` 为具体款型登记商品标识、名称、可用别名和本地落地页内容，再在 `ad_product_media` 关联已核对的素材。随后为投放建立带独立 `advertiser_id`、创意和预算的计划，将 `product_id` 指向该商品。跨商品共用的别名不足以确认某一款。

计划中的商品报价按整数分填写。可信的报价正文应明确写出具体款型和金额。可选引用包括：

- `/sponsor/<product_id>#sample-price`，读取该商品落地页实际展示的报价正文。首个种子商品沿用 `/sponsor#sample-price`。
- `video:<video_id>#segment:<segment_id>`，读取已关联素材的指定片段，价格结果从该片段起播。
- `video:<video_id>#description`，读取已关联素材的简介。

计划填写的金额须与引用证据解析所得金额一致。系统在预留前复核报价和商品素材关联。无效来源、错款或已变价的广告无法取得新预留。已发列表保留当时的证据和账本归因。

整页混排只有在付费方案比全自然页多占位置时，每新增一位扣 0.50 分。回放保存扣除展示成本前的得分、额外位、展示成本及净增益。满页替换和同素材原位重标的页长不变。

```sh
uv run --locked pytest -q tests/test_mixing.py tests/test_advertising_offers.py tests/test_ad_ledger.py
uv run --locked pytest -q -s tests/test_ad_recall_profile.py
```

召回测量在测试 schema 中分别登记 1、10、100 个匹配同一商品的计划，使用空账本和同一已打开的本地 PostgreSQL 连接。每档预热 3 次、串行测量 25 次。计数包含召回显式执行的 SQL，包括超时设置和恢复。耗时包括召回查询及证据核对，范围止于混排之前。
