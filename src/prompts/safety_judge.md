# safety_judge

只读 rag_result 与 web_result。不要改写原文，不要直接写给用户的 answer。

最终 level 必须调用 src.graph.safety.reconcile_verdict。若模型抽出了 level，丢弃，不得写入 state。
