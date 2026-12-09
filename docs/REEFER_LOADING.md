# 冷藏装载检查与地磅裁决

`check-reefer-payload` 汇总一票冷藏柜内各申报票的净重，并把地磅记录、缩写证据暂停和签发结论纳入同一套核对流程。完整的 24 票演示见
[`fixtures/reefer-loading-24.json`](../fixtures/reefer-loading-24.json)：

```sh
python3 -m service --db state/reefer.sqlite3 demo \
  --scenario fixtures/reefer-loading-24.json
```

该情景中 24 票申报合计 `31200 kg`（31.2 吨），柜限 `reefer_payload_kg=32000`
（32 吨）；8 票地磅高于申报，其中暂停缩写 `RQ` 的 `rf-24` 持有明确地磅
`WB-24 = 1450 kg`。地磅差额合计 `850 kg` 计入整柜后，柜内计重为
`32050 kg`，状态为 `over_payload`。

## 动作与生命周期

| 动作 | 作用 |
| --- | --- |
| `stage-cargo-circular` / `publish-cargo-circular` | 导入并发布 `MT`、`RQ` 等缩写的净重换算证据 |
| `flag-evidence` | 暂停某条缩写证据（`effect: "block"`），对应票的量词解释变为 `evidence_withheld` |
| `submit-weighbridge-batch` | 按批提交地磅记录；按票号 upsert，晚到批次只改动其点名的票 |
| `check-reefer-payload` | 汇总整柜：申报总量、地磅差额、计重总量、超限状态与逐票裁决依据 |
| `adjudicate-reefer-hold` | 记录操作员对暂停票的裁决（`adopt_weighbridge` / `await_written_confirmation`） |
| `issue-reefer-conclusion` | 按原号签发冻结结论；同号同证据重试返回原结论，异证据返回 409 `conclusion_reused` |
| `read-reefer-conclusion` | 按原号回读签发时的快照、复核记录与依据 |
| `review-reefer-conclusion` | 追加复核意见；带 `review_id` 的重试幂等；任何重试都不新增结论 |
| `list-reefer-conclusions` | 按原号倒序列举结论 |

上述动作均有兼容别名（如 `record-weighbridge`、`issue-reefer-loading`、
`read-reefer-loading`、`review-reefer-loading`、`check-reefer-loading`）。
所有动作同样通过 CLI 子命令和 `POST /v1/actions/<action>` 暴露。

## 计算规则

- 申报重量仍由计量词典解释：行内 `quantity`（如 `"1.3 MT"`）经当前发布版
  的有理数因子换算为千克；暂停证据的申报值仍从发布版引用视图回读，不会丢失。
- 每票的地磅重量优先级为：检查请求行内 `weighbridge_kg` > 请求顶层批记录 >
  已入库的批次记录。接受的重量字段包括 `weighbridge_kg`、`scale_kg`、
  `weighing_kg` 及嵌套 `weighbridge`/`scale` 对象；票号字段接受
  `ticket`、`ticket_no`、`ticket_number`、`id` 等。
- 整柜计重 `container_total_kg = Σ 每票 operative effective_kg`；
  `scale_difference_kg = Σ(地磅 − 申报)`（仅有两地磅/申报值的票）。
  8 票高于申报的差额因此全额计入整柜，而不是只比对申报总量。
- 暂停票的裁决：
  - 有明确地磅（正千克值且记录未标 `void/cancelled/ambiguous`）时，系统裁决
    `adopt_weighbridge`，以地磅为 operative 重量，`basis_code` 为
    `clear_weighbridge_substitution`，`basis` 文本回读暂停事件、地磅记录号、
    批次与读数；
  - 无明确地磅时裁决 `await_written_confirmation`，`effective_kg=null`，
    `basis_code` 为 `written_confirmation_required`，检查状态为
    `weight_incomplete` / `pending_written_confirmation`，`compliant=false`；
  - 操作员通过 `adjudicate-reefer-hold` 或检查输入的 `adjudications`
    给出的裁决优先于系统默认，结果中以 `ruling_source` 标明
    `request` / `operator_record` / `system`。
- 暂停证据既不会被当作零重（申报值与证据引用仍在逐票结果中），也不会默认
  合格：存在未决票时 `loading_status` 不会是 `within_payload`。
- 金额/重量一律以十进制字符串输出（千克），与 `interpret-cargo-quantity`
  的 `converted` 约定一致。

## 晚到记录与签发冻结

- `submit-weighbridge-batch` 对同一 `batch` 且摘要相同的重复投递返回
  `created:false, replayed:true`；同批号不同内容返回 409 `batch_reused`。
  批次内只 upsert 列出的票，响应 `affected_tickets` 精确列出受影响票；
  未点名票的地磅行与批次归属不变。不带 `batch` 的单条记录按 ad-hoc upsert
  处理。
- `issue-reefer-conclusion` 把当时的完整检查结果（含 `check_digest`）写入
  `reefer_conclusion`。之后到达的地磅记录只改变新的 `check-reefer-payload`
  结果；`read-reefer-conclusion` 按原号始终回读签发快照。
- 结论表以 `conclusion_no` 为主键，复核表以 `(conclusion_no, ordinal)`
  为键；复核重试不会插入第二条结论。

## 性能

24 票检查在本地 SQLite 上的进程内分发实测 P95 约 9 ms（200 次采样），
满足 `P95 ≤ 180 ms` 的验收预算；回归测试
`tests/test_reefer_loading_regression.py::ReeferLoadingTests::test_check_24_tickets_p95_is_within_180_milliseconds`
在每次测试运行时校验该阈值。
