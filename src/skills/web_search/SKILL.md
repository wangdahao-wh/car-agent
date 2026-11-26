# web_search

入口：`src.tools.web_search.search`

incident 中由 `web_scout` 调用。查询由 brief.symptom 拼出。
失败返回 `{items:[], error}`，不抛给用户。
