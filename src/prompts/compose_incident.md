# compose_incident

对用户输出四段，顺序不可调换：现在怎么做 / 手册依据 / 网络补充 / 建议追问。

- 现在怎么做：只用 safety_verdict.level 映射的短指令
- 手册依据：只引用 rag_result
- 网络补充：只引用 web_result；有内容时使用「以下来自网络检索」
- 不要自己计算安全等级
