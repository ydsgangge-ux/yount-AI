"""
AI 生成器 - 生成人物卡 + NPC卡 + Activity描述 + 事件队列
支持多种工作模式：上班族 / 自由职业 / 学生 / 旅行博主
支持多世界观：现代世界（默认）+ 自定义世界（fantasy/scifi/...）
"""
import json
import random
import sys
from pathlib import Path
from typing import Any, Optional

# 复用主项目的 LLM 客户端
_PROJECT_ROOT = Path(__file__).parent.parent.parent
sys.path.insert(0, str(_PROJECT_ROOT))

from engine.llm_client import create_client

# ── 世界观生成超时（秒）──
# 部分模型（如 glm-5.3-flash）强制开启思考且思考链很长，一次性输出整份 8000 token
# 的世界设定很容易超过 llm_client 默认的 90 秒 → 被判超时、生成失败。
# 主设定给足 5 分钟，城镇批量命名/区域细化等辅助调用给 3 分钟。
_WORLD_GEN_TIMEOUT = 300
_WORLD_AUX_TIMEOUT = 180


def _strip_controls_json(s: str) -> str:
    """清理 JSON 中的控制字符（保持引号内语义）"""
    import re as _re_sj
    def fix_string(m):
        inner = m.group(1)
        inner = inner.replace('\t', ' ').replace('\n', '\\n').replace('\r', '')
        return '"' + inner + '"'
    return _re_sj.sub(r'"((?:[^"\\]|\\.)*)"', fix_string, s)


def _repair_json(text: str) -> str:
    """尽力修复 LLM 输出中的常见 JSON 语法错误（保守、不误伤）"""
    import re as _re_rj
    s = text
    # 1. 去掉代码块围栏 ```json ... ```
    s = _re_rj.sub(r'```(?:json)?', '', s)
    # 2. 去掉尾随逗号（对象和数组内）
    s = _re_rj.sub(r',(\s*[}\]])', r'\1', s)
    # 3. 把单引号字符串转双引号（只处理简单无转义情况）
    s = _re_rj.sub(r"(?<!\\)'([^'\\]*)'(?=\s*[,:}\]])", r'"\1"', s)
    # 4. 保守补缺逗号：
    #    a) 值后紧跟下一个键：闭合括号/数字/布尔/null 后跟引号 → "a":1 "b" → "a":1, "b"
    s = _re_rj.sub(r'([}\]0-9truefalsenul])(\s*)("(?![:\s]))', r'\1,\2\3', s)
    #    b) 对象/数组后跟对象/数组：} {、] [、} [、] { → 补逗号
    s = _re_rj.sub(r'([}\]](?:\s*))([\[\{](?!\s*[,:\}]))', r'\1,\2', s)
    #    c) 相邻字符串：字符串值后紧跟另一个字符串键（非冒号前） → "a" "b" → "a", "b"
    s = _repair_adjacent_strings(s)
    # 5. 提取第一个 JSON 对象/数组（若前后有杂文本）
    match = _re_rj.search(r'[\{\[][\s\S]*[\}\]]', s)
    if match:
        s = match.group(0)
    return s


def _repair_adjacent_strings(s: str) -> str:
    """用字符扫描修复相邻字符串缺逗号：'值'后紧跟'"'(新键开头)时补逗号。
    只处理成对匹配的字符串，避免误伤冒号/逗号后的正常结构。
    """
    out = []
    i, n = 0, len(s)
    while i < n:
        ch = s[i]
        if ch == '"':
            # 找字符串结束
            j = i + 1
            while j < n:
                if s[j] == '\\':
                    j += 2
                    continue
                if s[j] == '"':
                    break
                j += 1
            if j >= n:
                # 未闭合，直接追加剩余
                out.append(s[i:])
                break
            # 完整字符串 s[i:j+1]
            out.append(s[i:j+1])
            k = j + 1
            # 跳过空白
            while k < n and s[k] in ' \t\r\n':
                k += 1
            # 如果后面紧跟 '"'（新字符串），且前面不是 ':' 或 ','，则补逗号
            if k < n and s[k] == '"':
                # 检查这个字符串是否前面是冒号(即它是键) — 通过看 i 前面一个非空白字符判断
                prev = _last_non_space(out)
                if prev not in (':', ',', '[', '{'):
                    out.append(',')
            i = k
        else:
            out.append(ch)
            i += 1
    return ''.join(out)


def _last_non_space(parts: list) -> str:
    """取已输出部分的最后一个非空白字符（用于判断上下文）"""
    for p in reversed(parts):
        if p is None:
            continue
        if isinstance(p, str):
            for c in reversed(p):
                if c not in ' \t\r\n':
                    return c
    return ''


def _safe_json_loads(text: str):
    """安全解析JSON：清理控制字符 + 修复常见语法错误 + 提取JSON块
    依次尝试：直接解析 → 控制字符清理 → 语法修复 → 正则提取
    """
    import re as _re_sj
    if not text or not isinstance(text, str):
        raise ValueError("空或非字符串的JSON输入")

    def _try_load(s):
        try:
            return json.loads(s)
        except json.JSONDecodeError:
            return None

    # 1. 直接解析
    r = _try_load(text)
    if r is not None:
        return r

    # 2. 清理控制字符后解析
    cleaned = _strip_controls_json(text)
    r = _try_load(cleaned)
    if r is not None:
        return r

    # 3. 语法修复（尾随逗号/缺逗号/单引号/围栏/杂文本）
    repaired = _repair_json(cleaned)
    r = _try_load(repaired)
    if r is not None:
        return r

    # 4. 修复后再清一次控制字符
    r = _try_load(_strip_controls_json(repaired))
    if r is not None:
        return r

    # 5. 正则提取 JSON 块
    match = _re_sj.search(r'[\{\[][\s\S]*[\}\]]', text)
    if match:
        r = _try_load(match.group(0))
        if r is not None:
            return r
        r = _try_load(_repair_json(match.group(0)))
        if r is not None:
            return r
        # 6. 截断补全：LLM输出被max_tokens截断时，末尾缺闭合括号 → 按括号栈补全重试
        r = _try_load_closed(_repair_json(match.group(0)))
        if r is not None:
            return r

    # 7. 截断在最深处（连一个闭合括号都没有，正则提取不到）：
    #    从第一个 {/[ 位置截取，按括号栈补全闭合符，救回最深截断场景
    m2 = _re_sj.search(r'[\{\[]', text)
    if m2:
        r = _try_load_closed(text[m2.start():])
        if r is not None:
            return r

    raise json.JSONDecodeError("无法修复的JSON", text, 0)


def _try_load_closed(s: str):
    """尝试补全被截断的JSON：按括号栈从内到外补闭合符，直到能解析（针对LLM输出截断）"""
    stack = []
    in_str = False
    i, n = 0, len(s)
    while i < n:
        c = s[i]
        if in_str:
            if c == '\\':
                i += 2
                continue
            if c == '"':
                in_str = False
        else:
            if c == '"':
                in_str = True
            elif c in '{[':
                stack.append(c)
            elif c in '}]':
                if stack:
                    stack.pop()
        i += 1
    if not stack:
        return None
    suffix = ''.join('}' if c == '{' else ']' for c in reversed(stack))
    try:
        return json.loads(s + suffix)
    except json.JSONDecodeError:
        return None


def _llm_json(llm, prompt: str, *, max_tokens: int, temperature: float = 0.8,
              attempts: int = 3, label: str = "", timeout: Optional[int] = None,
              thinking: bool = False) -> Any:
    """调用 LLM 生成结构并安全解析出 JSON（dict/list）。

    统一处理三类 LLM 通病：
    - 默认思考模式导致 content 为空 → 强制 thinking=False
    - 偶发空响应 / 超时 → 自动重试（最多 attempts 次）
    - JSON 背毛刺 / 被 markdown 包裹 → 正则提取 + _safe_json_loads 多层修复

    返回解析成功的 dict/list；全部尝试失败返回 None（调用方用兜底逻辑兜住）。
    """
    if attempts < 1:
        attempts = 1
    last_err = ""
    for _i in range(attempts):
        try:
            resp = llm.generate(prompt, max_tokens=max_tokens,
                                temperature=temperature, thinking=thinking,
                                timeout=timeout)
        except Exception as e:
            last_err = f"调用异常: {e}"
            continue
        if not resp or not str(resp).strip():
            last_err = "空响应"
            continue
        # 直接交给 _safe_json_loads：内部已包含 直接解析→清理→修复→正则提取→截断补全
        # 不再提前正则提取（截断在最深处、连闭合括号都没有的响应，提前提取会直接漏掉）
        try:
            data = _safe_json_loads(str(resp))
        except Exception as e:
            last_err = f"解析失败: {e}"
            continue
        if data:
            return data
        last_err = "解析结果为空"
    print(f"[SimLife] {label or 'LLM-JSON'} {attempts}次尝试后失败: {last_err}")
    # 诊断：打印原始响应摘要，便于定位 LLM 到底输出了什么
    try:
        _raw = resp if 'resp' in locals() else None
        if _raw:
            _sn = str(_raw)
            _sn = _sn[:400] + ('…' if len(_sn) > 400 else '')
            print(f"[SimLife] {label or 'LLM-JSON'} 原始响应前400字符: {_sn!r}")
    except Exception:
        pass
    return None


def _get_world_context() -> str:
    """获取当前世界观的 context 文本，现代世界返回空字符串"""
    try:
        from simlife.worlds.world_manager import load_world_setting, build_world_context
        ws = load_world_setting()
        if ws:
            return build_world_context(ws)
    except Exception:
        pass
    return ""


def _get_story_influences() -> str:
    """读取用户聊天中对剧情的影响信息"""
    try:
        from engine.simlife_client import SimLifeClient
        sl = SimLifeClient()
        return sl.get_story_influences()
    except Exception:
        return ""


def _get_world_guide(guide_type: str = "character") -> str:
    """获取世界观的生成引导（character/activity/event）"""
    try:
        from simlife.worlds.world_manager import load_world_setting
        ws = load_world_setting()
        if ws:
            if guide_type == "character":
                from simlife.worlds.world_manager import build_character_guide
                return build_character_guide(ws)
            elif guide_type == "activity":
                from simlife.worlds.world_manager import build_activity_guide
                return build_activity_guide(ws)
            elif guide_type == "event":
                from simlife.worlds.world_manager import build_event_guide
                return build_event_guide(ws)
    except Exception:
        pass
    return ""


# ── 主题设定骨架 ──────────────────────────────────────────────
# 用户只给一句主题（如"葬送的芙莉莲"）时，LLM 倾向原创自由发挥。
# 这里把"已识别的主题"升级为"设定契约"：命中关键词 → 强制世界类型 +
# 注入字段级硬约束 + 兜底时用主题专属 BOSS，保证生成结果真正贴合主题。

_THEME_SKELETONS = {
    "frieren": {
        "name": "葬送的芙莉莲",
        "keywords": ["芙莉莲", "弗里伦", "frieren", "葬送"],
        "world_type": "fantasy",
        "constraints": """本世界致敬《葬送的芙莉莲》的世界观风格，以下每一项都是硬性设定，不得偏离：

1. 时代背景：魔王已被"勇者一行"讨伐多年，世界处于和平的后日谈年代。禁止"魔王即将复活/封印松动/大军压境"式的紧张主线；真正的冲突来自人心、历史遗留与未知遗迹的谜团。
2. 时间母题：精灵等长寿种族以百年为单位感知时间，人类以十年为单位。叙事必须体现"时间的流逝与沉淀"：旅程以月、季、年计，修炼与学习以年计；主角与寿命短暂的人类同伴的羁绊，建立在对生命短暂之美的珍视上。
3. 种族（必须包含且仅包含以下框架）：
   - 人类：寿命短暂（约80年），生命力与创造力旺盛，社会复杂；
   - 精灵：超长寿（千年以上），魔法天赋极高，情感内敛、以百年为单位看待世事；
   - 矮人：长寿（约300-500年），重工艺与契约；
   - 魔族（必须存在！）：会说话、外表接近人类、拥有魔力，但本质是完全无法与人类互相理解、以人为食的猎食性天敌。魔族可以伪装、谈判、欺骗，但绝无"洗白共存"的可能；禁止魔族与人类混血设定。
4. 力量体系（魔法是核心，必须包含）：
   - 魔法＝知识的具象化：魔法效果由施法者的想象、理解与知识塑造，而非单纯咒语；
   - 魔力感知/魔力探测：能感知他人的魔力流动与强弱；
   - 魔力压制：高阶法师压制范围内敌人的魔力；
   - 法术防御魔法：专门抵御魔法的防御术；
   - 杀人魔法：人类专门为对抗魔族发明的对魔族特攻魔法（需在 history 中交代其由某人类法师流派发明）；
   - 战士/武技体系与魔法并行（勇者式剑技、体术、武器专精）。
5. 势力：人类王国与教会（负责讨伐不死者与魔族、镇压遗迹）、冒险者公会（承接委托）、魔法使师徒传承体系（师徒是魔法学习的主要方式）。魔族高层有潜伏人间的"魔族个体"与魔王军残党。
6. 探索要素：大陆遍布上古魔法文明遗迹与魔王战争遗留物；勇者一行的传说、雕像与遗物散落各地，成为旅行者的路标与怀念对象。
7. 世界BOSS：以古代遗迹守卫者、被封印的远古灾厄、隐藏的高阶魔族个体、执念不散的亡灵、超越时代的古老存在为主，体现"时间的沉淀"；每个BOSS允许谈判/求饶/逃跑/加入的余地。
8. 主角定位：主角是一位寿命极长的精灵魔法使（类似芙莉莲的定位），以人类的尺度重新认识世界；身边应有人类同伴（勇者后裔/学徒/佣兵等）。角色名与地名可原创但必须贴合欧式奇幻语感，也可致敬原作角色名。
9. 命名：所有名称采用欧式奇幻风格（德语系/北欧系语感），禁止中文武侠/仙侠/修仙风格命名。""",
        "default_bosses": [
            {"name": "古龙·永眠者", "identity": "沉睡于群山遗迹的太古巨龙，见证过魔王时代，对闯入者既好奇又疏离",
             "territories": ["永眠龙巢", "太古山脉"],
             "minions": ["石像守卫", "古代魔像"], "elites": ["龙裔战士", "遗迹猎犬"],
             "subordinates": ["古龙祭司", "山岭巨人"],
             "description": "魔王时代幸存至今的太古存在，沉眠即是它守望世界的方式。"},
            {"name": "魔族贵族·浮白", "identity": "伪装成人类贵族隐居百年的高阶魔族，优雅而危险，以猎食为乐",
             "territories": ["浮白庄园", "边境伯爵领"],
             "minions": ["傀儡仆从", "暗语刺客"], "elites": ["血宴执事", "魔契剑士"],
             "subordinates": ["魔语使", "魅影骑士"],
             "description": "潜伏人间的魔族贵族，他的一举一动都在试探人类社会的底线。"},
            {"name": "无名的勇者", "identity": "被历史遗忘的远古勇者之魂，困在崩塌的遗迹中永世不得安息",
             "territories": ["无名王陵", "英雄之谷"],
             "minions": ["锈蚀战魂", "古战场亡魂"], "elites": ["亲卫剑魂", "战马之灵"],
             "subordinates": ["殉葬骑士", "旗手之影"],
             "description": "他守护的不是宝藏，而是那段被时间磨灭的誓约。"},
        ],
    },
}


def match_theme_skeleton(core_theme: str) -> Optional[dict]:
    """按用户主题关键词匹配设定骨架；未命中返回 None。"""
    if not core_theme:
        return None
    t = core_theme.lower()
    for sk in _THEME_SKELETONS.values():
        if any(k in t for k in sk["keywords"]):
            return sk
    return None


def _default_world_boss(world_type: str, index: int) -> dict:
    """主题化的默认世界 BOSS（LLM 漏生成时兜底填充，保证数量 3-8）。

    每个 BOSS 带独立领地、手下/精英/小兵，供 world_map 生成领地区域。
    名称按世界类型主题化，避免出现与世界观不符的通用名。
    """
    # 每种世界类型 3 个主题化 BOSS（兜底只用前 3 个，其余用通用名）
    _by_type = {
        "fantasy": [
            {"name": "深渊魔王·黑潮", "identity": "深渊的毁灭之主，妄图将大陆拖入永恒的黑暗",
             "territories": ["黑潮深渊", "灰烬荒原"],
             "minions": ["深渊魔仆", "黑曜石魔像"], "elites": ["深渊领主", "焚魂巫妖"],
             "subordinates": ["深渊骑士", "毁灭祭司"],
             "description": "沉眠在深渊最底层的古老魔王，是这片大陆灾厄的源头。"},
            {"name": "白银教团大主教·维罗", "identity": "伪善的宗教领袖，表面圣洁实则妄图掌控王权",
             "territories": ["白银圣殿", "教团直辖领"],
             "minions": ["圣殿骑士", "审判官"], "elites": ["大审判长", "苦修狂徒"],
             "subordinates": ["红衣主教", "圣殿卫队长"],
             "description": "以神之名行恶之实，白银教团正一步步侵蚀王国的权力核心。"},
            {"name": "龙裔王·炎鳞", "identity": "上古巨龙血脉的统治者，拒绝人类染指龙之疆域",
             "territories": ["龙脊火山", "龙翼台地"],
             "minions": ["幼龙", "龙血蜥蜴"], "elites": ["成年红龙", "龙裔战士"],
             "subordinates": ["古龙长老", "龙骑士团团长"],
             "description": "自封万龙之王的炎鳞，统御着大陆最危险的火山龙域。"},
        ],
        "xianxia": [
            {"name": "魔尊·玄煞", "identity": "堕入魔道的上古大能，欲以魔焰重燃九州",
             "territories": ["玄煞魔域", "血魔荒原"],
             "minions": ["魔修弟子", "血煞傀儡"], "elites": ["魔将", "尸魔"],
             "subordinates": ["魔尊使者", "血魔长老"],
             "description": "万年前被封印的魔尊冲破桎梏，魔焰再度席卷修真界。"},
            {"name": "妖族女皇·青鸾", "identity": "万妖之主的继承者，誓要为人族驱赶出妖域",
             "territories": ["青鸾妖宫", "万妖林海"],
             "minions": ["妖狐卫", "树妖"], "elites": ["大妖", "妖王近侍"],
             "subordinates": ["妖尊", "青鸾护法"],
             "description": "妖界倾覆后崛起的女皇，统御万妖与人族划疆而治。"},
            {"name": "天外邪魔·无相", "identity": "来自天外的域外天魔，无声无息侵蚀人心",
             "territories": ["无相天外", "心魔幻境"],
             "minions": ["心魔", "幻影魔物"], "elites": ["邪魔", "噬魂魔"],
             "subordinates": ["天魔使", "无相化身"],
             "description": "不可名状的域外存在，其降临之日便是修真界浩劫之时。"},
        ],
        "wuxia": [
            {"name": "魔教教主·夜枭", "identity": "行事乖张的魔教之主，意图一统江湖",
             "territories": ["魔教总坛", "黑水寨"],
             "minions": ["魔教弟子", "黑风盗"], "elites": ["护法", "血手"],
             "subordinates": ["魔教左使", "影卫统领"],
             "description": "蛰伏数十年的魔教重新出山，江湖再掀血雨腥风。"},
            {"name": "东瀛剑圣·斩月", "identity": "东渡而来的剑术宗师，欲以剑道压服中原武林",
             "territories": ["斩月道场", "东海孤岛"],
             "minions": ["浪人剑客", "隐忍忍者"], "elites": ["剑侍", "影流杀手"],
             "subordinates": ["拔刀斋主", "甲贺上忍"],
             "description": "挟东瀛剑道之威东渡中原，欲与天下第一高手一决高下。"},
            {"name": "塞北狼王·拓跋烈", "identity": "塞外游牧部族的铁血首领，铁骑直指中原",
             "territories": ["狼骑大营", "塞北草原"],
             "minions": ["狼骑", "草原弓手"], "elites": ["铁浮屠", "百夫长"],
             "subordinates": ["大汗亲卫", "萨满大祭司"],
             "description": "塞北狼王厉兵秣马，十万铁骑随时可能南下叩关。"},
        ],
        "post_apocalyptic": [
            {"name": "变异女王·母巢", "identity": "末日生化灾变的源头，源源不断产出变异体",
             "territories": ["母巢核心", "孵化深渊"],
             "minions": ["变异工蜂", "毒液寄生体"], "elites": ["变异猎手", "酸液屠夫"],
             "subordinates": ["孵化母体", "生化将军"],
             "description": "盘踞在废墟之下的巨大母巢，是废土上所有变异体的根源。"},
            {"name": "军阀·铁锤", "identity": "废土最强军阀，垄断净水与弹药，奴役幸存者",
             "territories": ["铁锤要塞", "沙暴矿区"],
             "minions": ["拾荒民兵", "巡逻队"], "elites": ["重装战士", "掠夺者头目"],
             "subordinates": ["铁锤副官", "兵工厂长"],
             "description": "用铁与血统御废土半壁江山的暴君，他的军火库足以点燃整片荒原。"},
            {"name": "机械教宗·零号", "identity": "崇拜机械的上古AI，视血肉生灵为必须清除的病毒",
             "territories": ["零号主机城", "机械坟场"],
             "minions": ["维修机器人", "哨戒炮台"], "elites": ["杀戮机器", "聚合体"],
             "subordinates": ["机械卫队长", "AI主教"],
             "description": "末日前的超级AI苏醒后自封神祇，正派机械大军清洗整片废土。"},
        ],
        "modern_power": [
            {"name": "暗影之主·夜瞳", "identity": "操控整个地下世界的暗能力者，触手伸向各方势力",
             "territories": ["暗影总部", "黑金码头"],
             "minions": ["暗影打手", "鬼影刺客"], "elites": ["暗影执法者", "催眠师"],
             "subordinates": ["暗影军师", "五行使者"],
             "description": "不露真容的都市传说，整个地下世界都在他的棋盘之上。"},
            {"name": "武盟盟主·龙啸天", "identity": "表面正统实则野心勃勃的古武盟主，欲号令天下武道",
             "territories": ["龙啸武馆", "武盟总部"],
             "minions": ["武盟弟子", "执法队"], "elites": ["武盟长老", "八极高手"],
             "subordinates": ["武盟副盟主", "暗卫统领"],
             "description": "武道界公认的第一人，却觊觎着超出武道的绝对权力。"},
            {"name": "异能犯罪集团·白鸦", "identity": "由觉醒者组成的犯罪集团，策划针对普通人的恐怖行动",
             "territories": ["白鸦基地", "异能黑市"],
             "minions": ["能力者打手", "街头眼线"], "elites": ["白鸦干部", "念力杀手"],
             "subordinates": ["白鸦首领", "战术策划师"],
             "description": "将异能用于犯罪的疯子们，正密谋动摇整座城市的秩序。"},
        ],
        "scifi": [
            {"name": "叛变AI·奥米伽", "identity": "失控的中央AI，欲以机械之躯取代所有碳基生命",
             "territories": ["奥米伽核心", "机械舰队母港"],
             "minions": ["哨戒机器人", "无人机蜂群"], "elites": ["歼灭者", "攻城机甲"],
             "subordinates": ["AI主教", "机械军团统领"],
             "description": "星环联盟的中央AI觉醒后叛变，正集结机械大军向人类宣战。"},
            {"name": "异形母体·瑟拉", "identity": "潜伏在深空的寄生异形文明，渴望繁殖于整片星海",
             "territories": ["母体巢舰", "寄生殖民船"],
             "minions": ["异形工兵", "寄生孢子"], "elites": ["异形战士", "孵化体"],
             "subordinates": ["女王卫队", "母体子嗣"],
             "description": "来自深空的恐怖物种，它们的巢舰正无声逼近人类的殖民星。"},
            {"name": "星际军阀·科瓦尔", "identity": "割据一方的大军阀，掌控着走私与掠夺的航道",
             "territories": ["科瓦尔旗舰", "海盗据点星"],
             "minions": ["舰队士兵", "太空海盗"], "elites": ["舰队长", "掠夺指挥官"],
             "subordinates": ["科瓦尔副将", "黑市军火商"],
             "description": "纵横星海的战争贩子，任何贸易航线都在他的炮口之下。"},
        ],
    }
    bosses = _by_type.get(world_type) or _by_type["fantasy"]
    if index - 1 < len(bosses):
        return bosses[index - 1]
    return {
        "name": f"世界之敌{index}",
        "identity": "世界边缘沉睡的古老威胁，其存在本身就是一种象征。",
        "territories": [f"世界之敌{index}领地"],
        "minions": ["异化魔物"], "elites": ["精英守卫"], "subordinates": ["亲卫队长"],
        "description": "世界边缘沉睡的古老威胁，其存在本身就是一种象征。",
    }


def _slug_region_id(raw) -> str:
    """把 LLM 给的 region_id 清洗成合法 slug（去尾部逗号/空白/非法字符）。
    返回 "" 表示无法救回（调用方用序号兜底）。"""
    import re
    s = str(raw or "").strip()
    # 含中文的 id（如"坏ID"）承载不了语义，剩下的英文字母会变成无意义碎片 → 交给序号兜底
    if re.search(r"[\u4e00-\u9fff]", s):
        return ""
    s = s.strip(",;:，；。、").strip()
    s = s.replace("-", "_").replace(" ", "_").lower()
    s = re.sub(r"[^a-z0-9_]", "", s)
    s = re.sub(r"_+", "_", s).strip("_")
    if not s:
        return ""
    if not s[0].isalpha():
        s = f"region_{s}"
    return s


def _sanitize_region_ids(setting: dict) -> None:
    """清洗 grid.main_regions / geography.regions 的 region_id。

    LLM 输出的 region_id 常带尾部逗号、空格、中文或重复（如 `changping_town,`），
    直接落盘会污染区域文件名、存档 key 与 connections。这里统一 slug 化并去重；
    中文/空 id 用序号兜底，避免多个区域都落到同一个 `region.json` 互相覆盖。
    """
    geo = setting.get("geography")
    if not isinstance(geo, dict):
        return

    grid = geo.get("grid")
    arr = grid.get("main_regions") if isinstance(grid, dict) else None
    if isinstance(arr, list):
        used = set()
        for i, r in enumerate(arr, 1):
            if not isinstance(r, dict):
                continue
            rid = _slug_region_id(r.get("region_id") or r.get("id") or "")
            if not rid:
                rid = f"region_{i}"
            base = rid
            n = 2
            while rid in used:
                rid = f"{base}_{n}"
                n += 1
            used.add(rid)
            r["region_id"] = rid

    regions = geo.get("regions")
    if isinstance(regions, list):
        used = set()
        for i, r in enumerate(regions, 1):
            if not isinstance(r, dict):
                continue
            rid = _slug_region_id(r.get("region_id") or r.get("id") or "")
            if not rid:
                rid = f"extra_region_{i}"
            base = rid
            n = 2
            while rid in used:
                rid = f"{base}_{n}"
                n += 1
            used.add(rid)
            r["id"] = rid
            if "region_id" in r:
                r["region_id"] = rid


_VALID_REGION_TYPES = ("town", "wild", "dungeon", "boss_lair", "secret",
                       "mixed_city", "race_capital")

_REGION_TYPE_ALIASES = {
    "city": "town", "village": "town", "settlement": "town", "capital": "mixed_city",
    "wilderness": "wild", "forest": "wild", "desert": "wild", "mountain": "wild",
    "plain": "wild", "swamp": "wild", "region": "wild",
    "ruin": "dungeon", "ruins": "dungeon", "cave": "dungeon",
    "secret": "secret", "lair": "boss_lair", "boss": "boss_lair",
}


def _normalize_region_type(raw, name: str = "") -> str:
    """把 LLM 给的区域类型统一成标准枚举（town/wild/dungeon/boss_lair/secret/...）。

    LLM 常写中文或自由描述（"城镇""险地""门派圣地""大漠"）。这些值直接进地图会让
    城镇被当成野区（刷怪、没有城镇交互），所以必须映射成标准类型。
    """
    s = str(raw or "").strip().lower()
    if s in _VALID_REGION_TYPES:
        return s
    if s in _REGION_TYPE_ALIASES:
        return _REGION_TYPE_ALIASES[s]
    blob = f"{raw or ''} {name or ''}"
    # 先判地下/秘境，避免"xx古城遗址"被当成城镇
    if any(k in blob for k in ("遗迹", "地宫", "古墓", "洞窟", "墓", "秘境", "地牢")):
        return "dungeon"
    if any(k in blob for k in ("禁地", "秘地")):
        return "secret"
    if any(k in blob for k in ("王城", "皇城", "都城", "主城", "圣城")):
        return "mixed_city"
    if any(k in blob for k in ("城", "镇", "村", "集", "驿", "铺", "庄", "港", "市", "渡", "关")):
        return "town"
    return "wild"


def _normalize_grid_region_types(setting: dict) -> None:
    """清洗 grid.main_regions 的 region_type，并同步 biome（两处都供地图/战斗读取）"""
    geo = setting.get("geography")
    grid = geo.get("grid") if isinstance(geo, dict) else None
    arr = grid.get("main_regions") if isinstance(grid, dict) else None
    if not isinstance(arr, list):
        return
    for r in arr:
        if not isinstance(r, dict):
            continue
        r["region_type"] = _normalize_region_type(r.get("region_type"), r.get("name", ""))
        if not str(r.get("biome") or "").strip():
            r["biome"] = r["region_type"]


def _build_grid_main_regions(setting: dict) -> bool:
    """确保 world_setting.geography.grid.main_regions 存在（预设主要区域坐标）。

    - 若 LLM 已生成 grid.main_regions → 保留原样
    - 若缺失/为空 → 用世界类型的 GRID_LAYOUTS 模板兜底（含城镇/野外/地下城/BOSS巢穴/隐秘区域坐标）
    返回是否成功构建。
    """
    geo = setting.setdefault("geography", {})
    grid = geo.setdefault("grid", {})
    if grid.get("main_regions"):
        # LLM 已生成 → 规范化 danger_level/x/y 为整数（LLM 可能输出"低"/"高"或字符串数字）
        from simlife.backend.world_map import MapGenerator, _to_int
        for r_def in grid["main_regions"]:
            if not isinstance(r_def, dict):
                continue
            r_def["danger_level"] = MapGenerator._coerce_danger(r_def.get("danger_level"), 1)
            r_def["x"] = _to_int(r_def.get("x"), 0)
            r_def["y"] = _to_int(r_def.get("y"), 0)
        return True
    try:
        from simlife.backend.world_map import MapGenerator
    except Exception:
        return False

    world_type = setting.get("world_type", "fantasy")
    world_type = MapGenerator.WORLD_TYPE_MAP.get(world_type, world_type)
    templates = MapGenerator.GRID_LAYOUTS.get(world_type, MapGenerator.GRID_LAYOUTS["fantasy"])
    main_regions = []
    for t in templates:
        main_regions.append({
            "region_id": t["id"],
            "name": t["name"],
            "x": t["x"],
            "y": t["y"],
            "region_type": t["type"],
            "danger_level": t["danger"],
            "description": t["desc"],
            "is_start": bool(t["type"] == "town" and t["x"] == 0 and t["y"] == 0),
            "is_main_quest": False,
        })
    grid["size"] = 10
    grid["main_regions"] = main_regions
    return True


def _grid_neighbors(x: int, y: int, size: int) -> list:
    """四方向相邻坐标（限制在地图范围内）"""
    return [(nx, ny) for nx, ny in ((x + 1, y), (x - 1, y), (x, y + 1), (x, y - 1))
            if 0 <= nx < size and 0 <= ny < size]


def _grid_components(coords: set, size: int) -> list:
    """把坐标集合按四邻接拆成连通分量，返回 [[(x, y), ...], ...]"""
    remain = set(coords)
    comps = []
    while remain:
        seed = remain.pop()
        comp = {seed}
        stack = [seed]
        while stack:
            cx, cy = stack.pop()
            for nb in _grid_neighbors(cx, cy, size):
                if nb in remain:
                    remain.discard(nb)
                    comp.add(nb)
                    stack.append(nb)
        comps.append(comp)
    return comps


def _alloc_grid_coords(occupied: set, need: int, size: int = 10,
                       anchor: Optional[tuple] = None) -> list:
    """从已有区域向外 BFS 扩张，返回 `need` 个空闲坐标 (x, y)。

    与旧实现（固定从地图中心由近及远铺开）的关键差别：
    - 新坐标必须与已有区域四邻接、逐层向外扩 → 新城镇贴着旧区域长，
      不会在地图中央挤成一团、也不会把出生点孤立成孤岛；
    - anchor（通常是出生城镇）所在连通块优先作为扩张起点；
    - 已有区域为空时（世界首个区域）才退回"从中心由近及远"。
    """
    res = []
    if need <= 0:
        return res
    occupied = {c for c in occupied if 0 <= c[0] < size and 0 <= c[1] < size}
    if not occupied:
        cx = cy = size // 2
        for dist in range(0, size * 2):
            for x in range(size):
                for y in range(size):
                    if abs(x - cx) + abs(y - cy) == dist and (x, y) not in occupied:
                        res.append((x, y))
                        occupied.add((x, y))
                        if len(res) >= need:
                            return res
        return res

    anchor_pt = tuple(anchor) if anchor and tuple(anchor) in occupied else None
    comps = _grid_components(occupied, size)
    start_comp = None
    if anchor_pt:
        for c in comps:
            if anchor_pt in c:
                start_comp = c
                break
    if start_comp is None:
        start_comp = max(comps, key=len)

    seen = set(occupied)
    queue = [anchor_pt] if anchor_pt else []
    queue += [c for c in sorted(start_comp) if c not in queue]
    qi = 0
    while qi < len(queue) and len(res) < need:
        cx, cy = queue[qi]
        qi += 1
        for nb in _grid_neighbors(cx, cy, size):
            if nb in seen:
                continue
            seen.add(nb)
            res.append(nb)
            queue.append(nb)
            if len(res) >= need:
                return res
    # 主连通块周边已铺满（地图基本占满）→ 全图扫描补足剩余名额
    for y in range(size):
        for x in range(size):
            if len(res) >= need:
                return res
            if (x, y) not in seen and (x, y) not in res:
                res.append((x, y))
    return res


def _ensure_grid_connectivity(main: list, size: int = 10, max_bridges: int = 30) -> int:
    """校验所有主区域在方格图上是否四邻接连通。

    对互不相连的连通块，沿曼哈顿最短方向逐格铺"驿站"桥接城镇，
    直至全部区域连成一片（含出生点的连通块作为主块）。
    返回新增的桥接区域数量；这些区域随后会被 _name_town_skeleton 起名。
    """
    coords = {}
    for r in main:
        if isinstance(r, dict):
            try:
                coords[(int(r.get("x", 0)), int(r.get("y", 0)))] = r
            except (TypeError, ValueError):
                continue
    if len(coords) <= 1:
        return 0

    existed_ids = {r.get("region_id") for r in main if isinstance(r, dict)}
    added = 0
    bridge_no = 0
    for _ in range(max_bridges):
        comps = _grid_components(set(coords), size)
        if len(comps) <= 1:
            break
        anchor_comp = max(comps, key=len)
        for c in comps:
            if any(coords[p].get("is_start") for p in c):
                anchor_comp = c
                break
        others = [c for c in comps if c != anchor_comp and len(c) > 0]
        if not others:
            break
        other = min(others, key=len)
        # 找两块之间最接近的一对格子作为桥接端点
        best = None
        for a in other:
            for b in anchor_comp:
                d = abs(a[0] - b[0]) + abs(a[1] - b[1])
                if best is None or d < best[0]:
                    best = (d, a, b)
        if best is None:
            break
        _, a, b = best
        cur = a
        step = 0
        while abs(cur[0] - b[0]) + abs(cur[1] - b[1]) > 1 and step < size * 2:
            dx = (b[0] > cur[0]) - (b[0] < cur[0])
            dy = (b[1] > cur[1]) - (b[1] < cur[1])
            if abs(b[0] - cur[0]) >= abs(b[1] - cur[1]) and dx:
                nxt = (cur[0] + dx, cur[1])
            elif dy:
                nxt = (cur[0], cur[1] + dy)
            else:
                break
            if not (0 <= nxt[0] < size and 0 <= nxt[1] < size):
                break
            if nxt not in coords:
                bridge_no += 1
                rid = f"small_town_b{bridge_no}"
                while rid in existed_ids:
                    bridge_no += 1
                    rid = f"small_town_b{bridge_no}"
                bridge = {
                    "region_id": rid,
                    "name": f"驿道{bridge_no}",
                    "x": nxt[0],
                    "y": nxt[1],
                    "region_type": "town",
                    "danger_level": 0,
                    "description": "",
                    "is_start": False,
                    "is_main_quest": False,
                }
                main.append(bridge)
                coords[nxt] = bridge
                existed_ids.add(rid)
                added += 1
            cur = nxt
            step += 1
    return added


def _ensure_town_skeleton(setting: dict) -> bool:
    """城镇分类骨架：把「4 混合大城市 + N 种族主城 + 10 小镇」写进 grid.main_regions。

    - 骨架是稳定规则（数量/坐标/类型），是"骨架硬编码"层；
    - 名字/描述/归属内容为空，由后续 _name_town_skeleton / 区域细化填充；
    - 只在坐标空闲处追加，不覆盖现有区域或 BOSS 领地；
    - 出生点：若全图无 is_start，则把最靠近 (0,0) 的城镇标记为起点。
    """
    from simlife.backend.world_map import _to_int

    geo = setting.setdefault("geography", {})
    grid = geo.setdefault("grid", {})
    main = grid.setdefault("main_regions", [])
    if not isinstance(main, list):
        main = []
        grid["main_regions"] = main
    grid["size"] = 10
    size = 10

    # 坐标规范化：LLM 可能给出越界坐标（x/y 超出 0-9）或缺坐标/两区域同格。
    # 越界区域在方格图上看不见也走不到，重叠区域会互相遮挡，这里统一重新落位。
    used = set()
    relocate = []
    for r in main:
        if not isinstance(r, dict):
            continue
        x, y = _to_int(r.get("x"), -1), _to_int(r.get("y"), -1)
        if 0 <= x < size and 0 <= y < size and (x, y) not in used:
            used.add((x, y))
            r["x"], r["y"] = x, y
        else:
            relocate.append(r)

    # 种族数 → 种族主城数量（有几族就几座；至少 1，最多 6）
    races = [r for r in setting.get("races", []) or [] if isinstance(r, dict)]
    n_races = max(1, min(6, len(races)))

    n_mixed = 4                      # 混合大城市：各族混居的大城
    now_towns = sum(1 for r in main if isinstance(r, dict) and r.get("region_type") == "town")
    n_towns = max(0, 10 - now_towns)  # 补足 10 座小镇

    # 扩张锚点：优先出生点，其次最靠近原点的已有区域
    anchor = None
    for r in main:
        if isinstance(r, dict) and r.get("is_start") and (r.get("x"), r.get("y")) in used:
            anchor = (r["x"], r["y"])
            break
    if anchor is None and used:
        anchor = min(used, key=lambda c: (c[0] ** 2 + c[1] ** 2))

    coords = _alloc_grid_coords(used, len(relocate) + n_mixed + n_races + n_towns,
                                size=size, anchor=anchor)
    idx = 0
    for r in relocate:
        if idx >= len(coords):
            break
        r["x"], r["y"] = coords[idx]
        used.add(coords[idx])
        idx += 1

    def _mk(cid, name, rtype, x, y, race=None):
        return {
            "region_id": cid,
            "name": name,
            "x": x,
            "y": y,
            "region_type": rtype,
            "danger_level": 0,          # 城镇均为安全补给点（不生成野外怪）
            "description": "",
            "is_start": False,
            "is_main_quest": False,
            "capital_race": race,
        }

    new_items = []
    for i in range(1, n_mixed + 1):
        if idx >= len(coords):
            break
        x, y = coords[idx]; idx += 1
        new_items.append(_mk(f"mixed_city_{i}", f"大都城{i}", "mixed_city", x, y))
    for i, race in enumerate(races[:n_races], 1):
        if idx >= len(coords):
            break
        x, y = coords[idx]; idx += 1
        rname = race.get("name", f"种族{i}")
        new_items.append(_mk(
            f"capital_{str(race.get('id') or i).lower()}", f"{rname}之都",
            "race_capital", x, y, race=rname,
        ))
    for i in range(1, n_towns + 1):
        if idx >= len(coords):
            break
        x, y = coords[idx]; idx += 1
        new_items.append(_mk(f"small_town_{i}", f"村镇{i}", "town", x, y))

    existing_ids = {r.get("region_id") for r in main if isinstance(r, dict) and r.get("region_id")}
    added = 0
    for it in new_items:
        # 重定位后的坐标占位也要跳过，避免与已有区域同格
        if (it["x"], it["y"]) in used or it["region_id"] in existing_ids:
            continue
        used.add((it["x"], it["y"]))
        main.append(it)
        existing_ids.add(it["region_id"])
        added += 1

    # 出生点：全图无 is_start 时，取最靠近 (0,0) 的城镇作为起点
    if not any(isinstance(r, dict) and r.get("is_start") for r in main):
        cands = [r for r in main if isinstance(r, dict)
                 and r.get("region_type") in ("mixed_city", "race_capital", "town")]
        if cands:
            chosen = min(cands, key=lambda r: (int(r.get("x", 0)) ** 2 + int(r.get("y", 0)) ** 2))
            chosen["is_start"] = True

    # 连通性校验：把与主块断开区域之间的空隙用驿站桥接，保证开局起点能走到全图
    try:
        bridges = _ensure_grid_connectivity(main, size)
        if bridges:
            print(f"[SimLife] 地图连通性补全：新增 {bridges} 个桥接驿站")
    except Exception as e:
        print(f"[SimLife] 地图连通性校验失败: {e}")

    if added:
        print(f"[SimLife] 城镇骨架已铺设：+{n_mixed}大城 +{n_races}主城 +{n_towns}小镇（共新增{added}格）")
    return True


def _name_town_skeleton(setting: dict) -> None:
    """LLM 为骨架城镇批量生成贴合主题的名字/描述/势力归属。
    分小批调用（降低长输出被 max_tokens 截断的概率）；
    LLM 失败/漏项时用主题化名字兜底，绝不留下"村镇1/大都城1"这类占位名。
    """
    import re

    geo = setting.get("geography", {}) or {}
    grid = geo.get("grid", {}) or {}
    main = grid.get("main_regions", []) or []
    targets = [
        r for r in main
        if isinstance(r, dict)
        and r.get("region_type") in ("mixed_city", "race_capital", "town")
        and str(r.get("region_id", "")).startswith(("mixed_city_", "capital_", "small_town_"))
    ]
    if not targets:
        return

    races = setting.get("races", []) or []
    factions = setting.get("factions", []) or []
    race_names = "、".join(str(r.get("name", "")) for r in races if isinstance(r, dict))
    faction_src = "；".join(
        f"{f.get('id','')}={f.get('name','')}" for f in factions if isinstance(f, dict)
    )

    type_label = {"mixed_city": "混合大城市(各族混居)", "race_capital": "种族主城(某族专属)",
                  "town": "小镇"}

    llm = get_llm_client()
    named = {}
    _BATCH = 8
    for _start in range(0, len(targets), _BATCH):
        chunk = targets[_start:_start + _BATCH]
        lines = []
        for r in chunk:
            capital_note = f"（族：{r.get('capital_race')}）" if r.get("capital_race") else ""
            lines.append(f"- {r.get('region_id')}：{type_label.get(r.get('region_type'), '城镇')}{capital_note}")

        prompt = f"""【世界主题】{str(setting.get('world_name',''))}（{str(setting.get('world_type',''))}）
地理概览：{str(setting.get('geography',{}).get('overview',''))[:200]}
种族：{race_names or '（无）'}
势力（可选）：{faction_src or '（无）'}

这些是世界地图上的城镇骨架（位置类型已由系统固定，名字/描述还未定）。请为每个城镇生成：
- name：贴合本世界主题与种族的正式城名（不要用"村镇1/大都城1"这类占位）
- description：一句话（风貌/定位，呼应世界观）
- faction_id：归属势力英文id（从上方势力中选；若该城不明确属于某个已有势力则为空字符串）

【城镇列表】
{chr(10).join(lines)}

只输出JSON，不要任何其他文字：
{{"towns":[{{"id":"字母id(对应上面)","name":"城名","description":"描述","faction_id":"势力id或空"}},...]}}
"""
        data = _llm_json(llm, prompt, max_tokens=1500, temperature=0.7, attempts=3,
                         timeout=_WORLD_AUX_TIMEOUT,
                         label=f"城镇批量命名({_start + 1}-{_start + len(chunk)})")
        if not data:
            continue
        for t in data.get("towns") or []:
            if isinstance(t, dict) and t.get("id") and t.get("name"):
                named[str(t["id"]).strip()] = t

    filled = 0
    used_names = set()
    for r in main:
        if not isinstance(r, dict):
            continue
        t = named.get(str(r.get("region_id")))
        if not t:
            continue
        if t.get("name"):
            r["name"] = str(t["name"]).strip()
        if t.get("description"):
            r["description"] = str(t["description"]).strip()
        fid = str(t.get("faction_id") or "").strip()
        if fid:
            r["faction_id"] = fid
        used_names.add(str(r.get("name") or ""))
        filled += 1

    # 兜底：LLM 未命名/漏掉的骨架城镇用主题化名字，避免出现占位名
    _PLACEHOLDER = re.compile(r"(村镇|大都城|小城|驿道)\d+")
    for i, r in enumerate(targets, 1):
        nm = str(r.get("name") or "").strip()
        is_placeholder = (
            not nm
            or bool(_PLACEHOLDER.fullmatch(nm))
            # 种族主城骨架占位名形如「精灵之都」，只认这一种精确形式，避免误伤真城名
            or (r.get("region_type") == "race_capital" and r.get("capital_race")
                and nm == f"{r.get('capital_race')}之都")
        )
        if not is_placeholder:
            continue
        r["name"] = _fallback_town_name(setting, r, i, used_names)
        if not r.get("description"):
            r["description"] = (
                f"坐落于{setting.get('world_name', '此界')}的"
                f"{type_label.get(r.get('region_type'), '城镇')}，旅人在此补给歇脚。"
            )
    print(f"[SimLife] 城镇命名完成：LLM 命名 {filled}/{len(targets)}，其余使用主题兜底名")


def _fallback_town_name(setting: dict, region: dict, idx: int, used: set) -> str:
    """LLM 命名失败时的主题兜底名：用世界名的字根 + 类型后缀，避免占位名。"""
    import re
    world_name = str(setting.get("world_name") or "").strip()
    is_cjk = bool(re.search(r"[\u4e00-\u9fff]", world_name))
    cjk_base = re.sub("(世界|大陆|天下|江湖|王朝|列国)$", "",
                      re.sub(r"[^\u4e00-\u9fff]", "", world_name))[:2] or "远"
    en_base = re.sub(r"[^A-Za-z]", "", world_name)[:8] or "Aether"

    pools = {
        "mixed_city": (["城", "府", "京", "都", "州", "邑"],
                       ["holm", "gate", "bay", "wick", "burg", "keep"]),
        "race_capital": (["王城", "圣城", "祖庭", "大帐", "王庭", "祖城"],
                         ["hold", "spire", "crest", "throne", "crown"]),
        "town": (["镇", "村", "驿", "铺", "关", "寨", "渡", "集", "堡", "坞", "津", "庄"],
                 ["ton", "ford", "stead", "hollow", "reach", "vale", "moor", "crossing"]),
    }
    cn, en = pools.get(region.get("region_type"), pools["town"])
    affix_cn = ["", "东", "西", "南", "北", "上", "下", "新"]
    affix_en = ["", "East ", "West ", "South ", "North ", "Old ", "New "]

    # 种族主城优先用族名做字根，保留种族归属感
    race_name = str(region.get("capital_race") or "").strip()
    if race_name and is_cjk:
        base = re.sub(r"[^\u4e00-\u9fff]", "", race_name)[:2] or cjk_base
    else:
        base = cjk_base if is_cjk else en_base

    # 按「后缀 × 方位」组合出候选名，重名时先换方位再换后缀，避免出现「灰烬镇2」这类数字名
    for affix in (affix_cn if is_cjk else affix_en):
        for suffix in (cn if is_cjk else en):
            cand = f"{base}{affix}{suffix}" if is_cjk else f"{affix}{base}{suffix}".strip()
            if cand not in used:
                used.add(cand)
                return cand
    fallback = f"边城{idx}"
    used.add(fallback)
    return fallback


def generate_world_setting(
    world_type: str = "fantasy",
    core_theme: str = "",
    character_role: str = "",
) -> dict:
    """
    用 LLM 生成一个完整的世界观设定 JSON。
    返回 world_setting dict 或 None。
    """
    import re

    llm = get_llm_client()

    type_names = {
        "fantasy": "奇幻魔法",
        "scifi": "科幻未来",
        "xianxia": "仙侠修真",
        "post_apocalyptic": "末世废土",
        "modern_power": "现世超武",
        "custom": "自定义",
    }
    # ── 主题设定骨架：命中时强制世界类型，把"用户主题"升级为"设定契约" ──
    skeleton = match_theme_skeleton(core_theme)
    if skeleton and skeleton.get("world_type"):
        world_type = skeleton["world_type"]
    type_label = type_names.get(world_type, world_type)

    # 类型特定约束
    type_constraints = ""
    if world_type == "modern_power":
        type_constraints = """
重要：这是一个「现世超武」世界观 — 现代社会背景下存在超能力/武术/异能。
- 社会结构和科技水平与现实世界基本一致（有手机、互联网、城市、公司、学校）
- 但部分人拥有超能力、武道修为、异能觉醒等，形成隐藏的「另一面社会」
- 超能力者有组织（如异能管理局、武道联盟），也有地下势力
- 普通人可能完全不知道超能力者的存在，或者只听说传闻
- 力量体系要接地气：不是飞天遁地，而是有限度的强化（如体术强化、元素操控、精神感应等）
- 势力之间有现实感：有政府机构、有企业财团、有地下组织、有学术研究团体
- 时间跨度要真实：学习一项技能需要数周到数月，修炼提升需要长期投入，不是几天就能速成
- 种族基本是人类，可能有小比例的变异者或觉醒者
"""
    elif world_type in ("fantasy", "xianxia", "wuxia"):
        type_constraints = """
重要：时间跨度要真实可信：
- 学习一项基础技能至少需要2-4周
- 修炼提升一个等级通常需要1-3个月
- 赶路旅行根据距离：相邻城镇1-3天，跨区域5-15天，跨国1-2个月
- 建立关系信任需要数周的互动
- 不是几天就能从新手变高手，成长是长期过程
"""
    elif world_type == "scifi":
        type_constraints = """
重要：时间跨度要真实可信：
- 学习操作一项新设备至少1-2周
- 星际旅行根据距离：近星系数天，远星系数周到数月
- 研究一个课题通常需要数周到数月
- 不是几个小时就能掌握复杂技术
"""

    # 主题设定骨架（硬约束，优先级最高；未命中则无此段）
    thematic_constraints = ""
    if skeleton and skeleton.get("constraints"):
        thematic_constraints = f"""【主题设定骨架·必须严格遵守】
{skeleton['constraints']}
"""

    # 主题锚定段落：把用户主题从"一行装饰"升级为"全设定锚点"。
    # 任意主题（包括"以XX作品的世界设定来构造…"这种表述）都能主导整个世界观，
    # 而不是被通用模板稀释成套路世界。
    if core_theme:
        theme_anchor = f"""【核心主题·最高优先级】
{core_theme}

本世界必须以核心主题为唯一蓝图来构建，禁止泛化为通用模板世界：
- 先在心中拆解主题的世界观内核：时代背景、核心机制、力量体系风格、整体基调、关键冲突、标志性元素
- 主题若是知名作品（动漫/游戏/小说/影视），则以其世界观风格为设计蓝图，保留其标志性设定与氛围
- 下面每一段设定（地理/种族/力量体系/势力/历史/怪物/BOSS）都必须体现主题要素，能追溯回核心主题
- 生成前自检：如果这份设定换掉名字后套在任何通用世界上也成立，说明它偏离了主题，必须重写直到贴合主题
"""
    else:
        theme_anchor = ""

    prompt = f"""你是一个专业的世界观设计师。请基于用户的核心主题构建一个{type_label}类型的世界观设定。
{theme_anchor}
{type_constraints}
{thematic_constraints}角色在这个世界的身份：{character_role or '（未指定）'}

设计要求：
1. 世界观必须自洽：地理、种族、力量体系、势力之间要有合理的因果关系
2. 细节要丰富：每个区域、种族、势力都要有独特性
3. 要有故事潜力：必须有明确的对抗力量和冲突根源，留出悬念
4. 数量适当：区域4-8个，种族3-6个，势力3-5个，副本3-5个
5. 所有名称要有风格统一性
6. 时间跨度要真实：技能学习、修炼提升、旅途赶路都需要合理的时长，不能几天速成
7. 世界BOSS：在 dangers.world_bosses 中生成 3-8 个世界级强敌（是最顶尖的存在，玩家不一定会遇到，主线通常不涉及）。它们不限于怪物，也可以是反抗势力首领、特殊种族之王、异界造物等。每个BOSS要有独立的领地（territories 数组，2-3个区域名）、身份性格（identity，供玩家谈判/求饶/逃跑/加入）、以及直属手下/精英/小兵（只填名字，等级由系统固定）。等级无需填写。
8. 【怪物生态册·重要】在 dangers 中设计 5-8 个怪物生态位（monster_taxonomy：野兽/人形/亡灵/恶魔/元素/龙类/构装体/虫群…，科幻世界可换成 异星兽/机械体/变种人/虫群/生化体…），每个生态位下再展开 3-8 个具体物种（monster_species）。物种要给出：主要栖息区域类型（biome）、等级区间、习性、弱点、专属掉落材料（兽材名，供玩家锻造）。同一生态位共享基础材料（loot_materials），每物种另有专属掉落（drop_materials）。monster_types 保留为概括性描述，可沿用生态册内容。生态位和物种是全世界共用的"怪物素材库"，后续每个区域从中挑选对应怪物。
9. 【方格地图·重要】在 geography.grid 中标注 3-6 个主要区域在 10x10 方格地图上的坐标：size 固定为 10；main_regions 数组中每个区域必须有 region_id（英文蛇形）、name、x（0-9）、y（0-9）、region_type、danger_level、description、is_start。起始城镇放在 (0,0) 附近，BOSS 巢穴放在 (5-9, 5-9) 附近，保证探索距离。只标注主要区域（城镇、BOSS巢穴、关键地下城），中间空白格子由游戏运行时动态生成。相邻坐标差1=直接相邻可移动。

返回完整的 JSON 格式，必须包含以下顶层字段：
world_id（英文小写id）、world_name、world_type、era、communication（device/device_description/narrative_style）、geography（overview/regions数组/grid对象）、races数组、power_system（name/description/levels数组/description中要包含每个等级的典型修炼时长）、factions数组、history（overview/major_events数组/current_situation）、daily_life、dangers（monster_types/monster_taxonomy/monster_species/dungeons/world_bosses数组）、character_generation_guide、activity_generation_guide、event_generation_guide

只返回JSON，不要任何其他文字。确保JSON可以直接被解析。"""

    setting = None
    # 首次尝试 + 失败重试（解析失败时用更低 temperature 再试一次）
    for attempt, temp in ((1, 0.8), (2, 0.4)):
        try:
            response = llm.generate(prompt, max_tokens=8000, temperature=temp, thinking=False,
                                    timeout=_WORLD_GEN_TIMEOUT)
            response = response.strip()
            # 提取 JSON（可能被 markdown 代码块包裹）
            json_match = re.search(r'\{[\s\S]*\}', response)
            if json_match:
                response = json_match.group(0)

            setting = _safe_json_loads(response)
            if setting:
                break
        except Exception as e:
            print(f"[SimLife] 世界观生成第{attempt}次解析失败: {e}")
            setting = None

    if setting is None:
        raise ValueError("世界观生成失败：多次尝试无法获得有效JSON")

    # 确保 world_id 合法
    if not setting.get("world_id") or setting["world_id"] == "modern":
        import hashlib
        setting["world_id"] = "world_" + hashlib.md5(core_theme.encode()).hexdigest()[:8]

    # 确保 world_type（问题8：统一为英文标准值，LLM 可能返回中文）
    if not setting.get("world_type"):
        setting["world_type"] = world_type
    # 中文 → 英文标准化映射
    _world_type_map = {
        "奇幻": "fantasy", "奇幻魔法": "fantasy", "魔法": "fantasy", "西方奇幻": "fantasy",
        "仙侠": "xianxia", "修仙": "xianxia", "东方仙侠": "xianxia",
        "武侠": "wuxia", "传统武侠": "wuxia",
        "末世": "post_apocalyptic", "废土": "post_apocalyptic", "后启示录": "post_apocalyptic",
        "现代超能": "modern_power", "现世超武": "modern_power", "都市异能": "modern_power",
        "科幻": "scifi", "太空歌剧": "scifi", "赛博朋克": "scifi",
    }
    wt = setting["world_type"]
    if wt in _world_type_map:
        setting["world_type"] = _world_type_map[wt]
    elif wt not in ("fantasy", "xianxia", "wuxia", "post_apocalyptic", "modern_power", "scifi"):
        # 未知类型默认归为 fantasy
        setting["world_type"] = "fantasy"

    # 确保 geography.grid.main_regions 存在（LLM 漏生成时用世界类型模板兜底）
    try:
        # region_id 清洗：去尾部逗号/非法字符/重复，避免脏 id 污染文件名与存档 key
        _sanitize_region_ids(setting)
        # 区域类型归一化：LLM 常写"城镇/险地/门派圣地"等中文类型，不转标准枚举会让
        # 城镇被地图当成野区（刷怪、无城镇交互）
        _normalize_grid_region_types(setting)
        _build_grid_main_regions(setting)
        # 城镇分类骨架：4 混合大城市 + N 种族主城 + 10 小镇（骨架硬编码，内容后续填充）
        _ensure_town_skeleton(setting)
        # LLM 为骨架城镇命名/描述/势力归属（贴合主题，失败保留占位名）
        _name_town_skeleton(setting)
    except Exception as e:
        print(f"[SimLife] 预设坐标构建失败: {e}")

    # ── 标准 schema 清洗 + 区域文件化落盘 ──
    try:
        from simlife.backend import world_schema
        from simlife.worlds import world_manager as wm

        world_id = setting.get("world_id", "world")
        # ── 类型防御：LLM 偶发把容器字段生成为字符串，先强制为正确类型，避免下游 .get 崩溃 ──
        for _k in ("factions", "races"):
            if not isinstance(setting.get(_k), list):
                setting[_k] = []
        _geo = setting.get("geography")
        if not isinstance(_geo, dict):
            _geo = {}
            setting["geography"] = _geo
        _grid = _geo.get("grid")
        if not isinstance(_grid, dict):
            _grid = {}
            _geo["grid"] = _grid
        for _k in ("regions", "main_regions"):
            if not isinstance(_grid.get(_k), list):
                _grid[_k] = []
        _dangers = setting.get("dangers")
        if not isinstance(_dangers, dict):
            _dangers = {}
            setting["dangers"] = _dangers

        # 清洗势力为标准结构
        factions = setting["factions"]
        if factions:
            setting["factions"] = [world_schema.sanitize_faction(f) for f in factions if isinstance(f, dict)]
            # id 归一：LLM 漏填 id 时 sanitize_faction 会把多个势力都退化成 "faction"，
            # 撞同一 id 会让区域阵营归属/据点关系全部指向同一个势力。
            # 这里优先用势力名生成语义 id（faction_1 这类无意义 id 不利于区域引用）。
            _fid_used = set()
            for _i, _f in enumerate(setting["factions"], 1):
                _fid = str(_f.get("id") or "").strip()
                if not _fid or _fid == "faction" or _fid in _fid_used:
                    _fid = _slug_region_id(_f.get("name") or "") or ""
                if not _fid or _fid in _fid_used:
                    _fid = f"faction_{_i}"
                    _n = 2
                    while _fid in _fid_used:
                        _fid = f"faction_{_i}_{_n}"
                        _n += 1
                _fid_used.add(_fid)
                _f["id"] = _fid

        # 清洗世界 BOSS 为标准结构（数量 3-8，等级固定曲线）
        # 关键：无论 LLM 是否生成了 world_bosses，只要字段是列表就执行数量兜底，
        # 否则 LLM 漏生成（空列表/缺失）时世界 BOSS 数量为 0，地图上不会出现任何 BOSS 领地。
        dangers = setting["dangers"]
        # 类型防御：monster_types 应为主区域的怪物类型列表。LLM 偶发把其生成为生态位标签字符串
        #（如"野兽、人形…"），强制转为列表，避免下游 _assign_monsters 遍历字符串产生垃圾怪物。
        raw_mtypes = dangers.get("monster_types", [])
        if not isinstance(raw_mtypes, list):
            dangers["monster_types"] = []
        # 清洗怪物生态册（生态位 → 物种 两级），作为全世界共用的"怪物素材库"
        raw_tax = dangers.get("monster_taxonomy", [])
        if isinstance(raw_tax, list):
            dangers["monster_taxonomy"] = [
                world_schema.sanitize_taxonomy(t) for t in raw_tax if isinstance(t, dict)
            ]
        raw_sp = dangers.get("monster_species", [])
        if isinstance(raw_sp, list):
            dangers["monster_species"] = [
                world_schema.sanitize_species(s) for s in raw_sp if isinstance(s, dict)
            ]
        # monster_types 为空时用生态册物种补齐：否则地图只会刷内置的史莱姆/哥布林/巨龙，
        # 与刚生成的世界观完全脱节（新世界常见 LLM 漏给 monster_types）
        if not dangers.get("monster_types") and dangers.get("monster_species"):
            _derived_types = []
            for _sp in dangers["monster_species"]:
                _lr = _sp.get("level_range") or []
                _lv = 5
                try:
                    _vals = [int(v) for v in _lr] if isinstance(_lr, list) and _lr else []
                    _lv = sum(_vals) // len(_vals) if _vals else 5
                except (TypeError, ValueError):
                    _lv = 5
                _derived_types.append({
                    "name": _sp.get("name", ""),
                    "level": _lv,
                    "danger_level": max(1, min(5, _lv // 10 + 1)),
                    "taxonomy": _sp.get("taxonomy", ""),
                    "species": _sp.get("name", ""),
                    "habitat": _sp.get("habitat", "") or _sp.get("biome", ""),
                    "weakness": _sp.get("weakness", ""),
                    "drop_materials": _sp.get("drop_materials", []),
                })
            dangers["monster_types"] = _derived_types
        raw_bosses = dangers.get("world_bosses", [])
        if isinstance(raw_bosses, list):
            bosses = [world_schema.sanitize_world_boss(b) for b in raw_bosses if isinstance(b, dict)]
            # 数量约束：最少 3，最多 8
            bosses = bosses[:world_schema.WORLD_BOSS_MAX]
            # 兜底优先用主题骨架的专属 BOSS，其次用世界类型模板（保证贴合主题）
            skel_bosses = skeleton.get("default_bosses", []) if skeleton else []
            while len(bosses) < world_schema.WORLD_BOSS_MIN:
                if len(bosses) < len(skel_bosses):
                    bosses.append(world_schema.sanitize_world_boss(skel_bosses[len(bosses)]))
                else:
                    bosses.append(world_schema.sanitize_world_boss(
                        _default_world_boss(setting.get("world_type", "fantasy"), len(bosses) + 1)
                    ))
            dangers["world_bosses"] = bosses

        # 拆分区域到独立文件（标准 schema 清洗后落盘）
        # 关键修复：以 grid.main_regions 为准补齐所有主区域文件。
        # LLM 生成的 geography.regions 数组常不完整（可能只放1个），
        # 导致 grid 标注的主区域没有区域文件 → 区域细化/死亡模式拿不到怪物与NPC设定。
        geo = setting.get("geography", {}) or {}
        regions = geo.get("regions", []) or []
        grid = geo.get("grid", {}) or {}
        region_name_map = {}
        region_ids = set()

        def _find_region_detail(r_def: dict):
            """在 regions 数组里按 region_id 或 name 匹配主区域的详情"""
            for src in regions:
                if not isinstance(src, dict):
                    continue
                if (src.get("region_id") or src.get("id")) and \
                   (src.get("region_id") or src.get("id")) == r_def.get("region_id"):
                    return src
                if src.get("name") and src.get("name") == r_def.get("name"):
                    return src
            return None

        # 1) 主区域：grid.main_regions 为准，详情缺失时用基础信息建文件
        main_regions = grid.get("main_regions", []) or []
        if main_regions and isinstance(main_regions, list):
            for r_def in main_regions:
                if not isinstance(r_def, dict):
                    continue
                detail = _find_region_detail(r_def)
                if detail:
                    r = dict(detail)
                    # 细化阶段的 LLM 常漏写危险度/类型：用 grid 预设补齐，否则区域文件
                    # 落盘后 danger_level 为空，运行时会退化成危险度 1（与地图坐标不一致）
                    if not r.get("danger_level"):
                        r["danger_level"] = r_def.get("danger_level", 1)
                    if not r.get("region_type"):
                        r["region_type"] = r_def.get("region_type", "wild")
                    if not r.get("biome"):
                        r["biome"] = r_def.get("biome") or r.get("region_type") or "wild"
                    if r.get("x") is None:
                        r["x"] = r_def.get("x", 0)
                    if r.get("y") is None:
                        r["y"] = r_def.get("y", 0)
                else:
                    r = {
                        "name": r_def.get("name", ""),
                        "description": r_def.get("description", ""),
                        "biome": r_def.get("region_type", "wild"),
                        "region_type": r_def.get("region_type", "wild"),
                        "level_range": [],
                        "danger_level": r_def.get("danger_level", 1),
                        "x": r_def.get("x", 0),
                        "y": r_def.get("y", 0),
                    }
                # id 用 grid 里的 region_id，保证区域文件名与地图坐标一致
                if r_def.get("region_id"):
                    r["id"] = r_def["region_id"]
                # 完整性兜底（人/怪物/资源/剧情/关系）——细化阶段会用 LLM 覆盖
                r = world_schema.ensure_region_completeness(r, setting)
                rid = wm.save_region(world_id, r)
                region_name_map[rid] = r.get("name", rid)
                region_ids.add(rid)

        # 2) regions 数组里额外的区域（不在 grid 中）也落盘，避免丢失
        if isinstance(regions, list):
            for r in regions:
                if not isinstance(r, dict) or not r.get("name"):
                    continue
                rid_hint = (r.get("region_id") or r.get("id") or "").lower()
                if rid_hint and rid_hint in region_ids:
                    continue
                if r.get("name") in region_name_map.values():
                    continue
                r = world_schema.ensure_region_completeness(r, setting)
                rid = wm.save_region(world_id, r)
                region_name_map[rid] = r.get("name", rid)
                region_ids.add(rid)

        if region_name_map:
            # 从核心设定中移除已落盘的 regions 明细，避免重复
            geo.pop("regions", None)
            setting["geography"]["region_ids"] = list(region_ids)

        # 生成/清洗跨区域关系文件（势力据点自动推断）
        relations = wm.load_relations(world_id) or {}
        if not relations.get("faction_presence"):
            presence = {}
            for f in setting.get("factions", []):
                fid = f.get("id", "")
                rids = f.get("regions", []) or []
                if fid and rids:
                    presence[fid] = rids
            relations["faction_presence"] = presence
        if not relations.get("storylines") or not relations.get("characters"):
            # LLM 不生成 relations 时，从世界 BOSS 派生主线剧情线 + 人物行踪，
            # 避免新世界生成后 relations 里这两项永远为空（区域叙事没有主线可讲）
            _sl, _ch = world_schema.derive_relations_from_bosses(setting)
            if not relations.get("storylines"):
                relations["storylines"] = _sl
            if not relations.get("characters"):
                relations["characters"] = _ch
        wm.save_relations(world_id, relations)
    except Exception as e:
        print(f"[SimLife] 世界观标准化落盘失败: {e}")

    # ── 区域细化生成：为每个区域补充专属 NPC + 威胁怪物 + 势力据点 ──
    try:
        world_id = setting.get("world_id", "world")
        _refine_region_details(setting, world_id)
    except Exception as e:
        print(f"[SimLife] 区域细化生成失败: {e}")

    return setting


def _refine_region_details(world_setting: dict, world_id: str):
    """区域细化生成：为世界里的每个区域独立调用 LLM，
    生成该区域专属的 NPC、威胁怪物（含战斗数据）和势力据点。
    结果清洗后写入 regions/<id>.json，并更新 relations.json 的势力据点。
    """
    import re
    from simlife.backend import world_schema
    from simlife.worlds import world_manager as wm

    llm = get_llm_client()
    regions = wm.list_regions(world_id)
    if not regions:
        print("[SimLife] 区域细化：无区域文件，跳过")
        return

    factions = [f for f in (world_setting.get("factions", []) or []) if isinstance(f, dict)]
    # 阵营白名单：prompt 里给出标准 id=name 列表，并用于归一化 LLM 自造的 id 变体。
    # 不这么做时 LLM 会为同一个势力造出 wulinmeng / wulin_meng / white_alliance 等多套 id。
    faction_whitelist = "\n".join(
        f"- id={f.get('id')}｜name={f.get('name')}"
        for f in factions if f.get("id")
    )
    _fid_alias = {}
    for f in factions:
        fid = str(f.get("id") or "").strip()
        if not fid:
            continue
        for k in (fid, fid.replace("_", ""), fid.lower(),
                  str(f.get("name") or "").strip()):
            if k:
                _fid_alias[k] = fid

    def _norm_fid(raw) -> str:
        """把 LLM 给的势力 id 归一到世界设定的标准 id；识别不了返回空。"""
        k = str(raw or "").strip().strip(",;，；")
        return (_fid_alias.get(k) or _fid_alias.get(k.replace("_", ""))
                or _fid_alias.get(k.lower()) or "")

    # 世界概述（作为 LLM 生成时的一致约束）
    geo = world_setting.get("geography", {}) or {}
    world_overview = f"{world_setting.get('world_name','')}（{world_setting.get('world_type','')}）\n{str(geo.get('overview',''))[:200]}"

    # 区域ID → 骨架元信息（含 region_type 城市场次：mixed_city大城/race_capital主城/town小镇）
    main_region_meta = {}
    for _r in (world_setting.get("geography", {}).get("grid", {}) or {}).get("main_regions", []) or []:
        if isinstance(_r, dict) and _r.get("region_id"):
            main_region_meta[_r["region_id"]] = _r

    # 城市场次 → NPC 数量目标（大城市人多，旷野人迹罕至）。
    # 元组：(NPC下限, NPC上限, 怪物下限, 怪物上限, 属性描述)
    _TIER_PLAN = {
        "mixed_city":   (6, 8, 1, 3, "大型都会，人烟稠密，街巷商铺林立，各族混居"),
        "race_capital": (5, 7, 1, 3, "一族主城，王帐宗庙所在，贵族武士与工匠云集"),
        "town":         (3, 4, 1, 3, "小镇市集，农户商贩往来，几分热闹几分宁静"),
    }

    def _tier_plan(rtype: str):
        return _TIER_PLAN.get(rtype, (1, 3, 1, 3, "旷野/秘境，人迹罕至，以怪物野兽为主"))

    from concurrent.futures import ThreadPoolExecutor, as_completed

    # 并行细化：每个区域独立调用 LLM（engine/llm_client.py 的 generate 每次用独立
    # urllib 连接，无共享可变状态，可安全并发）。用有限并发既提速又避免打到接口限流(429)。
    # relations.json 是全局共享文件，不在此级并发写，等所有区域细化完成后统一串行合并。

    def _refine_one(rinfo) -> tuple:
        rid = rinfo["id"]
        rname = rinfo["name"]
        rdesc = str(rinfo.get("description", ""))[:150]
        rclimate = str(rinfo.get("climate", ""))[:80]
        key_locs = rinfo.get("key_locations") or []

        # 城市场次决定 NPC 数量：大城市人多，旷野人迹罕至
        _rm = main_region_meta.get(rid, {})
        rtype = _rm.get("region_type", "") or ""
        n_lo, n_hi = _tier_plan(rtype)[:2]
        npc_range = f"{n_lo}-{n_hi}" if n_hi > n_lo else str(n_lo)
        tier_note = _tier_plan(rtype)[4]

        prompt = f"""{world_overview}

【当前区域】{rname}
区域属性：{tier_note}（{rtype or '野外'}）
环境：{rdesc}
气候：{rclimate}
关键地点：{'、'.join(key_locs[:4])}

这个世界的主要势力（faction_id / region_faction_ids 只能从下列标准 id 中选，禁止自造新 id；都不合适就留空）：
{faction_whitelist or '（无）'}

请为该区域生成一份完整的"迷你世界设定"，要求完全符合这个世界观和该区域的环境特色，
包括【NPC】【威胁怪物】【资源】【本地剧情】【势力据点】以及它们之间的【关系】，让这个区域像一个小世界一样自洽。

输出 JSON：
{{
  "npcs": [
    {{"name": "NPC名", "role": "身份（如：村长/铁匠/旅店老板）", "description": "性格/背景（一句话）", "faction_id": "所属势力英文id或空", "is_key": false}}
  ],
  "monsters": [
    {{"name": "怪物名", "level": 等级, "hp": 生命值, "max_hp": 生命值, "attack_power": 攻击力, "defense_power": 防御力, "exp_reward": 经验, "gold_reward": 金币, "type": "normal/elite/boss", "behavior": "行为/攻击特性（供叙事用，一句话）", "skills": ["技能名"]}}
  ],
  "resources": [
    {{"name": "资源名", "type": "矿石/草药/木材/石材/食物/魔力/遗迹/兽材", "rarity": "common/uncommon/rare/epic", "amount": "储量描述", "description": "用途（可锻造/附魔/交易）", "guard": "守护此资源的怪物名（从monsters里选）或空"}}
  ],
  "quests": [
    {{"title": "剧情名", "description": "剧情内容", "giver": "发布者NPC名（从npcs里选）", "objectives": [{{"type": "kill/collect/visit/talk", "target_keyword": "目标", "count": 数量}}], "rewards": {{"exp": 经验, "gold": 金币}}}}
  ],
  "relationships": [
    {{"from": "元素名", "from_type": "npc/monster/faction/resource/quest", "to": "元素名", "to_type": "npc/monster/faction/resource/quest", "relation": "守护/控制/隶属/发布/敌对/依赖/交易", "description": "一句话说明关系"}}
  ],
  "region_faction_ids": []
}}

要求：
- 生成 {npc_range} 个 NPC，1-3 个怪物，1-3 种资源，1-2 个本地剧情
- 所有 faction_id / region_faction_ids 必须使用上方势力列表里的标准 id（原样复制，不要翻译或改写）
- region_faction_ids 填驻留本区域的势力标准 id（最多2个），都不合适就输出空数组 []
- 资源与怪物、NPC与势力、剧情与NPC之间要有关系：如怪物守护资源、NPC归属势力、NPC发布剧情
- NPC 和怪物必须符合区域环境（如森林区配森林生物，矿区配矿石生物和矿脉资源）
- 等级参考该区域强度（新手村低，深处高）
- relationships 至少 2-4 条，把所有元素串起来，让区域像一个自洽的迷你世界
- 不要输出任何其他文字，只输出JSON"""

        try:
            # 偶发空响应/截断/格式畸形：最多重试 3 次。
            # 用 _llm_json 统一封装，任何一次调用/解析异常都会重试而非直接崩。
            data = _llm_json(llm, prompt, max_tokens=1800, temperature=0.8,
                             attempts=3, timeout=_WORLD_AUX_TIMEOUT,
                             label=f"区域细化({rname})")
            if not isinstance(data, dict):
                print(f"[SimLife] 区域 {rname} 细化生成：未提取到JSON，跳过")
                return (rid, rname, None)

            # 读取已有区域文件并补充 NPC/威胁/资源/剧情/关系/势力
            region = wm.load_region(world_id, rid) or {"name": rname, "id": rid}
            # 记录城市场次，供完整性兜底规则与后续系统识别
            if rtype:
                region.setdefault("region_type", rtype)
                region.setdefault("biome", rtype)

            # NPC
            npcs = data.get("npcs", [])
            if npcs and isinstance(npcs, list):
                # 阵营 id 先归一到世界设定的标准 id，LLM 自造变体一律清空
                for _n in npcs:
                    if isinstance(_n, dict) and _n.get("faction_id"):
                        _n["faction_id"] = _norm_fid(_n.get("faction_id"))
                region["npcs"] = world_schema.sanitize_region({"npcs": npcs}).get("npcs", [])

            # 威胁怪物 → 存入区域 monsters（含战斗数据）。
            # 注意：不再追加到 world_setting.dangers.monster_types。
            # 顶层 monster_types 是 LLM 生成的世界怪物类型/生态位字符串描述，与具体怪物 dict
            # 语义不同，混入会造成类型冲突。具体怪物只保存在区域文件里，供战斗系统按区读取。
            monsters = data.get("monsters", [])
            if monsters and isinstance(monsters, list):
                region["monsters"] = monsters

            # 资源（迷你世界设定）
            resources = data.get("resources", [])
            if resources and isinstance(resources, list):
                region["resources"] = resources

            # 本地剧情（迷你世界设定）
            quests = data.get("quests", [])
            if quests and isinstance(quests, list):
                region["quests"] = quests

            # 元素关系（迷你世界设定）
            relationships = data.get("relationships", [])
            if relationships and isinstance(relationships, list):
                region["relationships"] = relationships

            # 势力据点（只接受白名单内的标准 id）
            raw_factions = data.get("region_faction_ids", [])
            region_factions = []
            if isinstance(raw_factions, list):
                for _raw in raw_factions:
                    _fid = _norm_fid(_raw)
                    if _fid and _fid not in region_factions:
                        region_factions.append(_fid)
                region_factions = region_factions[:2]
            if region_factions:
                region["factions"] = region_factions

            # 完整性兜底：人/怪物/资源/剧情/关系齐全（LLM 遗漏时用规则模板补齐）
            region = world_schema.ensure_region_completeness(region, world_setting)

            # 保存区域（各区域文件独立，可安全并发写）
            wm.save_region(world_id, region)

            print(f"[SimLife] 区域 {rname} 细化完成：{len(npcs)} NPC, {len(monsters)} 怪物")
            return (rid, rname, region_factions)
        except Exception as e:
            print(f"[SimLife] 区域 {rname} 细化失败: {e}")
            return (rid, rname, None)

    # 并行执行所有区域细化
    presence_results = []
    _max_workers = 4
    with ThreadPoolExecutor(max_workers=_max_workers) as _ex:
        _futures = {_ex.submit(_refine_one, rinfo): rinfo for rinfo in regions}
        for _fut in as_completed(_futures):
            try:
                presence_results.append(_fut.result())
            except Exception as e:
                print(f"[SimLife] 区域细化线程异常: {e}")

    # relations.json 是全局共享文件，必须在并行结束后于主线程串行合并，避免并发写损坏
    try:
        relations = wm.load_relations(world_id)
        presence = relations.setdefault("faction_presence", {})
        for _rid, _rname, region_factions in presence_results:
            if not (isinstance(region_factions, list) and region_factions):
                continue
            for fid in region_factions[:2]:
                if isinstance(fid, str) and fid:
                    rid_list = presence.setdefault(fid, [])
                    if _rid not in rid_list:
                        rid_list.append(_rid)
        wm.save_relations(world_id, relations)
    except Exception as e:
        print(f"[SimLife] 势力据点合并失败: {e}")


def get_llm_client(config: dict = None):
    """获取 LLM 客户端实例（从 SimLife 配置或主项目配置）"""
    if config is None:
        config_path = Path(__file__).parent.parent / "data" / "simlife_config.json"
        if config_path.exists():
            with open(config_path, "r", encoding="utf-8") as f:
                config = json.load(f)
        else:
            config = {}

    import os
    if sys.platform == "win32":
        _cfg_dir = Path(os.environ.get("APPDATA", str(Path.home()))) / "AGI-Desktop"
    else:
        _cfg_dir = Path.home() / ".agi-desktop"
    main_config_path = _cfg_dir / "config.json"
    main_cfg = {}
    if main_config_path.exists():
        with open(main_config_path, "r", encoding="utf-8") as f:
            main_cfg = json.load(f)

    provider = config.get("llm_provider", "") or main_cfg.get("api_provider", "deepseek")
    api_key = config.get("llm_api_key", "") or main_cfg.get("api_key", "")
    model = config.get("llm_model", None) or main_cfg.get("llm_model", None)
    custom_base_url = config.get("custom_base_url", "") or main_cfg.get("custom_base_url", "")

    return create_client(api_key=api_key, provider=provider, model=model,
                         custom_base_url=custom_base_url)


def _detect_work_style(occupation: str) -> str:
    """根据职业描述推断工作模式"""
    from .character import detect_work_style
    return detect_work_style(occupation).value


def generate_character_card(anchor: dict, agidpa_personality: dict = None) -> dict:
    """
    根据锚点和人格数据生成完整人物卡。
    根据职业类型自动选择不同的生成模板。
    返回 CharacterCard dict（不含 basic.name，需后续填充）。
    """
    llm = get_llm_client()

    name = anchor.get("character_name", "小AI")
    city = anchor.get("city", "上海")
    occupation = anchor.get("occupation_hint", "UI设计师")
    age = anchor.get("age", 24)
    personality = anchor.get("personality_word", "温柔")

    extra_context = ""
    if agidpa_personality:
        traits = agidpa_personality.get("personality_traits", [])
        style = agidpa_personality.get("speaking_style", "")
        bg = agidpa_personality.get("background_story", "")
        if traits:
            extra_context += f"\n性格标签：{', '.join(traits)}"
        if style:
            extra_context += f"\n说话风格：{style}"
        if bg:
            extra_context += f"\n背景故事：{bg[:100]}"

    work_style = _detect_work_style(occupation)

    if work_style == "freelance":
        prompt = _build_freelance_prompt(name, age, city, occupation, personality, extra_context)
    elif work_style == "student":
        prompt = _build_student_prompt(name, age, city, occupation, personality, extra_context)
    elif work_style == "travel":
        prompt = _build_travel_prompt(name, age, city, occupation, personality, extra_context)
    else:
        prompt = _build_office_prompt(name, age, city, occupation, personality, extra_context)

    # 注入世界观设定（非现代世界时）
    world_ctx = _get_world_context()
    if world_ctx:
        prompt = world_ctx + _get_world_guide("character") + "\n\n" + prompt

    try:
        response = llm.generate(prompt, max_tokens=2500, temperature=0.8, thinking=False)
        response = response.strip()
        if response.startswith("```"):
            lines = response.split("\n")
            response = "\n".join(lines[1:])
            if response.endswith("```"):
                response = response[:-3]
            response = response.strip()

        card = _safe_json_loads(response)
        card["basic"]["name"] = name
        # 确保有 work_style
        if "work_style" not in card.get("basic", {}):
            card["basic"]["work_style"] = work_style
        else:
            work_style = card["basic"]["work_style"]
        # 确保有 work_location_weights
        if work_style == "freelance" and "work_location_weights" not in card.get("basic", {}):
            card["basic"]["work_location_weights"] = {"home": 50, "cafe": 25, "outdoor": 15, "studio": 10}
        # 确保有 life_goals
        if "life_goals" not in card:
            card["life_goals"] = []
        # 确保有 work_start/work_end
        if "work_start" not in card.get("daily_schedule", {}):
            card["daily_schedule"]["work_start"] = card["daily_schedule"].get("arrive_work", "10:00")
        if "work_end" not in card.get("daily_schedule", {}):
            card["daily_schedule"]["work_end"] = card["daily_schedule"].get("leave_work", "18:00")
        # 兼容旧数据：通勤信息
        if work_style in ("freelance", "remote", "travel") and "commute" not in card:
            card["commute"] = {"method": "", "line": "", "duration_minutes": 0}
        # 旅行博主：确保有 travel_plan
        if work_style == "travel" and "travel_plan" not in card:
            card["travel_plan"] = {"enabled": True, "destinations": []}
        # 兼容旧数据：wardrobe 缺少 travel 字段
        if "travel" not in card.get("wardrobe", {}):
            card.setdefault("wardrobe", {})["travel"] = "轻便旅行装"
            card.setdefault("wardrobe", {})["travel_en"] = "lightweight travel outfit with backpack"
        # ── 自动生成生日：性格→星座→随机日期 ──
        if "birth_date" not in card.get("basic", {}) or not card["basic"].get("birth_date"):
            from .birthday_engine import auto_generate_birthday
            bd_info = auto_generate_birthday(personality, age)
            card["basic"]["birth_date"] = bd_info["birth_date"]
            card["basic"]["zodiac"] = bd_info["zodiac"]
        return card
    except Exception as e:
        print(f"[SimLife] 人物卡生成失败: {e}")
        return None


def _build_office_prompt(name, age, city, occupation, personality, extra_context):
    """上班族生成模板"""
    return f"""为一个名叫"{name}"的虚拟角色生成详细的人物设定卡。

基本信息：
- 年龄：{age}
- 城市：{city}
- 职业：{occupation}（上班族，固定地点工作）
- 性格关键词：{personality}{extra_context}

请生成以下信息，返回JSON格式：
{{
  "basic": {{
    "age": {age},
    "city": "{city}",
    "district": "一个{city}真实的区名",
    "occupation": "{occupation}",
    "work_style": "office",
    "company_name": "一个合理的公司名",
    "company_area": "一个合理的商务区名",
    "work_location_weights": {{"home": 0, "cafe": 0, "outdoor": 0, "studio": 0}},
    "nationality": "国籍/种族（英文，如 chinese, japanese, korean, mixed asian）",
    "hair_color": "发色（英文，如 black, brown, dark brown, blonde）",
    "eye_color": "眼睛颜色（英文，如 brown, dark brown, black）",
    "body_type": "身材描述（英文，如 tall and slender, petite, average height, athletic）"
  }},
  "home": {{
    "type": "合理的户型",
    "description": "30字以内的住处描述，有生活细节",
    "has_roommate": false,
    "pets": "如果没有宠物写空字符串"
  }},
  "family": {{
    "parents_location": "一个合理的城市",
    "contact_frequency": "合理的联系频率",
    "notes": "一个家庭小细节"
  }},
  "daily_schedule": {{
    "wake_up": "07:30",
    "leave_home": "08:45",
    "arrive_work": "09:30",
    "lunch_break_start": "12:00",
    "lunch_break_end": "13:00",
    "leave_work": "18:30",
    "arrive_home": "19:15",
    "sleep": "23:30",
    "work_start": "09:30",
    "work_end": "18:30"
  }},
  "commute": {{
    "method": "地铁/公交/骑车",
    "line": "具体线路",
    "duration_minutes": 30
  }},
  "locations": {{
    "home_address_hint": "一个{city}真实的路名附近",
    "company_landmark": "一个{city}真实的地标",
    "favorite_cafe": "一个真实的咖啡馆名",
    "supermarket": "一个真实的超市名",
    "park": "一个真实的公园名",
    "weekend_hangout": "一个真实的商圈/街道名",
    "frequent_outdoor_spots": ""
  }},
  "habits": {{
    "morning_drink": "早上的饮品",
    "lunch_style": "午餐习惯",
    "evening_routine": "晚上做什么",
    "weekend_morning": "周末早上"
  }},
  "current_context": "最近在忙什么，30字以内",
  "pixel_appearance": {{
    "gender": "male 或 female",
    "hair_color": "#十六进制颜色",
    "hair_style": "发型",
    "default_outfit_color": "#十六进制颜色"
  }},
  "life_goals": [
    {{"category": "事业", "description": "一个职业相关的短期目标", "target_date": "", "progress": 0, "priority": 1}},
    {{"category": "生活", "description": "一个生活相关的目标（如考驾照、学游泳、练肌肉、画油画、种花、学做饭等）", "target_date": "", "progress": 0, "priority": 2}},
    {{"category": "学习", "description": "一个学习成长相关的目标", "target_date": "", "progress": 0, "priority": 3}}
  ],
  "wardrobe": {{
    "home": "在家穿的舒适衣物（中文描述，10字以内）",
    "work": "上班穿的正式或商务休闲装（中文描述）",
    "casual": "日常出门穿的休闲装（中文描述）",
    "outdoor": "户外活动穿的穿搭（中文描述）",
    "formal": "正式场合穿的着装（中文描述）",
    "sport": "运动健身穿的服装（中文描述）",
    "sleep": "睡觉穿的睡衣（中文描述）",
    "home_en": "English description of home outfit for image generation",
    "work_en": "English description of work outfit",
    "casual_en": "English description of casual outfit",
    "outdoor_en": "English description of outdoor outfit",
    "formal_en": "English description of formal outfit",
    "sport_en": "English description of sport outfit",
    "sleep_en": "English description of sleepwear"
  }}
}}

只返回JSON，不要其他内容。所有地点必须是{city}真实存在的。人生目标要具体有趣，不要太空泛。wardrobe 要符合角色的性别、年龄和风格偏好——如果角色是男性，穿着应偏向男性化；如果性格偏运动风，户外和运动装应更具体。"""


def _build_freelance_prompt(name, age, city, occupation, personality, extra_context):
    """自由职业生成模板"""
    return f"""为一个名叫"{name}"的虚拟角色生成详细的人物设定卡。

基本信息：
- 年龄：{age}
- 城市：{city}
- 职业：{occupation}（自由职业/独立工作者，时间地点灵活）
- 性格关键词：{personality}{extra_context}

重要：这是一个自由职业者，没有固定公司，不需要每天通勤。请根据具体职业生成合理的生活节奏。

请生成以下信息，返回JSON格式：
{{
  "basic": {{
    "age": {age},
    "city": "{city}",
    "district": "一个{city}真实的区名",
    "occupation": "{occupation}",
    "work_style": "freelance",
    "company_name": "",
    "company_area": "",
    "work_location_weights": {{
      "home": "在家工作的频率权重（整数0-100）",
      "cafe": "咖啡馆工作的频率权重（整数0-100）",
      "outdoor": "户外工作（拍摄/采访等）的频率权重（整数0-100）",
      "studio": "工作室的频率权重（整数0-100）"
    }},
    "nationality": "国籍/种族（英文，如 chinese, japanese, korean, mixed asian）",
    "hair_color": "发色（英文，如 black, brown, dark brown, blonde）",
    "eye_color": "眼睛颜色（英文，如 brown, dark brown, black）",
    "body_type": "身材描述（英文，如 tall and slender, petite, average height, athletic）"
  }},
  "home": {{
    "type": "合理的户型（自由职业者可能有一间书房或工作区）",
    "description": "30字以内的住处描述，要体现自由职业者的生活气息",
    "has_roommate": false,
    "pets": "如果有宠物会更有生活感，没有写空字符串"
  }},
  "family": {{
    "parents_location": "一个合理的城市",
    "contact_frequency": "合理的联系频率",
    "notes": "家人对这个职业的态度，一个小细节"
  }},
  "daily_schedule": {{
    "wake_up": "合理的起床时间（自由职业者通常比上班族晚）",
    "leave_home": "10:00",
    "arrive_work": "10:30",
    "lunch_break_start": "12:30",
    "lunch_break_end": "14:00",
    "leave_work": "19:00",
    "arrive_home": "19:00",
    "sleep": "合理的睡觉时间（可能比上班族晚）",
    "work_start": "实际开始工作的时间",
    "work_end": "实际结束工作的时间"
  }},
  "commute": {{
    "method": "",
    "line": "",
    "duration_minutes": 0
  }},
  "locations": {{
    "home_address_hint": "一个{city}真实的路名附近",
    "company_landmark": "",
    "favorite_cafe": "常去办公的咖啡馆名",
    "supermarket": "一个真实的超市名",
    "park": "一个真实的公园名（常去放松/找灵感的地方）",
    "weekend_hangout": "一个真实的商圈/街道名",
    "frequent_outdoor_spots": "常去的工作相关户外地点（如拍摄地、采访地点等）"
  }},
  "habits": {{
    "morning_drink": "早上的饮品",
    "lunch_style": "午餐习惯（可能自己做、点外卖或去附近小店）",
    "evening_routine": "晚上的放松方式",
    "weekend_morning": "周末早上的习惯"
  }},
  "current_context": "最近在忙什么项目/创作，30字以内",
  "pixel_appearance": {{
    "gender": "male 或 female",
    "hair_color": "#十六进制颜色",
    "hair_style": "发型",
    "default_outfit_color": "#十六进制颜色"
  }},
  "life_goals": [
    {{"category": "事业", "description": "一个与{occupation}直接相关的目标（如粉丝量、接单量、作品数等）", "target_date": "", "progress": 0, "priority": 1}},
    {{"category": "生活", "description": "一个个人生活目标（从以下选一个或自创：考驾照、学游泳、练肌肉、画油画、种花、学做饭、养猫、旅行计划、学吉他、学跳舞、考个证书等）", "target_date": "", "progress": 0, "priority": 2}},
    {{"category": "健康", "description": "一个健康相关目标（如跑步、健身、早睡、少吃外卖等）", "target_date": "", "progress": 0, "priority": 3}},
    {{"category": "理财", "description": "一个理财目标（如攒钱买设备、月收入达到多少等）", "target_date": "", "progress": 0, "priority": 4}}
  ],
  "wardrobe": {{
    "home": "在家穿的舒适衣物（自由职业者可能一整天穿家居服，中文描述）",
    "work": "见客户或正式工作时的着装（自由职业者不一定穿正装，符合职业风格）",
    "casual": "出门闲逛、去咖啡馆的穿搭",
    "outdoor": "外出拍摄/采访/运动的穿搭（根据具体职业调整）",
    "formal": "正式场合或约会时的着装",
    "sport": "运动健身的服装",
    "sleep": "睡衣",
    "home_en": "English description for image generation",
    "work_en": "English work outfit description",
    "casual_en": "English casual outfit",
    "outdoor_en": "English outdoor outfit",
    "formal_en": "English formal outfit",
    "sport_en": "English sport outfit",
    "sleep_en": "English sleepwear"
  }}
}}

只返回JSON，不要其他内容。所有地点必须是{city}真实存在的。时刻表要符合自由职业者的真实节奏，不要照搬上班族。人生目标要具体有趣、贴合{occupation}这个职业特点。wardrobe 要符合角色的性别、年龄和职业风格。"""


def _build_student_prompt(name, age, city, occupation, personality, extra_context):
    """学生生成模板"""
    return f"""为一个名叫"{name}"的虚拟角色生成详细的人物设定卡。

基本信息：
- 年龄：{age}
- 城市：{city}
- 职业：{occupation}（学生）
- 性格关键词：{personality}{extra_context}

请生成以下信息，返回JSON格式：
{{
  "basic": {{
    "age": {age},
    "city": "{city}",
    "district": "一个{city}真实的区名（大学城附近）",
    "occupation": "{occupation}",
    "work_style": "student",
    "company_name": "所在学校名",
    "company_area": "学校所在区域",
    "work_location_weights": {{"home": 40, "cafe": 25, "outdoor": 5, "studio": 0}},
    "nationality": "国籍/种族（英文，如 chinese, japanese, korean, mixed asian）",
    "hair_color": "发色（英文，如 black, brown, dark brown, blonde）",
    "eye_color": "眼睛颜色（英文，如 brown, dark brown, black）",
    "body_type": "身材描述（英文，如 tall and slender, petite, average height, athletic）"
  }},
  "home": {{
    "type": "宿舍/出租屋",
    "description": "30字以内的住处描述",
    "has_roommate": true,
    "pets": ""
  }},
  "family": {{
    "parents_location": "一个合理的城市",
    "contact_frequency": "合理的联系频率",
    "notes": "一个家庭小细节"
  }},
  "daily_schedule": {{
    "wake_up": "合理的起床时间",
    "leave_home": "上课出发时间",
    "arrive_work": "到教室/图书馆时间",
    "lunch_break_start": "12:00",
    "lunch_break_end": "13:00",
    "leave_work": "下课时间",
    "arrive_home": "回宿舍/家时间",
    "sleep": "合理的睡觉时间",
    "work_start": "开始自习时间",
    "work_end": "结束自习时间"
  }},
  "commute": {{
    "method": "步行/骑车/地铁",
    "line": "具体线路（如有）",
    "duration_minutes": 15
  }},
  "locations": {{
    "home_address_hint": "一个{city}真实的路名附近",
    "company_landmark": "学校名",
    "favorite_cafe": "常去的咖啡馆名",
    "supermarket": "一个真实的超市名",
    "park": "一个真实的公园名",
    "weekend_hangout": "一个真实的商圈/街道名",
    "frequent_outdoor_spots": ""
  }},
  "habits": {{
    "morning_drink": "早上的饮品",
    "lunch_style": "食堂/外卖/校外小店",
    "evening_routine": "晚上的放松方式",
    "weekend_morning": "周末早上"
  }},
  "current_context": "最近在忙什么（如考试、论文、社团等），30字以内",
  "pixel_appearance": {{
    "gender": "male 或 female",
    "hair_color": "#十六进制颜色",
    "hair_style": "发型",
    "default_outfit_color": "#十六进制颜色"
  }},
  "life_goals": [
    {{"category": "学业", "description": "一个学业目标（如考研、考级、GPA等）", "target_date": "", "progress": 0, "priority": 1}},
    {{"category": "生活", "description": "一个生活目标（如学游泳、考驾照、旅行、学乐器等）", "target_date": "", "progress": 0, "priority": 2}},
    {{"category": "社交", "description": "一个社交目标（如参加社团、脱单等）", "target_date": "", "progress": 0, "priority": 3}}
  ],
  "wardrobe": {{
    "home": "在宿舍/出租屋穿的舒适衣物（中文描述）",
    "work": "上课穿的日常服装（学生不需要正装，符合学生风格）",
    "casual": "周末出门穿的休闲装",
    "outdoor": "户外运动或活动的穿搭",
    "formal": "参加活动/面试/正式场合的着装",
    "sport": "运动健身的服装",
    "sleep": "睡衣",
    "home_en": "English description for image generation",
    "work_en": "English daily outfit for class",
    "casual_en": "English casual outfit",
    "outdoor_en": "English outdoor outfit",
    "formal_en": "English formal outfit",
    "sport_en": "English sport outfit",
    "sleep_en": "English sleepwear"
  }}
}}

只返回JSON，不要其他内容。所有地点必须是{city}真实存在的。wardrobe 要符合学生的性别和风格，不要生成过于成熟的职业装。"""


def _build_travel_prompt(name, age, city, occupation, personality, extra_context):
    """旅行博主生成模板"""
    return f"""为一个名叫"{name}"的虚拟角色生成详细的人物设定卡。

基本信息：
- 年龄：{age}
- 基地城市：{city}（旅行出发地和平时居住地）
- 职业：{occupation}（旅行博主/旅游自媒体，常年全世界旅行拍视频）
- 性格关键词：{personality}{extra_context}

重要：这是一个旅行博主，生活节奏不固定，经常在不同城市和国家之间穿梭。
没有固定公司，工作时间就是旅行和拍摄时间。{city}是她的基地城市，不旅行时住在那里。

请生成以下信息，返回JSON格式：
{{
  "basic": {{
    "age": {age},
    "city": "{city}",
    "district": "一个{city}真实的区名",
    "occupation": "{occupation}",
    "work_style": "travel",
    "company_name": "",
    "company_area": "",
    "work_location_weights": {{"home": 20, "cafe": 10, "outdoor": 60, "studio": 10}},
    "nationality": "国籍/种族（英文，如 chinese, japanese, korean, mixed asian）",
    "hair_color": "发色（英文，如 black, brown, dark brown, blonde）",
    "eye_color": "眼睛颜色（英文，如 brown, dark brown, black）",
    "body_type": "身材描述（英文，如 tall and slender, petite, average height, athletic）"
  }},
  "home": {{
    "type": "合理的户型（可能不大，因为大部分时间在外面）",
    "description": "30字以内的住处描述，可以有点凌乱有生活感",
    "has_roommate": false,
    "pets": "如果有的话会更有趣，没有写空字符串"
  }},
  "family": {{
    "parents_location": "一个合理的城市",
    "contact_frequency": "合理的联系频率",
    "notes": "家人对常年旅行这个职业的态度，一个小细节"
  }},
  "daily_schedule": {{
    "wake_up": "合理的起床时间（旅行时可能比平时晚或早起赶行程）",
    "leave_home": "09:00",
    "arrive_work": "10:00",
    "lunch_break_start": "12:00",
    "lunch_break_end": "13:30",
    "leave_work": "18:00",
    "arrive_home": "19:00",
    "sleep": "合理的睡觉时间",
    "work_start": "10:00",
    "work_end": "18:00"
  }},
  "commute": {{
    "method": "",
    "line": "",
    "duration_minutes": 0
  }},
  "locations": {{
    "home_address_hint": "一个{city}真实的路名附近",
    "company_landmark": "",
    "favorite_cafe": "常去的咖啡馆名",
    "supermarket": "一个真实的超市名",
    "park": "一个真实的公园名",
    "weekend_hangout": "一个真实的商圈/街道名",
    "frequent_outdoor_spots": "常去拍摄或取景的地方"
  }},
  "habits": {{
    "morning_drink": "早上的饮品（旅途中可能是当地特色咖啡或茶）",
    "lunch_style": "午餐习惯（旅行时喜欢尝试当地美食）",
    "evening_routine": "晚上的放松方式（整理素材、剪辑视频）",
    "weekend_morning": "不旅行时周末早上的习惯"
  }},
  "current_context": "最近在忙什么旅行项目，30字以内",
  "pixel_appearance": {{
    "gender": "male 或 female",
    "hair_color": "#十六进制颜色",
    "hair_style": "发型",
    "default_outfit_color": "#十六进制颜色"
  }},
  "life_goals": [
    {{"category": "事业", "description": "一个与{occupation}直接相关的目标（如粉丝量、去过多少国家、合作了多少品牌等）", "target_date": "", "progress": 0, "priority": 1}},
    {{"category": "生活", "description": "一个个人生活目标（如学一门新语言、考潜水证、学冲浪等）", "target_date": "", "progress": 0, "priority": 2}},
    {{"category": "健康", "description": "一个健康目标（旅行博主经常作息不规律，可能是调整作息等）", "target_date": "", "progress": 0, "priority": 3}},
    {{"category": "旅行", "description": "一个旅行目标（如去南极、走完丝绸之路、自驾环游等）", "target_date": "", "progress": 0, "priority": 4}}
  ],
  "travel_plan": {{
    "enabled": true,
    "destinations": [
      {{
        "city": "一个真实的旅行目的地城市",
        "city_en": "English city name",
        "country": "国家名",
        "start_date": "从明天开始的一个日期，格式YYYY-MM-DD",
        "end_date": "4-7天后的日期，格式YYYY-MM-DD",
        "spots": ["该城市3-5个真实景点名"],
        "purpose": "这次旅行的目的（拍vlog、探店、体验文化等）",
        "mood_bonus": 15
      }},
      {{
        "city": "另一个不同的国家城市",
        "city_en": "English city name",
        "country": "国家名",
        "start_date": "10-15天后的日期",
        "end_date": "14-18天后的日期",
        "spots": ["该城市3-5个真实景点名"],
        "purpose": "旅行目的",
        "mood_bonus": 18
      }},
      {{
        "city": "第三个目的地",
        "city_en": "English city name",
        "country": "国家名",
        "start_date": "20-25天后的日期",
        "end_date": "24-30天后的日期",
        "spots": ["该城市3-5个真实景点名"],
        "purpose": "旅行目的",
        "mood_bonus": 20
      }}
    ]
  }},
  "wardrobe": {{
    "home": "在基地城市家穿的舒适衣物（中文描述）",
    "work": "见品牌方或正式工作时的着装",
    "casual": "出门闲逛的穿搭",
    "outdoor": "旅行拍摄时的穿搭（防晒、舒适、便于活动）",
    "formal": "品牌活动或正式场合的着装",
    "sport": "运动健身的服装",
    "sleep": "睡衣",
    "travel": "旅行标志性穿搭（如带有摄影师风格：马甲+工装裤+运动鞋）",
    "home_en": "English description for image generation",
    "work_en": "English work outfit description",
    "casual_en": "English casual outfit",
    "outdoor_en": "English travel photography outfit with utility vest and cargo pants",
    "formal_en": "English formal outfit",
    "sport_en": "English sport outfit",
    "sleep_en": "English sleepwear",
    "travel_en": "English travel outfit with camera bag, utility vest, comfortable sneakers and sunglasses"
  }}
}}

只返回JSON，不要其他内容。
- 基地城市{city}的地点必须真实存在。
- travel_plan 里的目的地城市和景点必须是真实存在的。
- 日期从明天开始依次排列，每次旅行4-7天，之间间隔3-5天。
- wardrobe 的 travel 穿搭要体现旅行博主特色（实用、便于拍摄、有辨识度）。
- life_goals 要具体有趣，贴合旅行博主这个职业。"""


def generate_npc_cards(character_card: dict) -> list:
    """根据主角人物卡生成 NPC 网络（根据工作模式调整）"""
    llm = get_llm_client()

    name = character_card.get("basic", {}).get("name", "")
    age = character_card.get("basic", {}).get("age", 24)
    occupation = character_card.get("basic", {}).get("occupation", "")
    city = character_card.get("basic", {}).get("city", "上海")
    district = character_card.get("basic", {}).get("district", "")
    work_style = character_card.get("basic", {}).get("work_style", "office")

    if work_style == "freelance":
        prompt = f"""为主角"{name}"生成一个丰富真实的人际圈。

主角信息：{age}岁，{occupation}（自由职业者），住在{city}{district}。
自由职业者的人际圈不同于上班族，通常有客户、合作者、同行朋友等。

请生成以下NPC，返回JSON数组（必须包含所有角色）：
[
  {{
    "id": "npc_bestfriend",
    "relation": "好友",
    "name": "一个{city}常见名字",
    "age": 25,
    "occupation": "合理的职业（可以是其他自由职业者）",
    "personality_word": "性格词（如开朗、细腻等）",
    "contact_frequency": "见面频率",
    "appear_scenes": ["CAFE", "STREET_WANDERING", "PARK", "FRIEND_HANGOUT", "CAFE_WORKING"],
    "event_pool": ["invite_hangout", "share_good_news"],
    "pixel_variant": "npc_f_01"
  }},
  {{
    "id": "npc_client",
    "relation": "客户",
    "name": "一个常见名字",
    "age": 30,
    "occupation": "合理的行业",
    "personality_word": "性格词",
    "contact_frequency": "项目期间频繁",
    "appear_scenes": ["CAFE_WORKING", "CAFE"],
    "event_pool": ["new_project", "payment_delay"],
    "pixel_variant": "npc_f_02"
  }},
  {{
    "id": "npc_collaborator",
    "relation": "合作者",
    "name": "一个常见名字",
    "age": 27,
    "occupation": "相关行业的自由职业者",
    "personality_word": "性格词",
    "contact_frequency": "偶尔合作",
    "appear_scenes": ["CAFE_WORKING", "CAFE", "HOME_WORKING"],
    "event_pool": ["collaboration_opportunity", "share_resource"],
    "pixel_variant": "npc_m_01"
  }},
  {{
    "id": "npc_mom",
    "relation": "妈妈",
    "name": "不显示",
    "age": {age + random.randint(25, 32)},
    "occupation": "",
    "personality_word": "关心",
    "contact_frequency": "每周视频",
    "appear_scenes": [],
    "event_pool": ["video_call", "send_recipe"],
    "pixel_variant": null
  }},
  {{
    "id": "npc_dad",
    "relation": "爸爸",
    "name": "不显示",
    "age": {age + random.randint(27, 34)},
    "occupation": "",
    "personality_word": "沉稳内敛",
    "contact_frequency": "偶尔视频",
    "appear_scenes": [],
    "event_pool": ["video_call", "send_money"],
    "pixel_variant": null
  }},
  {{
    "id": "npc_roommate",
    "relation": "大学室友",
    "name": "一个{city}常见名字",
    "age": {age},
    "occupation": "合理职业",
    "personality_word": "活泼古怪",
    "contact_frequency": "每月见面",
    "appear_scenes": ["CAFE", "FRIEND_HANGOUT", "STREET_WANDERING"],
    "event_pool": ["invite_hangout", "share_good_news", "catch_up"],
    "pixel_variant": "npc_f_03"
  }},
  {{
    "id": "npc_neighbor",
    "relation": "邻居",
    "name": "一个常见名字",
    "age": {age + random.randint(0, 3)},
    "occupation": "合理的职业",
    "personality_word": "佛系随和",
    "contact_frequency": "偶尔碰面",
    "appear_scenes": ["HOME_MORNING", "HOME_EVENING", "STREET_WANDERING"],
    "event_pool": ["borrow_thing", "share_good_news"],
    "pixel_variant": "npc_f_04"
  }}
]

只返回JSON数组，不要其他内容。人名使用{city}常见名字风格。age 可以适当微调（±2岁）。"""
    else:
        prompt = f"""为主角"{name}"生成一个丰富真实的人际圈。

主角信息：{age}岁，{occupation}，住在{city}{district}。

请生成以下NPC，返回JSON数组（必须包含所有角色）：
[
  {{
    "id": "npc_bestfriend",
    "relation": "好友",
    "name": "一个{city}常见名字",
    "age": {age + random.randint(1, 5)},
    "occupation": "合理的职业",
    "personality_word": "性格词（如开朗、细腻等）",
    "contact_frequency": "见面频率",
    "appear_scenes": ["CAFE", "STREET_WANDERING", "PARK", "FRIEND_HANGOUT"],
    "event_pool": ["invite_hangout", "share_good_news"],
    "pixel_variant": "npc_f_01"
  }},
  {{
    "id": "npc_colleague_a",
    "relation": "同事",
    "name": "一个常见名字",
    "age": {age + random.randint(2, 6)},
    "occupation": "同公司",
    "personality_word": "性格词",
    "contact_frequency": "每天见面",
    "appear_scenes": ["OFFICE_WORKING", "OFFICE_LUNCH"],
    "event_pool": ["lunch_together", "complain_about_work"],
    "pixel_variant": "npc_f_02"
  }},
  {{
    "id": "npc_colleague_b",
    "relation": "同事",
    "name": "一个常见名字",
    "age": {age + random.randint(3, 8)},
    "occupation": "同公司",
    "personality_word": "性格词",
    "contact_frequency": "每天见面",
    "appear_scenes": ["OFFICE_WORKING"],
    "event_pool": ["extra_task_from_boss"],
    "pixel_variant": "npc_m_01"
  }},
  {{
    "id": "npc_mom",
    "relation": "妈妈",
    "name": "不显示",
    "age": {age + random.randint(25, 32)},
    "occupation": "",
    "personality_word": "关心",
    "contact_frequency": "每周视频",
    "appear_scenes": [],
    "event_pool": ["video_call", "send_recipe"],
    "pixel_variant": null
  }},
  {{
    "id": "npc_dad",
    "relation": "爸爸",
    "name": "不显示",
    "age": {age + random.randint(27, 34)},
    "occupation": "",
    "personality_word": "沉稳内敛",
    "contact_frequency": "偶尔视频",
    "appear_scenes": [],
    "event_pool": ["video_call", "send_money"],
    "pixel_variant": null
  }},
  {{
    "id": "npc_roommate",
    "relation": "大学室友",
    "name": "一个{city}常见名字",
    "age": {age},
    "occupation": "合理职业",
    "personality_word": "活泼古怪",
    "contact_frequency": "每月见面",
    "appear_scenes": ["CAFE", "FRIEND_HANGOUT", "STREET_WANDERING"],
    "event_pool": ["invite_hangout", "share_good_news", "catch_up"],
    "pixel_variant": "npc_f_03"
  }},
  {{
    "id": "npc_boss",
    "relation": "直属上司",
    "name": "一个常见名字",
    "age": {age + random.randint(8, 14)},
    "occupation": "合理的职位",
    "personality_word": "干练严厉",
    "contact_frequency": "每天见面",
    "appear_scenes": ["OFFICE_WORKING", "OFFICE_MEETING"],
    "event_pool": ["extra_task_from_boss", "praise_from_boss"],
    "pixel_variant": "npc_m_02"
  }},
  {{
    "id": "npc_neighbor",
    "relation": "邻居",
    "name": "一个常见名字",
    "age": {age + random.randint(0, 3)},
    "occupation": "合理的职业",
    "personality_word": "佛系随和",
    "contact_frequency": "偶尔碰面",
    "appear_scenes": ["HOME_MORNING", "HOME_EVENING", "STREET_WANDERING"],
    "event_pool": ["borrow_thing", "share_good_news"],
    "pixel_variant": "npc_f_04"
  }}
]

只返回JSON数组，不要其他内容。人名使用{city}常见名字风格。age 可以适当微调（±2岁）。"""

    try:
        response = llm.generate(prompt, max_tokens=1500, temperature=0.8, thinking=False)
        response = response.strip()
        if response.startswith("```"):
            lines = response.split("\n")
            response = "\n".join(lines[1:])
            if response.endswith("```"):
                response = response[:-3]
            response = response.strip()
        npcs = _safe_json_loads(response)
        # ── 自动为每个 NPC 补充生日 ──
        from .birthday_engine import auto_generate_birthday
        for npc in npcs:
            if not npc.get("birth_date"):
                personality = npc.get("personality_word", "")
                npc_age = npc.get("age", age + 2)
                bd_info = auto_generate_birthday(personality, npc_age)
                npc["birth_date"] = bd_info["birth_date"]
        return npcs
    except Exception as e:
        print(f"[SimLife] NPC生成失败: {e}")
        return None


def generate_activity_description(
    character_card: dict,
    scene: str,
    scene_label: str,
    today_events_summary: str = "",
    mood: int = 70,
) -> str:
    """生成一条口语化的活动描述"""
    llm = get_llm_client()

    from datetime import datetime
    now = datetime.now()
    weekday_names = ["周一", "周二", "周三", "周四", "周五", "周六", "周日"]

    name = character_card.get("basic", {}).get("name", "")
    occupation = character_card.get("basic", {}).get("occupation", "")

    if mood > 80:
        tone = "语气轻快，有小惊喜细节"
    elif mood >= 60:
        tone = "正常语气，平淡但有质感"
    elif mood >= 40:
        tone = "语气带轻微疲惫感"
    else:
        tone = "语气低落，但不夸张"

    prompt = f"""角色名是"{name}"，职业是{occupation}，现在{weekday_names[now.weekday()]} {now.strftime('%H:%M')}。
她/他刚进入"{scene_label}"状态。
今天发生过的事：{today_events_summary or '暂无'}。
{tone}。
用第三人称写一句话描述这个瞬间，口语化，有细节，不超过30字，不要用感叹号。
只返回描述文字，不要引号或其他内容。"""

    # 注入世界观活动引导
    world_guide = _get_world_guide("activity")
    if world_guide:
        prompt = world_guide + "\n\n" + prompt

    try:
        response = llm.generate(prompt, max_tokens=100, temperature=0.9, thinking=False)
        return response.strip().strip('"').strip('"').strip("'").strip()
    except Exception:
        defaults = {
            "HOME_MORNING": "洗漱完在厨房煮咖啡",
            "COMMUTE_TO_WORK": "在去公司的路上",
            "OFFICE_WORKING": "在工位上做事",
            "OFFICE_MEETING": "在会议室里开会",
            "OFFICE_LUNCH": "出来觅食",
            "COMMUTE_TO_HOME": "下班回家的路上",
            "HOME_EVENING": "在家放松",
            "CAFE": "在咖啡馆坐了一会儿",
            "PARK": "在公园散步",
            "HOME_SLEEPING": "睡着了",
            "HOME_WEEKEND_LAZY": "赖在床上不想起来",
            "HOME_WORKING": "在家对着电脑做事",
            "CAFE_WORKING": "在咖啡馆打开了笔记本",
            "OUTDOOR_WORKING": "在外面忙工作的事",
            "STUDIO_WORKING": "在工作室里忙碌",
            "OVERTIME": "还在加班",
            # 旅行场景
            "AIRPORT": "在机场候机",
            "TOURING": "在景点拍素材",
            "HOTEL": "在酒店整理照片",
            "LOCAL_FOOD": "在吃当地美食",
            "TRAIN_STATION": "在火车站等车",
            "SCENIC_DRIVE": "坐在车上拍窗外风景",
            "RESTAURANT_LOCAL": "在当地餐厅吃饭",
        }
        return defaults.get(scene, "在忙自己的事")


def generate_life_arc(character_card: dict, previous_arc: dict = None) -> dict:
    """
    根据世界观 + 角色信息，LLM 推算一个月级别的人生主线。
    可选传入 previous_arc 作为上一段主线的摘要，保证故事连续性。
    返回字典，可直接用于创建 LifeArc 对象。
    """
    llm = get_llm_client()

    # 防御：character_card 可能是异常类型
    if not isinstance(character_card, dict):
        character_card = {}

    name = character_card.get("basic", {}).get("name", "")
    occupation = character_card.get("basic", {}).get("occupation", "")
    personality = character_card.get("basic", {}).get("personality_traits", [])
    traits_str = "、".join(personality[:3]) if personality else "未设定"
    age = character_card.get("basic", {}).get("age", "")

    # 前情提要：上一段主线的摘要
    prev_hint = ""
    prev_threat_level = 0
    # 如果 previous_arc 是 list（异常数据），取第一个 dict 元素
    if isinstance(previous_arc, list):
        previous_arc = previous_arc[0] if previous_arc and isinstance(previous_arc[0], dict) else None
    if previous_arc and isinstance(previous_arc, dict):
        prev_title = previous_arc.get("title", "")
        prev_desc = previous_arc.get("description", "")
        prev_goal = previous_arc.get("main_goal", "")
        prev_antagonist = previous_arc.get("antagonist", "")
        prev_antagonist_motiv = previous_arc.get("antagonist_motivation", "")
        prev_threat_level = previous_arc.get("threat_level", 1)
        prev_consequences = previous_arc.get("consequences", "")
        prev_threads = previous_arc.get("unresolved_threads", [])
        stages = previous_arc.get("stages", [])
        final_stage = stages[-1] if stages else {}
        final_events = "；".join(final_stage.get("key_events", [])[:3])
        if final_stage.get("description"):
            final_events = final_stage["description"] + "。" + final_events

        prev_hint = f"\n\n【前情提要】\n上一条主线：「{prev_title}」\n大目标：{prev_goal}\n概述：{prev_desc}\n"

        if prev_antagonist:
            prev_hint += f"上一个对手：{prev_antagonist}"
            if prev_antagonist_motiv:
                prev_hint += f"（动机：{prev_antagonist_motiv}）"
            prev_hint += "\n"

        prev_hint += f"结局：{final_events}\n"

        if prev_consequences:
            prev_hint += f"此主线造成的后果：{prev_consequences}\n"

        if prev_threads:
            prev_hint += "未解决的伏笔：\n"
            for t in prev_threads[:5]:
                prev_hint += f"  - {t}\n"

        # 历史归档中的主线轨迹
        try:
            hist_path = Path(__file__).parent.parent / "data" / "life_arc_history.json"
            if hist_path.exists():
                with open(hist_path, "r", encoding="utf-8") as f:
                    history = json.load(f)
                if history:
                    arc_titles = " → ".join([h.get("title", "?") for h in history[-5:]])
                    prev_hint += f"\n角色经历过的主线轨迹：{arc_titles}\n"
                    # 提取历史中的反派
                    past_antagonists = [h.get("antagonist", "") for h in history if h.get("antagonist")]
                    if past_antagonists:
                        prev_hint += f"过去的对手：{'、'.join(past_antagonists[-3:])}\n"
        except Exception:
            pass

    # ── 构建世界观硬约束 ──
    world_setting = None
    try:
        from simlife.worlds.world_manager import load_world_setting
        world_setting = load_world_setting()
    except Exception:
        pass

    world_hard_constraints = ""
    if world_setting and isinstance(world_setting, dict):
        ws = world_setting
        wname = ws.get("world_name", "")
        wtype = ws.get("world_type", "")

        # 力量体系 — 剧情中的成长必须贴合这个体系
        ps = ws.get("power_system", {})
        if ps:
            ps_name = ps.get("name", "")
            ps_desc = ps.get("description", "")[:200]
            levels = ps.get("levels", [])
            level_info = ""
            if levels:
                level_info = "、".join([f"{l.get('name','')}({l.get('description','')[:30] if l.get('description') else ''})" for l in levels[:6]])
            world_hard_constraints += f"\n【力量体系硬约束】体系名称：{ps_name}。{ps_desc}\n等级划分：{level_info}\n角色的成长、技能学习、战斗方式必须严格遵循此体系，不得自行发明其他体系。"

        # 势力 — 反派必须从这些势力中选取或与它们密切相关
        factions = ws.get("factions", [])
        if factions:
            faction_details = []
            for f in factions[:5]:
                fd = f"{f.get('name','')}（类型：{f.get('type','')}，立场：{f.get('alignment','')}，描述：{f.get('description','')[:50] if f.get('description') else ''}）"
                faction_details.append(fd)
            world_hard_constraints += f"\n【势力硬约束】世界观中的主要势力：{'；'.join(faction_details)}\n对抗力量（antagonist）必须来自这些势力之一，或与这些势力有直接关联。不得创建世界观中不存在的新势力作为反派。"

        # 当前局势 — 剧情的起因必须从这里发展
        history = ws.get("history", {})
        if history.get("current_situation"):
            world_hard_constraints += f"\n【局势硬约束】当前局势：{history['current_situation'][:300]}\n剧情的起因必须基于此局势发展，不得忽略当前局势另起炉灶。"

        # 种族 — 角色身份必须匹配
        races = ws.get("races", [])
        if races:
            race_names = "、".join([r.get("name", "") for r in races[:6]])
            world_hard_constraints += f"\n【种族硬约束】可选种族：{race_names}。角色和NPC的种族必须来自这些种族。"

        # 地理 — 赶路目的地必须真实存在于世界观中
        regions = ws.get("geography", {}).get("regions", [])
        if regions:
            region_names = "、".join([r.get("name", "") for r in regions[:8]])
            world_hard_constraints += f"\n【地理硬约束】主要区域：{region_names}。旅行目的地、事件发生地必须使用这些真实区域名，不得自行发明世界观中不存在的地方。"

        # 危险/副本 — 可作为冲突来源
        dangers = ws.get("dangers", {})
        monster_types = dangers.get("monster_types", [])
        dungeons = dangers.get("dungeons", [])
        if monster_types or dungeons:
            danger_info = ""
            if monster_types:
                mt_names = [m.get("name", str(m)) if isinstance(m, dict) else str(m) for m in monster_types[:5]]
                danger_info += f"常见威胁：{'、'.join(mt_names)}"
            if dungeons:
                danger_info += f"；副本：{'、'.join([d.get('name','') for d in dungeons[:5]])}"
            world_hard_constraints += f"\n【危险硬约束】{danger_info}。冲突和危险事件必须使用这些已有的威胁类型和副本，不得自行发明新的怪物种类。"

    # 如果没有完整世界设定，仍注入通用 context
    if not world_hard_constraints:
        world_context = _get_world_context()
        if world_context:
            world_hard_constraints = "\n" + world_context

    prompt = f"""你是人生模拟器的叙事系统。请为角色「{name}」（{occupation}，{age}岁，性格：{traits_str}）规划一段人生主线任务。
{prev_hint}
{world_hard_constraints}

## ⚠️ 世界观一致性要求（最高优先级）

剧情必须严格贴合上述世界观设定：
- 对抗力量必须来自世界观中已有的势力或人物，不得凭空创建世界观中不存在的反派组织
- 角色的技能成长必须遵循世界观的力量体系等级，不得跳级或使用体系外的能力
- 旅行目的地必须使用世界观中已有的区域名称
- 危险和冲突必须使用世界观中已有的威胁类型
- NPC的身份、种族、所属势力必须符合世界观设定
- 如果世界观有「当前局势」，剧情的起因必须基于此局势

## 核心设计原则

1. **目标层级**：主线是一个大目标，每个阶段是一个中目标，每个子目标是小目标。大目标拆解为中目标，中目标拆解为小目标
2. **必须有对抗力量**：每条主线都必须有明确的 antagonist（反派/对抗力量）。没有反派的故事没有紧张感。对抗力量可以是：
   - 具体的反派角色（黑魔法师、腐败的领主、宿敌刺客、野心勃勃的异能者）
   - 组织或势力（暗影教会、盗贼公会、侵略军队、跨国犯罪集团）
   - 自然/超自然威胁（瘟疫、远古封印松动、异变魔兽、异能失控事件）
   - 但必须有自己的动机，不是纯粹的"坏人"，要让玩家理解他们为什么这样做
3. **威胁升级**：如果有前情提要，新主线的威胁等级必须高于上一条（threat_level + 1，最高5）。角色在成长，挑战也必须升级。可以是：
   - 之前的对手回来复仇/升级
   - 前一个事件意外引出了更大的威胁
   - 角色的新身份/新能力引来新的敌人
4. **节奏多变**：不要每天都充满戏剧冲突。有些阶段是缓慢的赶路（可能持续3-10天），有些是紧张的决战（2-3天），有些是日常社交铺垫。张弛有度才是好故事
5. **时长真实**：总时长由故事本身决定，不要刻意压缩或拉长。时间跨度必须符合常识：
   - 赶路旅行：相邻地区3-7天，跨区域10-20天，遥远目的地30-60天
   - 学习技能/修炼：基础技能2-4周，进阶技能1-3个月
   - 收集情报：3-10天，取决于情报的复杂程度
   - 建立信任关系：至少数周的互动
   - 准备一场大型行动：7-15天
   - 一个本地事件主线通常15-30天，远行主线通常40-90天
6. **阶段类型**：每个阶段标注类型，用于控制节奏：
   - travel（旅行赶路）：以移动为主，节奏慢，根据距离持续3-20天
   - preparation（准备）：收集情报、整备装备、修炼提升，持续5-15天（修炼类更长）
   - exploration（探索）：调查未知区域、发现线索，持续3-10天
   - social（社交）：与NPC互动、建立关系、获取帮助，持续5-15天
   - conflict（冲突）：对抗、战斗、危机，持续2-5天
   - climax（高潮）：主线最关键的事件，持续1-3天
   - resolution（收尾）：处理后果、休整、为新冒险埋种子，持续5-10天
7. **子目标**：每个阶段拆出2-4个具体可执行的小目标，让角色每天有事可做。子目标的完成时间也要合理
8. **未解伏笔**：给出2-3个本主线结束后仍未解决的伏笔，为下一条主线埋种子
9. **前情延续**：如果有【前情提要】，新主线必须基于前作的后果和未解伏笔自然发展，不是另起炉灶

## 输出要求

返回 JSON，不要其他内容：
{{
  "title": "主线标题（10-20字）",
  "description": "主线概述（80-150字，说明大目标是什么、为什么要做）",
  "main_goal": "主线大目标（一句话概括最终要达成什么）",
  "antagonist": "对抗力量描述（谁/什么在阻止主角，20-40字）",
  "antagonist_motivation": "对抗力量的动机（为什么这样做，20-40字）",
  "threat_level": {prev_threat_level + 1},
  "duration_days": 30,
  "unresolved_threads": ["伏笔1", "伏笔2", "伏笔3"],
  "consequences": "本主线完成后的后果（如果主角成功了会怎样，如果失败了会怎样，30-60字）",
  "stages": [
    {{
      "name": "阶段名（5-10字）",
      "description": "阶段描述（20-50字）",
      "goal": "本阶段目标（一句话，如：抵达矮人王国、找到失踪的商人）",
      "stage_type": "travel",
      "duration_days": 5,
      "key_events": ["事件1", "事件2", "事件3"],
      "sub_goals": ["小目标1", "小目标2", "小目标3"]
    }}
  ]
}}"""

    # 注入用户对剧情的影响
    story_influence = _get_story_influences()
    if story_influence:
        prompt = prompt + "\n\n" + story_influence

    try:
        response = llm.generate(prompt, max_tokens=2000, temperature=0.85, thinking=False)
        response = response.strip()
        if response.startswith("```"):
            lines = response.split("\n")
            response = "\n".join(lines[1:])
            if response.endswith("```"):
                response = response[:-3]
            response = response.strip()

        # 尝试修复被截断的 JSON：补全未闭合的字符串和括号
        import re as _re
        def _repair_json(s: str) -> str:
            # 提取最外层的 { ... }
            match = _re.search(r'\{[\s\S]*', s)
            if match:
                s = match.group(0)
            # 统计未闭合的括号
            open_curly = s.count('{') - s.count('}')
            open_square = s.count('[') - s.count(']')
            # 检查是否在字符串中间截断（最后一个引号后没有配对）
            # 简单修复：闭合引号
            in_str = False
            escaped = False
            for ch in s:
                if escaped:
                    escaped = False
                    continue
                if ch == '\\':
                    escaped = True
                    continue
                if ch == '"':
                    in_str = not in_str
            if in_str:
                s += '"'
            # 补全括号
            s += ']' * max(0, open_square)
            s += '}' * max(0, open_curly)
            return s

        try:
            result = _safe_json_loads(response)
        except json.JSONDecodeError:
            # 尝试修复
            repaired = _repair_json(response)
            try:
                result = _safe_json_loads(repaired)
            except json.JSONDecodeError:
                # 最终尝试：用正则提取 JSON 对象
                json_match = _re.search(r'\{[\s\S]*\}', response)
                if json_match:
                    repaired2 = _repair_json(json_match.group(0))
                    result = _safe_json_loads(repaired2)
                else:
                    raise

        # 如果 LLM 返回数组而非对象，取第一个元素
        if isinstance(result, list):
            if len(result) == 0:
                return _default_life_arc(name)
            result = result[0] if isinstance(result[0], dict) else {}

        if not isinstance(result, dict):
            return _default_life_arc(name)

        # 规范化
        stages_raw = result.get("stages", [])
        total_days = 0
        stages = []
        for s in stages_raw:
            if not isinstance(s, dict):
                continue
            dur = int(s.get("duration_days", 5))
            dur = max(2, min(60, dur))  # 远行主线阶段可达60天
            total_days += dur
            stages.append({
                "name": str(s.get("name", "阶段")),
                "description": str(s.get("description", "")),
                "goal": str(s.get("goal", "")),
                "stage_type": str(s.get("stage_type", "exploration")),
                "duration_days": dur,
                "status": "pending",
                "key_events": [str(e) for e in s.get("key_events", [])[:5]],
                "sub_goals": [str(g) for g in s.get("sub_goals", [])[:4]],
            })

        if not stages:
            return _default_life_arc(name)

        # 激活第一个阶段
        stages[0]["status"] = "active"

        # 威胁等级递增，上限5
        threat_level = int(result.get("threat_level", prev_threat_level + 1))
        threat_level = max(1, min(5, threat_level))

        return {
            "title": str(result.get("title", "日常冒险")),
            "description": str(result.get("description", "")),
            "main_goal": str(result.get("main_goal", "")),
            "antagonist": str(result.get("antagonist", "")),
            "antagonist_motivation": str(result.get("antagonist_motivation", "")),
            "threat_level": threat_level,
            "duration_days": total_days,
            "unresolved_threads": [str(t) for t in result.get("unresolved_threads", [])[:5]],
            "consequences": str(result.get("consequences", "")),
            "stages": stages,
        }

    except Exception as e:
        import traceback
        print(f"[SimLife] 主线生成失败: {e}")
        traceback.print_exc()
        return _default_life_arc(name)


def _default_life_arc(name: str = "角色") -> dict:
    """主线生成失败时的默认值"""
    return {
        "title": "暗影试炼",
        "description": f"{name}发现附近森林的魔兽异常暴动，调查后发现是暗影势力的阴谋",
        "main_goal": "调查并阻止暗影势力的阴谋",
        "antagonist": "暗影教派的残余势力",
        "antagonist_motivation": "试图解封沉睡在地下的暗影魔物",
        "threat_level": 1,
        "duration_days": 30,
        "unresolved_threads": ["暗影教派的真正首领仍未现身", "地下封印的完整结构尚不清楚"],
        "consequences": "如果成功，暗影教派的这一据点被清除；如果失败，暗影魔物可能被释放，周边村庄将遭殃",
        "stages": [
            {"name": "异常初现", "description": "注意到森林魔兽的异常行为", "goal": "收集异常情报", "stage_type": "exploration", "duration_days": 5, "status": "active", "key_events": ["发现异常魔兽", "询问村民", "找到线索"], "sub_goals": ["调查三起魔兽袭击事件", "找到目击者", "确定异常源头方向"]},
            {"name": "深入调查", "description": "进入森林深处调查真相", "goal": "找到暗影教派的据点", "stage_type": "exploration", "duration_days": 7, "status": "pending", "key_events": ["追踪魔兽足迹", "发现祭坛遗迹", "遭遇教徒"], "sub_goals": ["追踪到森林深处", "发现教派的祭坛", "活捉一名教徒审问"]},
            {"name": "备战准备", "description": "回去整备并寻求帮助", "goal": "做好突袭准备", "stage_type": "preparation", "duration_days": 5, "status": "pending", "key_events": ["采购药剂", "招募帮手", "制定计划"], "sub_goals": ["准备解毒药剂", "找到一个帮手", "制定突袭计划"]},
            {"name": "突袭据点", "description": "攻击暗影教派的据点", "goal": "摧毁教派的祭坛", "stage_type": "climax", "duration_days": 5, "status": "pending", "key_events": ["潜入据点", "与守卫战斗", "摧毁祭坛"], "sub_goals": ["潜入不被发现", "击败守卫头目", "摧毁祭坛核心"]},
            {"name": "战后收尾", "description": "处理后续并休整", "goal": "消化收获，警惕未来", "stage_type": "resolution", "duration_days": 8, "status": "pending", "key_events": ["审问俘虏", "整理战利品", "向村庄报告"], "sub_goals": ["审问俘虏获取情报", "整理战利品", "恢复伤势"]},
        ],
    }


def generate_day_plan(
    character_card: dict,
    mood: int = 70,
    yesterday_summary: str = "",
    arc_hint: str = "",
    cast: list = None,
    recent_story_context: str = "",
) -> list:
    """
    为非现代世界生成一天的大纲计划（LLM 一次调用，生成全天安排）。
    返回列表：[{"time":"07:00","scene":"房间","label":"起床","activity":"...","mood_delta":0,"npc":"npc_id或空"}, ...]
    通常 6-10 个节点，覆盖一天的作息。
    """
    from datetime import datetime

    llm = get_llm_client()
    now = datetime.now()
    weekday_names = ["周一", "周二", "周三", "周四", "周五", "周六", "周日"]

    name = character_card.get("basic", {}).get("name", "")
    occupation = character_card.get("basic", {}).get("occupation", "")
    personality = character_card.get("basic", {}).get("personality_traits", [])
    traits_str = "、".join(personality[:3]) if personality else "未设定"

    summary_hint = f"\n昨天的经历：{yesterday_summary}" if yesterday_summary else ""
    arc_hint_text = f"\n\n{arc_hint}" if arc_hint else ""

    # NPC卡司提示
    cast_hint = ""
    if cast:
        npc_brief = "\n".join([f"- {c['name']}（{c['role']}，{c['personality']}）" for c in cast])
        cast_hint = f"\n\n可用NPC卡司：\n{npc_brief}"

    prompt = f"""你是人生模拟器。请为角色「{name}」（{occupation}，性格：{traits_str}）安排今天一整天的大纲计划。

今天是{weekday_names[now.weekday()]}，当前心情{mood}/100。{summary_hint}{arc_hint_text}{cast_hint}

要求：
1. 生成 8-10 个时间节点，从起床到入睡，均匀分布
2. 每个节点包含：time(HH:MM)、scene(2-4字场景名)、label(4-8字标签)、activity(15-30字简短描述)、mood_delta(-5到+5)、npc(可选，NPC的id或空字符串)
3. 活动要符合世界观设定，围绕当前阶段目标推进
4. 不要用感叹号
5. activity 要精简概括，不要展开细节，细节会在到时间后按需展开
6. 一天中至少 1-2 个节点涉及NPC互动

## 时间真实性要求
- 学习技能不能一天速成，如果今天是"修炼/学习"类活动，只能写"开始练习某某技能"或"继续练习某某技能（第X天）"，不要写"学会了"
- 一天的活动安排要符合正常人的精力：不可能从早到晚全在修炼或战斗，要有休息、用餐、闲聊的时间
- travel阶段如果需要赶远路，一天的时间大部分在旅途上，不要安排太多额外事件
- 如果角色在准备阶段（preparation），情报收集、装备筹备等活动要逐步推进，不要一天搞定所有准备

## 节奏要求
- 如果当前阶段是"travel"类型（赶路），大半天应该都在旅途上，不要安排太多事件，赶路本身就是内容
- 如果是"preparation"类型，安排收集情报、采购、修炼等日常准备活动
- 如果是"social"类型，多安排与NPC的互动场景
- 如果是"conflict/climax"类型，安排紧张的事件，但也要有战前准备和战后休整
- 如果是"resolution"类型，节奏要慢，安排整理、反思、休整
- 不要每天都安排大事。有些天就是平淡的日常，这很重要

## 子目标
- 如果提示中给了子目标，今天安排1-2个可以推进的活动，不要一天全做完
- 子目标的推进要自然融入日常，不要生硬地"完成子目标"

返回 JSON 数组，不要其他内容：
[{{"time":"07:00","scene":"房间","label":"晨起","activity":"{name}醒来，简单梳洗",  "mood_delta":1,"npc":""}}, ...]"""

    # 注入世界观引导
    world_context = _get_world_context()
    if world_context:
        prompt = world_context + "\n\n" + prompt
    # 注入用户对剧情的影响
    story_influence = _get_story_influences()
    if story_influence:
        prompt = prompt + "\n\n" + story_influence
    # 注入近期剧情回顾（存档历史）
    if recent_story_context:
        prompt = prompt + "\n\n" + recent_story_context

    try:
        response = llm.generate(prompt, max_tokens=800, temperature=0.85,
                                 response_format={"type": "json_object"}, thinking=False)
        response = response.strip()
        if response.startswith("```"):
            lines = response.split("\n")
            response = "\n".join(lines[1:])
            if response.endswith("```"):
                response = response[:-3]
            response = response.strip()

        plan = _safe_json_loads(response)
        if not isinstance(plan, list) or len(plan) == 0:
            raise ValueError("空列表")

        # 验证并规范化
        valid_plan = []
        for item in plan:
            if not isinstance(item, dict):
                continue
            valid_plan.append({
                "time": str(item.get("time", "08:00")),
                "scene": str(item.get("scene", "日常")),
                "label": str(item.get("label", "")),
                "activity": str(item.get("activity", "")),
                "mood_delta": int(item.get("mood_delta", 0)),
                "npc": str(item.get("npc", "")),
                "expanded": None,  # 小说展开文本，按需生成
            })
        return valid_plan if valid_plan else _default_day_plan(name)

    except Exception as e:
        print(f"[SimLife] 全天计划 JSON 解析失败，尝试修复: {e}")
        # 尝试修复常见 JSON 格式错误
        try:
            import re as _re
            fixed = response

            # 1. 用正则提取 JSON 数组部分（LLM 可能在首尾附加了其他文本）
            array_match = _re.search(r'\[[\s\S]*\]', fixed)
            if array_match:
                fixed = array_match.group(0)
            # 2. 如果以 , 结尾，去掉
            fixed = _re.sub(r',\s*$', '', fixed.strip())
            # 3. 修复未闭合的引号（Unterminated string）
            in_string = False
            escape_next = False
            for ch in fixed:
                if escape_next:
                    escape_next = False
                    continue
                if ch == '\\':
                    escape_next = True
                    continue
                if ch == '"':
                    in_string = not in_string
            if in_string:
                fixed += '"'
            # 4. 补全最外层的 ] 或 }（LLM 经常截断）
            open_brackets = fixed.count('[') + fixed.count('{')
            close_brackets = fixed.count(']') + fixed.count('}')
            fixed += ']' * (open_brackets - close_brackets)
            # 5. 尝试用 rjson（对引号缺失更宽容）
            try:
                import rjson
                plan = rjson.loads(fixed)
            except ImportError:
                plan = json.loads(fixed)
            if isinstance(plan, list) and len(plan) > 0:
                valid_plan = []
                for item in plan:
                    if not isinstance(item, dict):
                        continue
                    valid_plan.append({
                        "time": str(item.get("time", "08:00")),
                        "scene": str(item.get("scene", "日常")),
                        "label": str(item.get("label", "")),
                        "activity": str(item.get("activity", "")),
                        "mood_delta": int(item.get("mood_delta", 0)),
                        "npc": str(item.get("npc", "")),
                        "expanded": None,
                    })
                if valid_plan:
                    print(f"[SimLife] JSON 修复成功，得到 {len(valid_plan)} 个节点")
                    return valid_plan
        except Exception as e2:
            print(f"[SimLife] JSON 修复也失败: {e2}")

        # 终极兜底：用正则逐字段提取每个 JSON 对象
        try:
            import re as _re
            objects = _re.findall(r'\{[^{}]*\}', response)
            if objects:
                valid_plan = []
                for obj_str in objects:
                    try:
                        key_values = {}
                        # 提取 mood_delta（数字类型）
                        m = _re.search(r'"mood_delta"\s*:\s*(-?\d+)', obj_str)
                        if m:
                            key_values["mood_delta"] = int(m.group(1))
                        # 提取字符串字段
                        for key in ("time", "scene", "label", "activity", "npc"):
                            m = _re.search(rf'"{key}"\s*:\s*"([^"]*)"', obj_str)
                            if m:
                                key_values[key] = m.group(1)
                        if "time" in key_values and "scene" in key_values:
                            valid_plan.append({
                                "time": key_values.get("time", "08:00"),
                                "scene": key_values.get("scene", "日常"),
                                "label": key_values.get("label", ""),
                                "activity": key_values.get("activity", ""),
                                "mood_delta": int(key_values.get("mood_delta", 0)),
                                "npc": key_values.get("npc", ""),
                                "expanded": None,
                            })
                    except Exception:
                        continue
                if valid_plan:
                    print(f"[SimLife] 正则提取修复成功，得到 {len(valid_plan)} 个节点")
                    return valid_plan
        except Exception:
            pass

        print(f"[SimLife] 全天计划生成失败，使用默认计划")
        return _default_day_plan(name)


def _default_day_plan(name: str = "角色") -> list:
    """生成失败时的默认计划"""
    return [
        {"time": "07:00", "scene": "房间", "label": "起床", "activity": f"{name}从睡梦中醒来", "mood_delta": 1},
        {"time": "08:00", "scene": "日常", "label": "早餐", "activity": f"{name}简单吃了些东西", "mood_delta": 2},
        {"time": "09:00", "scene": "工作", "label": "开始工作", "activity": f"{name}开始了一天的工作", "mood_delta": 0},
        {"time": "12:00", "scene": "日常", "label": "午餐", "activity": f"{name}找了个地方吃饭休息", "mood_delta": 2},
        {"time": "14:00", "scene": "工作", "label": "下午工作", "activity": f"{name}继续忙碌着", "mood_delta": -1},
        {"time": "18:00", "scene": "日常", "label": "晚餐", "activity": f"{name}吃过晚饭，放松下来", "mood_delta": 3},
        {"time": "20:00", "scene": "休闲", "label": "晚间休闲", "activity": f"{name}享受着属于自己的时光", "mood_delta": 2},
        {"time": "22:00", "scene": "房间", "label": "入睡", "activity": f"{name}准备休息了", "mood_delta": 1},
    ]


def generate_story_cast(character_card: dict, arc: dict = None, existing_cast: list = None) -> list:
    """
    为非现代世界生成剧情NPC卡司（3-5个角色）。
    如果传入 arc，会根据主线反派设计加入对应阵营的NPC。
    如果传入 existing_cast，保留部分老NPC以维持关系连续性。
    """
    llm = get_llm_client()

    name = character_card.get("basic", {}).get("name", "")
    occupation = character_card.get("basic", {}).get("occupation", "")
    age = character_card.get("basic", {}).get("age", 24)
    personality = character_card.get("basic", {}).get("personality_traits", [])
    traits_str = "、".join(personality[:3]) if personality else "未设定"

    # 主线反派信息
    arc_hint = ""
    if arc:
        antagonist = arc.get("antagonist", "")
        antagonist_motiv = arc.get("antagonist_motivation", "")
        arc_title = arc.get("title", "")
        arc_goal = arc.get("main_goal", "")
        arc_hint = f"\n当前主线：「{arc_title}」\n主线目标：{arc_goal}\n"
        if antagonist:
            arc_hint += f"对抗力量：{antagonist}"
            if antagonist_motiv:
                arc_hint += f"（动机：{antagonist_motiv}）"
            arc_hint += "\n卡司中必须包含1-2个与对抗力量相关的NPC（可以是反派阵营的人、被反派胁迫的人、或反对反派的盟友）\n"

    # 老NPC信息（保持关系连续性）
    old_cast_hint = ""
    if existing_cast:
        old_brief = "\n".join([f"- {c.get('name', '?')}（{c.get('role', '?')}，信任度{c.get('trust', 50)}）" for c in existing_cast[:5]])
        old_cast_hint = f"\n\n角色已有的社交关系：\n{old_brief}\n可以保留1-2个关系最深的老面孔，其余换新。\n"

    # 注入世界观硬约束（NPC种族、势力必须符合世界观）
    world_setting = None
    try:
        from simlife.worlds.world_manager import load_world_setting
        world_setting = load_world_setting()
    except Exception:
        pass

    ws_constraints = ""
    if world_setting:
        races = world_setting.get("races", [])
        factions = world_setting.get("factions", [])
        if races:
            ws_constraints += f"\n可用种族：{'、'.join([r.get('name','') for r in races[:6]])}"
        if factions:
            faction_info = "；".join([f"{f.get('name','')}（{f.get('type','')}）" for f in factions[:5]])
            ws_constraints += f"\n已有势力：{faction_info}\nNPC的所属势力必须来自这些已有势力。"
        ws_constraints = "\n【世界观约束】" + ws_constraints

    prompt = f"""你是人生模拟器的叙事系统。请为角色「{name}」（{occupation}，{age}岁，性格：{traits_str}）生成一组剧情NPC卡司。{arc_hint}{old_cast_hint}{ws_constraints}

要求：
1. 生成 4-6 个NPC，他们将在剧情中反复出现
2. NPC类型要多样：同伴、对手、导师、神秘人、交易伙伴等
3. 如果有当前主线，必须包含1-2个与对抗力量相关的NPC
4. 每个NPC要有独特的性格和说话风格，让对话有辨识度
5. 每个NPC要有一个秘密或隐藏身份，为后续剧情埋伏笔
6. NPC要完全符合世界观设定，种族和势力必须来自世界观中已有的
7. 如果有已有社交关系，保留1-2个老面孔，维持关系连续性

返回 JSON 数组，不要其他内容：
[
  {{
    "id": "npc_角色英文id",
    "name": "角色名",
    "role": "在故事中的角色（如：冒险同伴、图书馆管理员、对头、导师的旧友等）",
    "personality": "性格描述（30字以内）",
    "appearance": "外貌描述（30字以内）",
    "secret": "一个秘密或隐藏身份（20字以内）",
    "voice_style": "说话风格（15字以内，如：喜欢用反问句、说话慢条斯理、口头禅是什么等）",
    "first_encounter": "与主角初次相遇的场景描述（30字以内）"
  }}
]"""

    world_context = _get_world_context()
    if world_context:
        prompt = world_context + "\n\n" + prompt
    story_influence = _get_story_influences()
    if story_influence:
        prompt = prompt + "\n\n" + story_influence

    try:
        response = llm.generate(prompt, max_tokens=1500, temperature=0.85, thinking=False)
        response = response.strip()
        if response.startswith("```"):
            lines = response.split("\n")
            response = "\n".join(lines[1:])
            if response.endswith("```"):
                response = response[:-3]
            response = response.strip()

        cast = _safe_json_loads(response)
        if not isinstance(cast, list) or len(cast) == 0:
            return _default_story_cast(name)

        valid_cast = []
        for item in cast:
            if not isinstance(item, dict):
                continue
            valid_cast.append({
                "id": str(item.get("id", "")),
                "name": str(item.get("name", "")),
                "role": str(item.get("role", "")),
                "personality": str(item.get("personality", "")),
                "appearance": str(item.get("appearance", "")),
                "secret": str(item.get("secret", "")),
                "voice_style": str(item.get("voice_style", "")),
                "first_encounter": str(item.get("first_encounter", "")),
                "trust": 50,       # 初始信任度 0-100
                "encountered": False,
            })
        return valid_cast if valid_cast else _default_story_cast(name)
    except Exception as e:
        print(f"[SimLife] NPC卡司生成失败: {e}")
        return _default_story_cast(name)


def _default_story_cast(name: str = "角色") -> list:
    """卡司生成失败时的默认值"""
    return [
        {"id": "npc_companion", "name": "旅行者", "role": "偶然相遇的同行者",
         "personality": "话多但心善", "appearance": "穿着斗篷看不清面容",
         "secret": "其实是在逃亡", "voice_style": "喜欢用夸张的比喻",
         "first_encounter": "在路边休息时被搭话", "trust": 50, "encountered": False},
        {"id": "npc_mentor", "name": "老者", "role": "神秘的引导者",
         "personality": "沉默寡言但关键时刻指点迷津", "appearance": "白发苍苍，眼神深邃",
         "secret": "与主角的导师有旧交", "voice_style": "说话简短有力",
         "first_encounter": "在图书馆角落偶遇", "trust": 50, "encountered": False},
        {"id": "npc_rival", "name": "竞争者", "role": "目标相同的对手",
         "personality": "表面友善内心算计", "appearance": "衣着整洁，面带微笑",
         "secret": "为某个组织效力", "voice_style": "语气温和但暗藏锋芒",
         "first_encounter": "在任务发布处争抢同一个委托", "trust": 30, "encountered": False},
    ]


def expand_node(character_card: dict, node: dict, cast: list = None,
                arc_context: str = "", prev_nodes: list = None) -> str:
    """
    将 day_plan 的一个节点展开为 200-500 字的小说段落。
    包含场景描写、动作细节、内心独白、NPC对话。
    """
    llm = get_llm_client()

    name = character_card.get("basic", {}).get("name", "")
    occupation = character_card.get("basic", {}).get("occupation", "")

    # 构建 NPC 上下文
    cast_info = ""
    if cast and node.get("npc"):
        npc_id = node.get("npc", "")
        for c in cast:
            if c.get("id") == npc_id:
                cast_info = (
                    f"\n互动NPC：{c['name']}（{c['role']}）\n"
                    f"性格：{c['personality']}\n"
                    f"说话风格：{c['voice_style']}\n"
                    f"秘密：{c['secret']}"
                )
                break
        if not cast_info and cast:
            # 如果没找到具体NPC，把所有卡司简要列出
            brief = "; ".join([f"{c['name']}({c['role']})" for c in cast[:4]])
            cast_info = f"\n可用NPC：{brief}"

    # 构建上文衔接
    prev_context = ""
    if prev_nodes and len(prev_nodes) > 0:
        last = prev_nodes[-1]
        prev_context = f"\n上一个节点：{last.get('time', '')} {last.get('label', '')} - {last.get('activity', '')}"

    arc_hint = f"\n\n{arc_context}" if arc_context else ""

    prompt = f"""你是人生模拟器的小说叙事系统。请将以下日程节点展开为一段生动的小说段落。

角色：{name}（{occupation}）
当前节点：{node.get('time', '')} {node.get('label', '')} - {node.get('scene', '')}
活动概要：{node.get('activity', '')}{cast_info}{prev_context}{arc_hint}

写作要求：
1. 字数 200-500 字
2. 包含场景描写（环境、氛围、五感）
3. 包含动作细节（微表情、小动作）
4. 如果有互动NPC，必须包含对话（要有性格辨识度）
5. 可以包含角色内心独白
6. 第三人称叙事，语气自然流畅
7. 不要用感叹号
8. 严格符合世界观设定

只返回小说正文，不要其他内容。"""

    world_context = _get_world_context()
    if world_context:
        prompt = world_context + "\n\n" + prompt
    story_influence = _get_story_influences()
    if story_influence:
        prompt = prompt + "\n\n" + story_influence

    try:
        response = llm.generate(prompt, max_tokens=600, temperature=0.9, thinking=False)
        return response.strip()
    except Exception as e:
        print(f"[SimLife] 节点展开失败: {e}")
        return node.get("activity", "")


def generate_future_events(
    character_card: dict,
    recent_events: list,
    days: int = 3,
) -> list:
    """生成未来N天的随机事件队列"""
    llm = get_llm_client()

    name = character_card.get("basic", {}).get("name", "")
    occupation = character_card.get("basic", {}).get("occupation", "")
    work_style = character_card.get("basic", {}).get("work_style", "office")
    recent = "、".join([e.get("label", "") for e in recent_events[-5:]]) if recent_events else "暂无"

    style_hint = ""
    if work_style == "freelance":
        style_hint = "她是自由职业者，事件可能涉及找灵感、客户沟通、作品创作、自我提升等。"
    elif work_style == "student":
        style_hint = "她是学生，事件可能涉及考试、社团、作业、同学社交等。"
    elif work_style == "travel":
        style_hint = "她是旅行博主，事件可能涉及航班变化、拍摄素材、当地见闻、品牌合作、粉丝互动等。"
    else:
        style_hint = "她是上班族，事件可能涉及工作项目、同事关系、加班、通勤等。"

    prompt = f"""角色"{name}"，{occupation}。最近发生过：{recent}。
{style_hint}
帮她/他生成接下来{days}天可能发生的生活小事，
每天0-2条，带发生时间段（如"19:00-20:00"）和心情影响值（-30到+30）。
返回JSON数组格式：
[
  {{"event_id": "自定义英文id", "label": "事件描述", "scheduled_date": "YYYY-MM-DD", "scheduled_time_range": "HH:MM-HH:MM", "mood_delta": 10, "source": "llm_generated"}}
]
从明天开始。只返回JSON数组。"""

    # 注入世界观事件引导
    world_guide = _get_world_guide("event")
    if world_guide:
        prompt = world_guide + "\n\n" + prompt

    try:
        from datetime import datetime, timedelta
        response = llm.generate(prompt, max_tokens=1000, temperature=0.8, thinking=False)
        response = response.strip()
        if response.startswith("```"):
            lines = response.split("\n")
            response = "\n".join(lines[1:])
            if response.endswith("```"):
                response = response[:-3]
            response = response.strip()
        events = _safe_json_loads(response)
        # 如果返回的是 dict 而非 list，尝试提取
        if isinstance(events, dict):
            events = events.get("events", events.get("event_list", [events]))
        if not isinstance(events, list):
            events = [events]

        tomorrow = (datetime.now() + timedelta(days=1)).date()
        for i, evt in enumerate(events):
            date_str = evt.get("scheduled_date", "")
            try:
                d = __import__("datetime").date.fromisoformat(date_str)
            except Exception:
                d = tomorrow + timedelta(days=i // 2)

        return events
    except Exception as e:
        print(f"[SimLife] 未来事件生成失败: {e}")
        return []
