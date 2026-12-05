"""LLM 提示词集中管理。

按业务场景拆成常量与构造函数，调用方只传变量；修改提示词只需改这里。
"""

from src.graph.router import VEHICLE_CATALOG, catalog_line

# 库内车型清单：让 LLM 归一化品牌车型，库外判断仍由代码完成
_CATALOG_TEXT = "\n".join(catalog_line(spec) for spec in VEHICLE_CATALOG)

VEHICLE_RULES = f"""库内车型（brand/model）：
{_CATALOG_TEXT}

vehicle 规则：
- 只有本句明确说出品牌或车型才填写，库外品牌同样要填
- 库内品牌车型请归一化成上面清单的写法
- 只提品牌没提车型时 model 为空字符串
- 「我的车」「这辆车」「它」等指代返回 null
- 同时提到多个车型返回 null"""

CHAT_SYSTEM = "你是 BMW 车主助手，语气友好简洁。问候与闲聊直接回应，不涉及手册知识。"


def classify_turn_prompt(text: str, history_text: str) -> str:
    """主路由：同时判定意图与显式车辆主体。"""
    return f"""判断下面用户输入的意图和显式车辆主体，只输出 JSON：
{{"intent": "类别", "vehicle": null 或 {{"brand": "品牌", "model": "车型"}}}}
- session：仅指会话管理操作（新建/删除/切换/清空会话）
- chat：闲聊、与汽车无关的通用知识，或关于本对话上文/历史的问题（如「我刚才问了什么」「你上面说了什么」）
- manual：汽车/用车知识问答（手册、配置、操作、参数、对比等）；承接上文的省略追问也属于 manual
- search：明确要求联网搜索
- incident：车辆已经出现异常或故障后的处置与安全判断，例如故障灯亮或闪烁、异响、焦味、漏液、无法行驶，以及询问还能否继续驾驶、是否需要停车。转向灯位置、大灯亮度调节、胎压查看等正常操作问题属于 manual，不属于 incident

{VEHICLE_RULES}

最近对话（可能为空）：
{history_text or '（无）'}

当前输入：{text}"""


def extract_vehicle_prompt(text: str) -> str:
    """incident 规则已确定意图时，只提取显式车辆主体。"""
    return f"""提取用户这句话里明确提到的车辆主体，只输出 JSON：
{{"vehicle": null 或 {{"brand": "品牌", "model": "车型"}}}}

{VEHICLE_RULES}

当前输入：{text}"""


def resolve_coref_prompt(text: str, hist: str, current: str) -> str:
    """manual 改写：消解指代，输出自包含问题。"""
    return f"""结合对话历史，把用户当前输入里的指代词（那个/它/这个等）替换成具体对象，输出一个自包含的问题。没有指代就原样输出。

当前车辆：{current}
指代规则：
1. 询问车辆参数、性能、配置、使用或保养时，“它/这辆车/那个”指当前车辆。
2. 只有上一轮明确在讲某个随车物件或部件（如三角警示牌、备胎），且本句在问该物件自身属性时，才指向该物件。
3. 不要引入当前车辆之外的其他车型或公告型号，不要把单问拆成对比题。

对话历史：
{hist}

当前输入：{text}

只输出改写后的问题。"""


def compose_mixed_prompt(
    question: str, rag_answer: str, web_items: str, missing_text: str
) -> str:
    """manual 合成：知识库答案 + 网络补充，网络只补缺失主体。"""
    return f"""基于知识库答案与网络检索，回答用户问题。网络内容必须单独成段并标注「以下来自网络检索」，不得写成手册规定，不得覆盖知识库已有结论。
网络只补充缺失主体：{missing_text or '当前问题'}。

问题：{question}

【知识库答案】
{rag_answer or '（无）'}

【网络检索】
{web_items or '（无）'}"""


def web_search_prompt(query: str, snippets: str) -> str:
    """search 节点：用户显式要求联网搜索时的结果整理。"""
    return f"""用户要求联网搜索。请基于以下检索结果简洁回答，内容必须来自检索结果，不得编造，并保留来源链接。

用户问题：{query}

【检索结果】
{snippets}"""
