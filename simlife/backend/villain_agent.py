"""
反派代理（Villain Agent）

定位：故事 Agent 的“补充条款”，只负责反派人物/势力此刻想什么、会做什么，
不写正文、不直接改世界。故事 Agent 拿到决策后负责叙述。

核心职责：
1. 从世界设定里为势力/世界BOSS建立“反派档案”（目标、底线、已知、行动史）
2. 玩家击杀某势力成员后，做势力联动：全势力敌对、通缉等级、悬赏、追杀死线
3. 在叙事前生成一条结构化“反派动向”，注入 StoryAgent 的 prompt
4. 规则校验：决策只能写白名单效果，避免 LLM 凭叙事改世界
"""
import json
import random
import re
from typing import Dict, List, Optional

from simlife.backend.world_map import world_boss_region_ids


# 击杀重要人物会额外提高通缉等级
_IMPORTANT_ROLE_KEYWORDS = (
    "帮主", "掌门", "宗主", "教主", "长老", "堂主", "护法", "舵主",
    "首领", "头目", "当家", "会长", "城主", "统领", "大弟子",
)

_STANCES = ("试探", "施压", "交易", "追杀", "撤退", "隐忍")

# 决策允许的副作用（白名单）
_EFFECT_TYPES = ("relationship_delta", "bounty_delta", "spawn_hunters")


def _to_int(value, default: int = 0) -> int:
    try:
        if value is None or isinstance(value, bool):
            return default
        return int(value)
    except (TypeError, ValueError):
        return default


def _today(state: Dict) -> int:
    return max(1, _to_int(state.get("play_time_days", 1), 1))


def _slug(text) -> str:
    s = str(text or "").strip().lower()
    s = re.sub(r"[^0-9a-z\u4e00-\u9fff]+", "_", s).strip("_")
    return s or "faction"


def ensure_state(state: Dict, world_setting: Optional[Dict] = None) -> Dict:
    """确保反派代理的持久化结构存在，并按世界设定播种档案（幂等）。"""
    va = state.setdefault("villain_agent", {})
    va.setdefault("profiles", {})
    va.setdefault("faction_relations", {})
    va.setdefault("crimes", [])
    va.setdefault("runtime", {})
    va.setdefault("alerts", [])
    va["runtime"].setdefault("decisions", {})
    if world_setting:
        _seed_profiles(va, world_setting)
    return va


def _seed_profiles(va: Dict, world_setting: Dict) -> None:
    """从世界设定播种势力/世界BOSS档案。纯数据，不调 LLM。"""
    profiles = va["profiles"]
    for f in (world_setting.get("factions") or []):
        if not isinstance(f, dict):
            continue
        name = str(f.get("name") or "").strip()
        if not name:
            continue
        pid = str(f.get("id") or "").strip() or _slug(name)
        if pid in profiles:
            continue
        goal = str(f.get("goal") or f.get("creed") or f.get("description") or "")[:200]
        profiles[pid] = {
            "id": pid,
            "name": name,
            "kind": "faction",
            "goal": goal,
            "resources": _str_list(f.get("resources"), 4),
            "secrets": _str_list(f.get("secrets"), 3),
            "red_lines": _str_list(f.get("red_lines"), 3),
            "stage": 0,
            "status": "neutral",
            "last_action": "",
            "last_action_day": 0,
            "history": [],
        }

    for boss in ((world_setting.get("dangers") or {}).get("world_bosses") or []):
        if not isinstance(boss, dict):
            continue
        name = str(boss.get("name") or "").strip()
        if not name:
            continue
        bid, region_ids = world_boss_region_ids(boss)
        if bid in profiles:
            continue
        profiles[bid] = {
            "id": bid,
            "name": name,
            "kind": "boss",
            "goal": str(boss.get("goal") or boss.get("description") or boss.get("title") or "")[:200],
            "resources": _str_list(boss.get("resources"), 4),
            "secrets": _str_list(boss.get("secrets"), 3),
            "red_lines": _str_list(boss.get("red_lines"), 3),
            "stage": 0,
            "status": "active",
            "last_action": "",
            "last_action_day": 0,
            "history": [],
            "region_ids": region_ids,
        }


def _str_list(value, limit: int) -> List[str]:
    if isinstance(value, list):
        return [str(v).strip()[:120] for v in value if str(v or "").strip()][:limit]
    if isinstance(value, str) and value.strip():
        return [value.strip()[:120]]
    return []


def _resolve_faction(state: Dict, raw_faction) -> Optional[str]:
    """把 NPC 的 faction（可能是 id 或中文名）解析成档案 key。"""
    raw = str(raw_faction or "").strip()
    if not raw:
        return None
    va = ensure_state(state)
    for pid, p in va["profiles"].items():
        if p.get("kind") != "faction":
            continue
        if raw == pid or raw == p.get("name"):
            return pid
    raw_slug = _slug(raw)
    for pid, p in va["profiles"].items():
        if p.get("kind") != "faction":
            continue
        if raw_slug == pid or raw_slug == _slug(p.get("name")):
            return pid
    return None


def _is_town_region(region_type) -> bool:
    """兼容英文类型与 LLM 生成的中文类型（城镇/水乡区域/大都城…）。"""
    s = str(region_type or "").strip().lower()
    if s in ("town", "mixed_city", "race_capital", "city"):
        return True
    return any(k in s for k in ("城", "镇", "村", "都", "市", "集", "驿"))


def _blocks_pursuit(region_type) -> bool:
    """BOSS巢穴/秘境/墓穴里不触发“当街追杀”，保留这些区域的神秘感。"""
    s = str(region_type or "").strip().lower()
    if s in ("boss_lair", "secret", "dungeon"):
        return True
    return any(k in s for k in ("巢穴", "禁地", "秘境", "地宫", "墓", "洞窟"))


def _current_region_info(state: Dict) -> Dict:
    wm = state.get("world_map") or {}
    rid = wm.get("current_region_id") or ""
    region = (wm.get("regions") or {}).get(rid) or {}
    return {"region_id": rid, "name": region.get("name", ""),
            "region_type": region.get("region_type", "wild"),
            "world_boss_id": region.get("world_boss_id"),
            "factions": region.get("factions") or []}


def on_npc_killed(state: Dict, victim, killer: str = "玩家", world_setting: Optional[Dict] = None) -> Dict:
    """玩家/队伍杀死一个有势力的 NPC 后，触发整个势力的联动反应。

    返回 {"faction": 名称, "wanted": 通缉等级, "members": 受影响人数, "bounty": 悬赏金}
    """
    def _get(obj, key, default=None):
        if isinstance(obj, dict):
            return obj.get(key, default)
        return getattr(obj, key, default)

    va = ensure_state(state, world_setting)
    victim_name = str(_get(victim, "name", "无名者"))
    victim_role = str(_get(victim, "role", ""))
    raw_faction = _get(victim, "faction", "")
    fid = _resolve_faction(state, raw_faction)
    day = _today(state)

    # 即便没有匹配到势力档案，也记录一条凶案，供后续追查/叙事使用
    region = _current_region_info(state)
    crime = {
        "day": day, "victim": victim_name, "role": victim_role,
        "faction": raw_faction or "", "killer": killer,
        "region": region.get("name", ""), "region_id": region.get("region_id", ""),
    }
    va["crimes"].append(crime)
    va["crimes"] = va["crimes"][-20:]

    if not fid:
        return {"faction": str(raw_faction or ""), "wanted": 0, "members": 0, "bounty": 0}

    profile = va["profiles"][fid]
    important = any(k in victim_role for k in _IMPORTANT_ROLE_KEYWORDS)
    witnesses = _count_witnesses(state, raw_faction, victim_name)
    wanted_add = 1 + (1 if important else 0) + (1 if witnesses >= 2 else 0)
    if _is_town_region(region.get("region_type")):
        wanted_add += 1

    rel = va["faction_relations"].setdefault(fid, {
        "faction": profile.get("name", fid),
        "status": "neutral", "wanted": 0, "bounty": 0,
        "killed_members": [], "last_event": "", "next_pursuit_day": day,
    })
    rel["status"] = "hostile"
    rel["wanted"] = max(1, min(5, _to_int(rel.get("wanted")) + wanted_add))
    rel["bounty"] = _to_int(rel.get("bounty")) + 50 * rel["wanted"] + (100 if important else 0)
    rel["killed_members"] = (rel.get("killed_members") or [])[-6:] + [victim_name]
    rel["last_event"] = f"成员{victim_name}（{victim_role or '身份不明'}）被{killer}杀害"
    rel["next_pursuit_day"] = day  # 下一次行动就可能被找上门
    rel["pursuit_faction"] = profile.get("name", fid)

    # 势力内所有活着的成员一起翻脸（按 id/中文名/短横线别名都匹配）
    members = _apply_faction_hostility(
        state, raw_faction, -40, fear_add=10,
        faction_name=profile.get("name", ""), floor=-50,
    )
    profile["status"] = "hostile"
    profile["goal"] = f"为{victim_name}复仇，追杀凶手{killer}"
    profile["stage"] = max(1, _to_int(profile.get("stage")))
    profile["last_action"] = f"全帮通缉凶手（{victim_name}之死）"
    profile["last_action_day"] = day

    alert = (f"{rel['faction']}已将你列为仇敌：通缉{rel['wanted']}级，"
             f"悬赏{rel['bounty']}金。他们不会善罢甘休。")
    va["alerts"].append({"day": day, "text": alert})
    va["alerts"] = va["alerts"][-8:]

    return {"faction": rel["faction"], "wanted": rel["wanted"],
            "members": members, "bounty": rel["bounty"]}


def _count_witnesses(state: Dict, faction_raw, victim_name: str) -> int:
    npcs = ((state.get("npc_system") or {}).get("npcs") or {})
    raw = str(faction_raw or "").strip().lower()
    aliases = _faction_aliases(raw)
    count = 0
    for n in npcs.values():
        if not isinstance(n, dict) or not n.get("alive", True):
            continue
        if str(n.get("name", "")) == victim_name:
            continue
        if _npc_in_aliases(n.get("faction"), aliases):
            count += 1
    return count


def _faction_aliases(raw, faction_name: str = "") -> set:
    out = set()
    for v in (raw, faction_name):
        s = str(v or "").strip()
        if not s:
            continue
        out.add(s.lower())
        out.add(_slug(s))
    return out


def _npc_in_aliases(npc_faction, aliases: set) -> bool:
    s = str(npc_faction or "").strip()
    if not s:
        return False
    return s.lower() in aliases or _slug(s) in aliases


def _apply_faction_hostility(state: Dict, faction_raw, delta: int,
                             fear_add: int = 0, faction_name: str = "",
                             floor: int = 100) -> int:
    """让同势力所有活着的 NPC 对玩家关系下降（返回受影响人数）。

    floor 用于“全帮翻脸”场景：无论原本多友好，关系至少压到 floor（默认不设）。
    """
    npcs = ((state.get("npc_system") or {}).get("npcs") or {})
    raw = str(faction_raw or "").strip().lower()
    aliases = _faction_aliases(raw, faction_name)
    affected = 0
    if not aliases:
        return 0
    for n in npcs.values():
        if not isinstance(n, dict) or not n.get("alive", True):
            continue
        if not _npc_in_aliases(n.get("faction"), aliases):
            continue
        cur = _to_int(n.get("relationship"), 0)
        n["relationship"] = max(-100, min(100, min(cur + delta, floor)))
        if fear_add:
            n["fear"] = max(0, min(100, _to_int(n.get("fear"), 0) + fear_add))
        affected += 1
    if affected:
        va = state.setdefault("villain_agent", {})
        va.setdefault("runtime", {})["npc_dirty"] = True
    return affected


def maybe_spawn_pursuit(state: Dict, world_setting: Optional[Dict] = None) -> Optional[Dict]:
    """按通缉等级与冷却，生成一场“势力追杀”遭遇。返回 hunters/narrative 或 None。"""
    if state.get("in_combat"):
        return None
    va = ensure_state(state, world_setting)
    if not va["faction_relations"]:
        return None
    day = _today(state)
    region = _current_region_info(state)
    if _blocks_pursuit(region.get("region_type")):
        return None

    candidates = []
    for fid, rel in va["faction_relations"].items():
        if rel.get("status") != "hostile" or _to_int(rel.get("wanted")) < 1:
            continue
        if day < _to_int(rel.get("next_pursuit_day"), 0):
            continue
        candidates.append((fid, rel))
    if not candidates:
        return None

    fid, rel = max(candidates, key=lambda x: _to_int(x[1].get("wanted")))
    wanted = _to_int(rel.get("wanted"), 1)
    count = 1 + min(2, wanted // 2)
    rel["next_pursuit_day"] = day + 2
    rel["last_event"] = f"派出追杀者循迹而来（第{day}天）"

    faction = rel.get("faction", fid)
    profile = va["profiles"].get(fid) or {}
    member_names = _faction_member_names(state, fid, profile.get("name", faction), count)
    if member_names:
        hunters = [{"name": name, "count": 1, "faction": faction} for name in member_names]
    else:
        hunters = [{
            "name": f"{faction}·追杀者",
            "count": count,
            "faction": faction,
        }]
    narrative = (f"你还没来得及喘息，{faction}的人已经循着血迹找上门来——"
                 f"{len(hunters) if member_names else count}名追杀者不声不响地挡在了你面前。")
    return {"hunters": hunters, "narrative": narrative, "faction": faction,
            "wanted": wanted}


def _faction_member_names(state: Dict, fid: str, faction_name: str, limit: int) -> List[str]:
    """优先让势力里真实存在的活人来找上门，这样追杀者会走NPC战斗规则（不会被扫荡秒掉）。"""
    npcs = ((state.get("npc_system") or {}).get("npcs") or {})
    aliases = _faction_aliases(fid, faction_name)
    cur_loc = (((state.get("world_map") or {}).get("current_region_id")) or "")
    same_region, other_region = [], []
    for n in npcs.values():
        if not isinstance(n, dict) or not n.get("alive", True):
            continue
        if not _npc_in_aliases(n.get("faction"), aliases):
            continue
        name = str(n.get("name") or "").strip()
        if not name:
            continue
        loc = str(n.get("location") or "")
        if cur_loc and loc == cur_loc:
            same_region.append(name)
        else:
            other_region.append(name)
    picked = (same_region + other_region)[:max(1, limit)]
    return picked


def build_directive_block(state: Dict, llm=None, action: str = "",
                          world_setting: Optional[Dict] = None) -> str:
    """给 StoryAgent 的反派动向上下文。没有相关反派时返回空串（零成本）。"""
    if not world_setting and not state.get("villain_agent"):
        return ""
    va = ensure_state(state, world_setting)
    available = [p for p in va["profiles"].values() if p.get("kind") in ("faction", "boss")]
    if not available:
        return "" if not va["faction_relations"] else _format_relation_panel(va)

    region = _current_region_info(state)
    lines: List[str] = []
    panel = _format_relation_panel(va)
    if panel:
        lines.append(panel)

    # 1) 敌对势力：取通缉最高的 1~2 个，生成“本轮动向”
    hostile = [(fid, rel) for fid, rel in va["faction_relations"].items()
               if rel.get("status") == "hostile"]
    hostile.sort(key=lambda x: _to_int(x[1].get("wanted")), reverse=True)
    for fid, rel in hostile[:2]:
        profile = va["profiles"].get(fid)
        if not profile:
            continue
        decision = _get_decision(state, llm, profile, rel, action, region)
        if decision:
            lines.append(_format_decision(profile, rel, decision))

    # 2) 当前区域的世界BOSS：按阶段给一个固定姿态（不额外耗 LLM）
    bid = region.get("world_boss_id")
    if bid:
        profile = va["profiles"].get(bid)
        if profile:
            stage = _region_boss_stage(state, bid)
            lines.append(_format_boss_stage(profile, stage))

    if not lines:
        return ""
    return "\n".join(lines) + "\n"


def _format_relation_panel(va: Dict) -> str:
    rels = [r for r in va["faction_relations"].values() if r.get("status") == "hostile"]
    if not rels:
        return ""
    rows = []
    for r in sorted(rels, key=lambda x: _to_int(x.get("wanted")), reverse=True)[:4]:
        rows.append(f"  - {r.get('faction')}：通缉{_to_int(r.get('wanted'))}级，"
                    f"悬赏{_to_int(r.get('bounty'))}金（{r.get('last_event', '')}）")
    return ("【势力通缉面板·世界事实】\n" + "\n".join(rows) +
            "\n这些势力已经与玩家敌对，叙事中不可再当作友善势力。\n")


def _region_boss_stage(state: Dict, boss_id: str) -> str:
    wm = state.get("world_map") or {}
    rid = wm.get("current_region_id") or ""
    region = (wm.get("regions") or {}).get(rid) or {}
    return str(region.get("world_boss_stage") or "")


def _get_decision(state: Dict, llm, profile: Dict, rel: Dict,
                  action: str, region: Dict) -> Optional[Dict]:
    va = ensure_state(state)
    day = _today(state)
    pid = profile.get("id", "")
    cache = va["runtime"]["decisions"].get(pid) or {}
    action_l = str(action or "").lower()
    faction_name = str(profile.get("name", "")).lower()
    needs_fresh = faction_name and faction_name in action_l
    if cache and not needs_fresh and day <= _to_int(cache.get("valid_until"), 0):
        return cache.get("decision")

    decision = None
    if llm is not None:
        decision = _call_llm_decision(llm, state, profile, rel, action, region)
    if not decision:
        decision = _fallback_decision(profile, rel, region)
    decision = _validate_decision(decision, profile, rel)
    _apply_decision_effects(state, profile, rel, decision)
    profile["last_action"] = decision.get("action", "")
    profile["last_action_day"] = day
    profile["history"] = (profile.get("history") or [])[-7:] + [{
        "day": day, "stance": decision.get("stance"), "action": decision.get("action"),
    }]
    va["runtime"]["decisions"][pid] = {
        "day": day, "valid_until": day + 2, "decision": decision,
    }
    return decision


def _call_llm_decision(llm, state: Dict, profile: Dict, rel: Dict,
                       action: str, region: Dict) -> Optional[Dict]:
    prompt = f"""你是“反派代理”，只输出 JSON，不写正文。
职责：根据反派自己的目标、资源、底线和已知信息，决定它在本轮场景中会怎么做。
你只能使用给出的信息，不能知道玩家未公开的秘密。

【反派档案】
名称：{profile.get('name')}
类型：{'势力' if profile.get('kind') == 'faction' else '世界BOSS'}
目标：{profile.get('goal') or '未明确'}
阶段：{_to_int(profile.get('stage'))}/3
资源：{('、'.join(profile.get('resources') or []) or '未知')}
底线：{('、'.join(profile.get('red_lines') or []) or '未知')}
秘密：{('、'.join(profile.get('secrets') or []) or '无')}
上次行动：{profile.get('last_action') or '无'}

【它对玩家的认知】
通缉等级：{_to_int(rel.get('wanted'))}/5
悬赏：{_to_int(rel.get('bounty'))}金
已知事件：{rel.get('last_event') or '无'}

【当前场景】
地点：{region.get('name') or '未知'}（{region.get('region_type')}）
玩家刚刚的行动：{action or '（无）'}

【可选态度】试探/施压/交易/追杀/撤退/隐忍
【可选副作用（白名单）】
- relationship_delta：同势力NPC对玩家关系变化，-20~0
- bounty_delta：悬赏变化，0~200
- spawn_hunters：是否立刻派人追杀（true/false）

只返回 JSON：
{{"stance":"施压","action":"一句话描述它本轮会做的事（不超过40字）","reveal":["会透露的信息"],"conceal":["仍会隐瞒的信息"],"escalation":1,"effects":[{{"type":"relationship_delta","delta":-10}}]}}
"""
    last_err = ""
    for _ in range(2):
        try:
            resp = llm.generate(prompt, max_tokens=700, temperature=0.7,
                                thinking=False, timeout=90)
            if not resp:
                last_err = "空响应"
                continue
            try:
                from simlife.backend.generator import _safe_json_loads
                data = _safe_json_loads(str(resp))
            except Exception:
                data = _simple_json(str(resp))
            if isinstance(data, dict):
                return data
            last_err = "解析结果非对象"
        except Exception as e:
            last_err = str(e)
    print(f"[VillainAgent] 决策失败，使用规则兜底：{last_err}")
    return None


def _simple_json(text: str):
    m = re.search(r"[\{\[][\s\S]*[\}\]]", text or "")
    if not m:
        return None
    try:
        return json.loads(m.group(0))
    except json.JSONDecodeError:
        return None


def _fallback_decision(profile: Dict, rel: Dict, region: Dict) -> Dict:
    wanted = _to_int(rel.get("wanted"))
    stage = _to_int(profile.get("stage"))
    if wanted >= 3 or stage >= 2:
        return {
            "stance": "追杀",
            "action": "派人沿血迹追踪，准备在玩家下一处落脚点动手",
            "reveal": ["他们已经锁定你的行踪"],
            "conceal": ["具体伏击地点"],
            "escalation": 2,
            "effects": [{"type": "spawn_hunters"}],
        }
    if wanted >= 1:
        return {
            "stance": "施压",
            "action": "在暗处盯梢，并放出话让本地人不敢帮你",
            "reveal": ["帮众已经在打听你的来历"],
            "conceal": ["谁在背后下令"],
            "escalation": 1,
            "effects": [{"type": "relationship_delta", "delta": -10}],
        }
    return {
        "stance": "试探",
        "action": "远远观察，不主动暴露意图",
        "reveal": [],
        "conceal": ["真正的目的"],
        "escalation": 0,
        "effects": [],
    }


def _validate_decision(decision: Dict, profile: Dict, rel: Dict) -> Dict:
    d = decision if isinstance(decision, dict) else {}
    stance = str(d.get("stance") or "").strip()
    if stance not in _STANCES:
        stance = "施压"
    action = str(d.get("action") or "").strip()[:80]
    if not action:
        action = "按兵不动，继续观望"
    reveal = _str_list(d.get("reveal"), 3)
    conceal = _str_list(d.get("conceal"), 3)
    escalation = max(0, min(3, _to_int(d.get("escalation"), 1)))

    effects = []
    for e in (d.get("effects") or []) if isinstance(d.get("effects"), list) else []:
        if not isinstance(e, dict) or e.get("type") not in _EFFECT_TYPES:
            continue
        if e["type"] == "relationship_delta":
            effects.append({"type": "relationship_delta",
                            "delta": max(-20, min(0, _to_int(e.get("delta"), -10)))})
        elif e["type"] == "bounty_delta":
            effects.append({"type": "bounty_delta",
                            "delta": max(0, min(200, _to_int(e.get("delta"), 0)))})
        elif e["type"] == "spawn_hunters":
            # 通缉≥2级才允许主动派人围杀，避免低通缉时无限追杀
            if _to_int(rel.get("wanted")) >= 2:
                effects.append({"type": "spawn_hunters"})
    return {"stance": stance, "action": action, "reveal": reveal,
            "conceal": conceal, "escalation": escalation, "effects": effects[:3]}


def _apply_decision_effects(state: Dict, profile: Dict, rel: Dict, decision: Dict) -> None:
    fid = profile.get("id", "")
    day = _today(state)
    for e in decision.get("effects") or []:
        etype = e.get("type")
        if etype == "relationship_delta":
            _apply_faction_hostility(
                state, profile.get("id"), _to_int(e.get("delta"), 0),
                faction_name=profile.get("name", ""),
            )
        elif etype == "bounty_delta":
            rel["bounty"] = max(0, _to_int(rel.get("bounty")) + _to_int(e.get("delta")))
        elif etype == "spawn_hunters":
            rel["next_pursuit_day"] = day
    rel["last_event"] = decision.get("action", rel.get("last_event", ""))


def _format_decision(profile: Dict, rel: Dict, decision: Dict) -> str:
    reveal = "；".join(decision.get("reveal") or []) or "无"
    conceal = "；".join(decision.get("conceal") or []) or "无"
    return (
        f"【反派动向·必须遵守】\n"
        f"  - {profile.get('name')}（敌对，通缉{_to_int(rel.get('wanted'))}级）\n"
        f"    态度：{decision.get('stance')}｜本轮行动：{decision.get('action')}\n"
        f"    会透露：{reveal}｜仍隐瞒：{conceal}（叙事不得让它识破未列出的秘密）\n"
        f"    升级幅度：{decision.get('escalation')}/3（不得超出）\n"
    )


def _format_boss_stage(profile: Dict, stage: str) -> str:
    stance = {"铺垫": "试探", "势力": "施压", "对峙": "现身"}.get(stage, "观望")
    return (
        f"【反派动向·必须遵守】\n"
        f"  - {profile.get('name')}（世界BOSS，当前阶段：{stage or '铺垫'}）\n"
        f"    态度：{stance}｜行动：按阶段行事，不得提前进入最终对决\n"
    )
