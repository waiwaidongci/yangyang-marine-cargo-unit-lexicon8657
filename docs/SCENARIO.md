# 海运舱单计量缩写和箱型的操作演示

在工程根目录对新库运行 `python3 -m service --db state/demo.sqlite3 demo`。输出逐步列出结构化响应。使用 `python3 -m service actions` 获取其余操作，`interpret-cargo-quantity` 是一个可单独调用的业务入口。按下表准备前置状态后，再执行该动作。

| 步骤 | 动作 | 核对字段或状态 |
| --- | --- | --- |
| 1 | `stage-cargo-circular` | `packet`、`accepted`、`rejected` |
| 2 | `show-source-rejections` | `next_position`、`rejected` |
| 3 | `publish-cargo-circular` | `version` |
| 4 | `interpret-cargo-quantity` | `outcome`、`match_ids` |
| 5 | `interpret-cargo-quantity`（未精确命中） | `candidate_ids`、`candidate_note` |
| 6 | `capture-declaration-query`（带 `adopt`） | `case`、`created`、`adopted` |
| 7 | `capture-declaration-query` | `case`、`created` |
| 8 | `flag-evidence` | `incident_sequence` |
| 9 | `interpret-cargo-quantity` | `outcome` |
| 10 | `replay-observation` | `result_changed`、`live_outcome` |
| 11 | `review-observation` | HTTP 409 |
| 12 | `clear-evidence` | `incident_sequence` |
| 13 | `stage-cargo-circular` | `packet`、`accepted`、`rejected` |
| 14 | `publish-cargo-circular` | `version` |
| 15 | `interpret-cargo-quantity` | `outcome`、`match_ids` |
| 16 | `restore-cargo-circular` | `version`、`restored_from` |
| 17 | `interpret-cargo-quantity` | `outcome`、`match_ids` |
| 18 | `review-observation` | `verdict`、`ordinal` |
