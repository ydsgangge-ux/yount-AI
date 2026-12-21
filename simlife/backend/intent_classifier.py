"""
行动意图判定器 —— 独立于剧情与钩子内容

只读取"本轮行动文本"，输出意图、剧情钩子注入档位与置信度。
不读取 state / 钩子列表 / 剧情线，保证判定客观、可复现、可单测。

hook_mode:
  off   本轮不注入剧情钩子（逃离、隐居、休闲、生活技能）
  force 必须承接至少一个旧钩子（明确在追查/赴约/兑现承诺）
  soft  可选（默认，与当前行动相关才轻描一笔）
"""

# 明确追查 / 赴约 —— 最强信号，优先级高于逃离
_FOLLOW_KW = (
    "调查", "追查", "线索", "查清", "弄清", "查明", "继续查", "回去看看",
    "回去找", "赴约", "履行", "兑现", "承诺", "约定", "旧事", "那个悬念",
    "上次的", "之前的线索", "追寻", "跟踪", "打听消息", "打听一下",
    "打探消息", "打探一下", "询问消息", "寻找下落", "查明真相", "真相",
)

# 中性移动词：只有和"查看/情况/下落/约定"等组合时才升为追查
_TRAVEL_KW = ("前往", "去往", "出发", "赶路", "动身", "启程", "上路")
_TRAVEL_FOLLOW_KW = ("看看", "查看", "打探", "下落", "情况", "约定", "旧事", "真相")

# 逃离 / 隐居
_ESCAPE_KW = (
    "逃离", "逃走", "逃跑", "远走高飞", "离开这里", "离开这座", "远离这里",
    "躲开", "躲避", "隐居", "避世", "归隐", "退隐", "去偏远", "偏僻",
    "人烟稀少", "世外", "清静", "安静待着", "不管了", "不理会", "置身事外",
    "放下这些", "重新开始",
)

# 休闲 / 生活技能（也不该被旧钩子打断）
_RELAX_KW = (
    "休息", "睡一觉", "睡觉", "扎营", "露营", "钓鱼", "做饭", "烹饪", "采集",
    "采矿", "伐木", "种植", "收获", "锻造", "炼药", "逛逛", "散步", "闲逛",
    "看看风景", "放松", "发呆", "晒太阳",
)

# 关键词前 4 字内出现这些词 → 视为否定（"不再调查""没有线索"）
_NEG_PREFIX = ("不", "别", "不再", "停止", "放弃", "懒得", "无需", "不必",
               "没想", "没有", "没", "无")


def _hit(text: str, kw: str) -> bool:
    """关键词命中且未被就近否定。"""
    start = 0
    while True:
        i = text.find(kw, start)
        if i < 0:
            return False
        prefix = text[max(0, i - 4):i]
        if not any(n in prefix for n in _NEG_PREFIX):
            return True
        start = i + len(kw)


def _hits(text: str, kws) -> list:
    return [k for k in kws if _hit(text, k)]


def classify_action(action: str) -> dict:
    """判定一次行动的意图与钩子档位（纯函数，不依赖任何剧情状态）。"""
    text = (action or "").strip()
    if not text:
        return {"intent": "other", "hook_mode": "soft", "confidence": 0.3,
                "reason": "空行动，默认可选"}

    # 1) 追查/赴约 —— 最强，优先于逃离（"离开这里去打听消息"应判 force）
    follow = _hits(text, _FOLLOW_KW)
    if follow:
        return {"intent": "follow_up", "hook_mode": "force", "confidence": 0.9,
                "reason": "命中追查/赴约词：" + "、".join(follow[:3])}

    travel = _hits(text, _TRAVEL_KW)
    # 中性移动 + 明确的查看/情况/约定 → 也视为追查
    if travel:
        combo = _hits(text, _TRAVEL_FOLLOW_KW)
        if combo:
            return {"intent": "follow_up", "hook_mode": "force", "confidence": 0.75,
                    "reason": "移动+" + "、".join(combo[:2]) + "，视为追查"}

    # 2) 逃离/隐居
    escape = _hits(text, _ESCAPE_KW)
    if escape:
        return {"intent": "escape", "hook_mode": "off", "confidence": 0.9,
                "reason": "命中逃离/隐居词：" + "、".join(escape[:3])}

    # 3) 休闲/生活技能
    relax = _hits(text, _RELAX_KW)
    if relax:
        return {"intent": "relax", "hook_mode": "off", "confidence": 0.85,
                "reason": "命中休闲/生活词：" + "、".join(relax[:3])}

    # 4) 赶路/其他 → 可选
    if travel:
        return {"intent": "travel", "hook_mode": "soft", "confidence": 0.6,
                "reason": "赶路，钩子可选"}
    return {"intent": "other", "hook_mode": "soft", "confidence": 0.5,
            "reason": "无明确意图，钩子可选"}
