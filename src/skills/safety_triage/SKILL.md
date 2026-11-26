# safety_triage

入口：`src.graph.safety.reconcile_verdict`

最终安全等级只由该函数代码产生。`safety_judge` 节点可以抽取手册线索，但必须把线索交给本函数，丢弃任何模型直接给出的 level。

偏序：`stop_now` 严于 `check_soon` 严于 `continue`。网络不得改松手册等级。
