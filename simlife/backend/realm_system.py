"""
领地系统 — 资源人口 / 占区 / 收税 / 兵营招兵 / 军团战自动结算（阶段2）

设计要点：
- realm 挂在 state["realm"]，旧存档通过 ensure_realm 惰性迁移（幂等）
- 区域战力/人口按类型惰性补齐；静态势力从强区域划分（不主动扩张，只留边缘摩擦给阶段3）
- 收税/人口/口粮按现实天数差惰性结算（同家园作物），无后台定时任务
- 天数按 start_time 现实时间算（state["play_time_days"] 从不更新，不能用它）
- 军团战自动结算：我方兵力 vs 敌方守军×地形/城防 → 胜率 → 战果+战损 → 模板叙事
- 玩家死亡不影响领地（已拍板：完全不动，世界继续运转）
- 领地金库（realm.resources.gold）与角色个人金币分开：收税进金库，招兵/升级兵营从金库扣
"""
import random
from datetime import datetime
from typing import Dict, List, Optional

from simlife.backend.combat_system import CombatSystem


# ── 数值表 ──
GOLD_TAX_PER_POP = 0.05          # 每人每天税收（人多才能收税：人口×0.05）
GOLD_TAX_PER_REGION = 2          # 每占领区域每天固定税
ARMY_FOOD_PER_UNIT = 1           # 每兵每天口粮（士兵优先吃粮）
ARMY_PAY_PER_UNIT = 0.5          # 每兵每天军饷（金库不足→逃兵）
RECRUIT_BASE_COST = 20           # 每兵基础金币成本（兵营等级越高越便宜）
RECRUIT_POPULATION = 1           # 每兵人口
PEASANT_COST = 10                # 每农民招募金币（花个人金币，无领地也能攒人口兵源）
# 兵力上限 = 单营容量 × 兵营座数（多兵营：5级2座 ≈ 1.6万，才啃得动城镇驻军）
BARRACKS_LIMIT = {1: 200, 2: 500, 3: 1200, 4: 3000, 5: 8000}
BARRACKS_UPGRADE_COST = {2: 200, 3: 500, 4: 1200, 5: 2500}
BARRACKS_BUILD_COST = 300       # 每建一座分兵营（须在已占领区域）
# 民居（模拟城市式）：盖房→空房吸引居民搬入→人口涨→税多
HOUSE_CAPACITY_PER = 100        # 每座民居可住居民数
HOUSE_BUILD_COST = {"gold": 50, "wood": 40, "stone": 30}   # 盖一座民居的消耗（金库金币优先，木/石从领地资源扣）
BARRACKS_UNLOCK = {
    1: ["warrior", "ranger"],
    2: ["warrior", "ranger", "knight", "mage"],
    3: ["warrior", "ranger", "knight", "mage", "assassin"],
    4: ["warrior", "ranger", "knight", "mage", "assassin", "priest"],
    5: ["warrior", "ranger", "knight", "mage", "assassin", "priest"],
}
JOB_NAMES = {
    "warrior": "战士", "ranger": "射手", "knight": "骑士", "mage": "法师",
    "assassin": "刺客", "priest": "牧师",
}
JOB_BASE_POWER = {
    "warrior": 1.0, "ranger": 1.1, "knight": 1.3, "mage": 1.2,
    "assassin": 1.4, "priest": 0.9,
}
TERRAIN_MOD = {"town": 1.25, "wild": 1.0, "dungeon": 1.15, "boss_lair": 1.5, "secret": 1.1}

# 野区清剿：无主野区（owner=None）的野怪总数 = 基础 + 危险等级×步长
# 个人战斗每打死一只扣一只，剩≤总数的10%即可「占领」修建住房/兵营（不用军团战）
_WILD_BEASTS_BASE = {"wild": 40, "dungeon": 60, "boss_lair": 120, "secret": 80}
_WILD_BEASTS_STEP = 30                 # 每级危险 +30 只
WILD_CLAIM_RATIO = 0.1                 # 清剿到≤10%可占领

# 区域默认人口/战力基数（region_type → 基础值，叠加危险等级）
# 人口是"住多少人"的实感数字：小城镇几万人、大城市几十万（人多才收得起税、养得起兵）
# 战力是抽象守军等级，保持小数值
_POP_BASE = {"town": 20000, "wild": 5000, "dungeon": 3000, "boss_lair": 1500, "secret": 4000}
_POP_DANGER_STEP = 5000          # 普通区域每级危险 +5000 人口
_WAR_BASE = {"town": 15, "wild": 12, "dungeon": 18, "boss_lair": 30, "secret": 15}
_WORLD_BOSS_BONUS = {"population": 10000, "war_power": 80}

# 主权区域类型词：这类区域自带一个势力（王国/领地/王都…），是"大国"地盘，人口/守军都厚
_SOVEREIGN_WORDS = ("王国", "帝国", "领地", "公国", "王都", "首都", "王城", "王宫", "教国", "圣城", "核心")
# 主权区域人口/战力基数（"中央王国阿斯托利亚"这种大国得上万人口，守军厚得初期打不动）
_SOVEREIGN_POP = 100000
_SOVEREIGN_POP_DANGER_STEP = 20000   # 主权区域每级危险 +20000 人口（大城市几十万）
_SOVEREIGN_WAR = 60

# 人口分工工种（手动分配，未分配=闲散只吃饭不生产）
LABOR_KEYS = ("farmers", "wood", "stone", "iron", "copper", "artisans")
LABOR_NAMES = {"farmers": "农民", "wood": "伐木工", "stone": "采石工",
               "iron": "铁矿工", "copper": "铜矿工", "artisans": "工匠"}


def _now_day(state: Dict) -> int:
    """当前游戏天数：按 start_time 现实时间计算（1天=86400秒），与 get_game_state 口径一致。"""
    st = state.get("start_time")
    if st:
        try:
            elapsed = (datetime.now() - datetime.fromisoformat(st)).total_seconds()
            return max(1, int(elapsed // 86400) + 1)
        except Exception:
            pass
    return max(1, int(state.get("play_time_days", 1) or 1))


# ── 区域战力/人口 ────────────────────────────────

def _region_population_default(region) -> int:
    rt = str(getattr(region, "region_type", "") or "")
    if any(w in rt for w in _SOVEREIGN_WORDS):
        p = _SOVEREIGN_POP + int(region.danger_level or 0) * _SOVEREIGN_POP_DANGER_STEP
    else:
        p = _POP_BASE.get(rt, 5000) + int(region.danger_level or 0) * _POP_DANGER_STEP
    if getattr(region, "world_boss_id", None):
        p += _WORLD_BOSS_BONUS["population"]
    return max(1, p)


def _region_war_power_default(region) -> int:
    rt = str(getattr(region, "region_type", "") or "")
    if any(w in rt for w in _SOVEREIGN_WORDS):
        w = _SOVEREIGN_WAR + int(region.danger_level or 0) * 10
    else:
        w = _WAR_BASE.get(rt, 12) + int(region.danger_level or 0) * 10
    if getattr(region, "world_boss_id", None):
        w += _WORLD_BOSS_BONUS["war_power"]
    return max(1, w)


def _wild_beasts_default(region) -> int:
    """无主野区野怪总数：按区域类型+危险等级（如赤苔谷地 1级野区 ≈ 70 只）。"""
    rt = str(getattr(region, "region_type", "") or "")
    base = _WILD_BEASTS_BASE.get(rt, 40)
    return max(10, base + int(region.danger_level or 1) * _WILD_BEASTS_STEP)


def ensure_wild_beasts(region) -> None:
    """惰性生成无主野区的野怪数（幂等：已有值不覆盖；有主区域不生成）。"""
    if region is None or region.owner is not None:
        return
    if getattr(region, "wild_beasts", None) is None:
        region.wild_beasts = _wild_beasts_default(region)
    if getattr(region, "wild_beasts_left", None) is None:
        region.wild_beasts_left = region.wild_beasts


def wild_beasts_claimable(region) -> bool:
    """野区是否已清剿到可占领（剩≤总数10%）。"""
    if region is None or region.owner is not None:
        return False
    ensure_wild_beasts(region)
    total = int(getattr(region, "wild_beasts", 0) or 0)
    left = int(getattr(region, "wild_beasts_left", 0) or 0)
    return total > 0 and left <= max(1, int(total * WILD_CLAIM_RATIO))


def ensure_region_stats(region) -> None:
    """惰性补齐区域人口/战力（<=0 时按类型+危险等级计算，不覆盖已有值）。"""
    if region.population <= 0:
        region.population = _region_population_default(region)
    if region.war_power <= 0:
        region.war_power = _region_war_power_default(region)
    ensure_wild_beasts(region)


# ── 区域归属势力（领地必须打下来，不是买出来） ──────────


def _init_factions(state: Dict, world_map) -> None:
    """初始化/修复区域归属势力（幂等+自愈）：
    1) world_setting 显式 factions（若有）→ 按 base_region_id/regions 关联
    2) 主权区域（王国/领地…）→ 各自成独立势力（守军强，玩家初期打不动）
    3) 出生区域若无主 → 归"王国势力"兜底
    4) 强区域（boss巢穴/世界boss/danger≥4）无主 → 第三方敌对势力
    5) 其余 → 中立（无主，守军只是野怪，留给玩家当第一块领地）
    已有势力（旧存档/历史 bug 残留）也做 owner 联动修复：势力 regions 里未归属的区域补上 owner。
    势力区域补驻军 garrison；玩家初始无领地，买房/出生地都不占地。"""
    if not world_map or not world_map.regions:
        return
    regions = world_map.regions
    factions = list(state.get("factions") or [])
    existing_ids = {f.get("id") for f in factions}

    def add_faction(name, rids, hostile):
        real = [rid for rid in rids if rid in regions]
        if not real:
            return
        # 同名势力已存在（幂等重入）→ 只补 owner 联动 + 合并 regions，不新建重复势力
        existing = next((x for x in factions if x.get("name") == name), None)
        if existing:
            for rid in real:
                r = regions[rid]
                if r.owner is None:
                    r.owner = existing["id"]
                if rid not in existing["regions"]:
                    existing["regions"].append(rid)
            return
        fid = f"f_{len(factions) + 1}"
        while fid in existing_ids:
            fid = f"f_{len(factions) + 1}"
        existing_ids.add(fid)
        for rid in real:
            r = regions[rid]
            if r.owner is None:
                r.owner = fid
        factions.append({"id": fid, "name": name, "regions": real, "hostile": hostile})

    # 1) 世界设定显式势力
    for f in (state.get("world_setting", {}) or {}).get("factions", []) or []:
        rids = []
        base = f.get("base_region_id")
        if base:
            rids.append(base)
        for rid in f.get("regions", []) or []:
            rids.append(rid.get("region_id") if isinstance(rid, dict) else rid)
        add_faction(f.get("name") or f.get("id") or "势力", rids, bool(f.get("hostile", True)))

    # 2) 主权区域 → 独立势力（如"中央王国阿斯托利亚"是出生区域的大国）
    for r in regions.values():
        if r.owner is None and any(w in str(r.region_type or "") for w in _SOVEREIGN_WORDS):
            add_faction(r.name, [r.region_id], False)

    # 3) 出生区域兜底 → 王国势力（占出生地 + 其他城镇）
    sr = regions.get(world_map.start_region_id) if world_map.start_region_id else None
    if sr and sr.owner is None:
        town_ids = [sr.region_id]
        for rid, r in regions.items():
            if r.owner is None and r.region_type == "town" and rid != sr.region_id:
                town_ids.append(rid)
        add_faction(f"{sr.name}王国", town_ids, False)

    # 4) 强区域（boss巢穴/高危险/世界boss领地）无主 → 第三方敌对势力
    strong = [r for r in regions.values() if r.owner is None and
              (r.region_type == "boss_lair" or int(r.danger_level or 0) >= 4 or r.world_boss_id)]
    strong.sort(key=lambda r: (-int(r.danger_level or 0), r.region_id))
    n = min(3, len(strong))
    for i in range(n):
        members = strong[i::n]
        add_faction(f"{members[0].name}势力", [m.region_id for m in members], True)

    # 自愈：既有势力的 regions 若 owner 未联动，补上（修复历史 bug 残留的脏数据）
    for f in factions:
        for rid in f.get("regions", []) or []:
            r = regions.get(rid)
            if r and r.owner is None:
                r.owner = f.get("id")

    # 5) 势力区域补驻军（大国兵力雄厚，守军≈人口八成），中立区域守军=野怪，好打
    for fid in {f["id"] for f in factions}:
        for r in regions.values():
            if r.owner == fid and r.garrison <= 0 and r.population > 0:
                r.garrison = max(15, int(r.population * 0.8))

    state["factions"] = factions


# ── 幂等迁移 ─────────────────────────────────────

def ensure_realm(state: Dict, world_map=None) -> Dict:
    """惰性初始化 realm + 区域战力人口 + 静态势力 + 玩家领地同步（幂等，旧存档自动迁移）。"""
    if not state:
        return {}
    realm = state.get("realm")
    if not realm or not isinstance(realm, dict):
        realm = {"regions": [], "resources": {"gold": 0, "food": 0, "wood": 0, "stone": 0, "iron": 0,
                                              "copper": 0, "goods": 0, "population": 0, "population_max": 0},
                 "labor": {k: 0 for k in LABOR_KEYS},
                 "barracks_level": 1, "army": [], "generals": [], "last_settle_day": _now_day(state)}
        state["realm"] = realm
    realm.setdefault("regions", [])
    res = realm.setdefault("resources", {})
    res.setdefault("gold", 0)
    res.setdefault("food", 0)
    for _k in ("wood", "stone", "iron", "copper", "goods"):
        res.setdefault(_k, 0)
    res.setdefault("population", 0)
    res.setdefault("population_max", 0)
    realm.setdefault("labor", {k: 0 for k in LABOR_KEYS})
    realm.setdefault("barracks_level", 1)
    realm.setdefault("barracks", [])  # 分兵营列表 [{region_id, level}]，等级跟随主营（训练技术共享）
    realm.setdefault("houses", [])    # 民居列表 [{region_id, level}]，模拟城市式可同区域多座
    realm.setdefault("army", [])
    realm.setdefault("generals", [])
    realm.setdefault("last_settle_day", _now_day(state))
    # 玩家驻军：{region_id: 驻扎士兵数}，驻军从全局 army 抽调（待命 = 总兵力 − 已驻之和），不凭空造兵
    realm.setdefault("garrison", {})

    if not world_map:
        return realm

    # 旧版自动占地迁移：出生地/买房占地是旧逻辑，领地必须打下来（只迁移一次）
    _migrate_reclaim_lands(state, world_map)
    realm["version"] = 4

    # 区域战力/人口惰性补齐
    for r in world_map.regions.values():
        ensure_region_stats(r)
    # 区域归属势力（只建一次/自愈修复）
    _init_factions(state, world_map)
    # 房产所在区域仅标记 home（不占地）——领地必须打下来
    _sync_home_marks(state, world_map)
    # 同步 world_map 序列化副本，避免后续 save_state 落盘时丢 owner（_load 内部有 save 分支）
    if isinstance(state.get("world_map"), dict):
        state["world_map"] = world_map.to_dict()
    return realm


def _migrate_reclaim_lands(state: Dict, world_map) -> None:
    """按版本分档迁移领地系统（只执行一次，升到 v4 为止）：

    - version < 2（阶段2初期）：玩家自动占地全清空 → 领地必须打下来
    - version < 3（K级人口之前）：全区域 population/garrison/war_power 归零，
      让 ensure_region_stats 按新基数重算（城镇3000/王国10000，老存档人口 80/320 才会上K）
    - version < 4（领地经济 v2）：人口再放大（城镇2万/王国10万），再次全区域归零重算，
      同时 resources 补 木/石/铁/铜/商品 与 labor 分工字段"""
    realm = state["realm"]
    v = realm.get("version") or 1
    for r in world_map.regions.values():
        if v < 2:
            if r.owner == "player":
                r.owner = None
                r.garrison = 0
        if v < 3 or v < 4:
            r.population = 0
            r.garrison = 0
            r.war_power = 0
    if v < 2:
        realm["regions"] = []
        state["factions"] = []
    if v < 4:
        res = realm["resources"]
        for _k in ("wood", "stone", "iron", "copper", "goods"):
            res.setdefault(_k, 0)
        realm.setdefault("labor", {k: 0 for k in LABOR_KEYS})


def _sync_home_marks(state: Dict, world_map) -> None:
    """房产所在区域仅标记 home（你家宅子在那），不影响区域归属——领地必须打下来。"""
    for h in state.get("homes", []) or []:
        rid = h.get("region_id")
        r = world_map.regions.get(rid) if rid else None
        if r:
            r.home = True


def _is_player_region(state: Dict, world_map, rid: str) -> bool:
    if not world_map:
        return True
    r = world_map.regions.get(rid)
    return bool(r and r.owner == "player")


def _faction_name(state: Dict, owner_id) -> str:
    if not owner_id:
        return ""
    for f in state.get("factions", []) or []:
        if f.get("id") == owner_id:
            return f.get("name", owner_id)
    return ""


# ── 军队数值 ─────────────────────────────────────

def housing_capacity(state: Dict) -> int:
    """住房人口容量（帝国时代式）：每级房产住 10 人，多套房产叠加。

    无领地时农民（兵源人口）只能住在自己宅子里，招农民受此上限约束；
    占领区域后，领地自带民居，容量并入 population_max。"""
    return sum(10 * int(h.get("house_level", 1) or 1) for h in state.get("homes", []) or [])


def house_capacity(state: Dict) -> int:
    """民居容量（模拟城市式）：每座民居住 100 人，盖得越多住得越多。"""
    return sum(HOUSE_CAPACITY_PER for _ in state.get("realm", {}).get("houses", []) or [])


def _land_population(state: Dict, world_map) -> int:
    """已占领区域人口总和（领地自带民居，只有打下来的地才算）。"""
    realm = state.get("realm", {})
    if not world_map:
        return 0
    return sum(int(world_map.regions.get(rid).population or 0)
               for rid in realm.get("regions", []) or []
               if rid in world_map.regions and world_map.regions[rid].owner == "player")


def unit_power(job: str, level: int = 1) -> float:
    return JOB_BASE_POWER.get(job, 1.0) * (1 + 0.25 * (max(1, int(level or 1)) - 1))


def army_total(state: Dict) -> int:
    return sum(int(g.get("count", 0) or 0) for g in state.get("realm", {}).get("army", []) or [])


def army_power(state: Dict) -> float:
    return sum(unit_power(g.get("job", "warrior"), g.get("level", 1)) * int(g.get("count", 0) or 0)
               for g in state.get("realm", {}).get("army", []) or [])


def _hero_attack_type(entity: Dict) -> str:
    """按职业挑主攻类型（决定英雄战力用哪套属性）。"""
    cid = str(entity.get("class_id", "") or "") + str(entity.get("class_name", "") or "")
    if any(k in cid for k in ("mage", "priest", "法师", "牧师")):
        return "magic"
    if any(k in cid for k in ("ranger", "assassin", "射手", "刺客")):
        return "finesse"
    return "physical"


def hero_power(entity: Dict) -> int:
    """英雄（玩家/A层）个人参战战力：按主攻攻击力折算（阵亡角色不能上阵）。"""
    if not entity or not isinstance(entity, dict):
        return 0
    if int(entity.get("hp", 0) or 0) <= 0:
        return 0
    try:
        atk = CombatSystem.calc_attack_power(entity, _hero_attack_type(entity))
    except Exception:
        return 0
    return max(5, int(atk * 0.5))


def army_food_cost(state: Dict) -> int:
    return army_total(state) * ARMY_FOOD_PER_UNIT


def barracks_count(state: Dict) -> int:
    """兵营座数：主营 1 + 分兵营数（多建兵营就能多养兵）。"""
    return 1 + len(state.get("realm", {}).get("barracks", []) or [])


def army_limit(state: Dict) -> int:
    """总兵力上限 = 单营容量 × 兵营座数。"""
    lv = int(state.get("realm", {}).get("barracks_level", 1) or 1)
    return BARRACKS_LIMIT.get(lv, 200) * barracks_count(state)


def barracks_upgrade_cost(state: Dict):
    lv = int(state.get("realm", {}).get("barracks_level", 1) or 1)
    return BARRACKS_UPGRADE_COST.get(lv + 1)


def unlocked_jobs(state: Dict) -> List[str]:
    lv = int(state.get("realm", {}).get("barracks_level", 1) or 1)
    return BARRACKS_UNLOCK.get(lv, BARRACKS_UNLOCK[1])


def _reduce_army_power(state: Dict, loss_power: float) -> None:
    """按战力比例扣减兵力（军团战战损）。"""
    if loss_power <= 0:
        return
    my_power = army_power(state)
    if my_power <= 0:
        return
    ratio = min(1.0, loss_power / my_power)
    army = state["realm"]["army"]
    for g in army:
        g["count"] = max(0, int(g.get("count", 0) * (1 - ratio)))
    state["realm"]["army"] = [g for g in army if g.get("count", 0) > 0]


def _reduce_army_units(state: Dict, units: int) -> None:
    """按人数扣减兵力（断粮逃兵）。"""
    if units <= 0:
        return
    army = state["realm"]["army"]
    total = sum(g.get("count", 0) for g in army)
    if total <= 0:
        return
    ratio = min(1.0, units / total)
    for g in army:
        g["count"] = max(0, int(g.get("count", 0) * (1 - ratio)))
    state["realm"]["army"] = [g for g in army if g.get("count", 0) > 0]


# ── 人口分工（农民产粮、工人采资源、工匠加工，未分配=闲散） ─────

def get_labor(realm: Dict) -> Dict:
    labor = realm.setdefault("labor", {})
    for k in LABOR_KEYS:
        labor.setdefault(k, 0)
    return labor


def normalize_labor(realm: Dict) -> None:
    """人口变动后，把超编的工种强制裁到人口数以内（先裁工匠→采集→农民，保种田户）。"""
    res = realm["resources"]
    pop = int(res.get("population", 0) or 0)
    labor = get_labor(realm)
    excess = sum(labor.values()) - pop
    if excess <= 0:
        return
    for k in ("artisans", "wood", "stone", "iron", "copper", "farmers"):
        if excess <= 0:
            break
        cut = min(int(labor.get(k, 0) or 0), excess)
        labor[k] = int(labor.get(k, 0) or 0) - cut
        excess -= cut


def set_labor(state: Dict, assignments: Dict, world_map=None) -> Dict:
    """人口分工：把人口手动分配到 种田/伐木/采石/铁矿/铜矿/工匠，未分配=闲散（只吃饭不生产）。"""
    realm = ensure_realm(state)
    pop = int(realm["resources"].get("population", 0) or 0)
    cleaned = {k: max(0, int((assignments or {}).get(k, 0) or 0)) for k in LABOR_KEYS}
    total = sum(cleaned.values())
    if total > pop:
        return {"ok": False,
                "msg": f"人口不够：现有 {pop} 人，最多安排 {pop} 人干活（你想安排 {total} 人）。先把人口攒起来再分工。"}
    labor = get_labor(realm)
    for k in LABOR_KEYS:
        labor[k] = cleaned[k]
    parts = [f"{LABOR_NAMES[k]}×{v}" for k, v in cleaned.items() if v > 0]
    idle = pop - total
    return {"ok": True,
            "msg": f"分工完成：{'、'.join(parts) or '没人干活'}。闲散 {idle} 人（只吃饭不生产，记得留口粮）。"}


def _kill_starving_civilians(realm: Dict, shortage: int) -> int:
    """断粮死人：缺1粮死1平民，优先死闲散→工匠→采集→农民（保种田户）。返回实际死亡数。"""
    res = realm["resources"]
    labor = get_labor(realm)
    remaining = max(0, int(shortage))
    deaths = 0
    for k in ("_idle", "artisans", "wood", "stone", "iron", "copper", "farmers"):
        if remaining <= 0:
            break
        if k == "_idle":
            idle = max(0, int(res.get("population", 0) or 0) - sum(labor.values()))
            cut = min(idle, remaining)
            res["population"] = int(res.get("population", 0) or 0) - cut
        else:
            cnt = int(labor.get(k, 0) or 0)
            cut = min(cnt, remaining)
            labor[k] = cnt - cut
            res["population"] = int(res.get("population", 0) or 0) - cut
        remaining -= cut
        deaths += cut
    res["population"] = max(0, int(res.get("population", 0) or 0))
    return deaths


# ── 领地经济每日结算（按天惰性） ────────────────────

def settle_realm_by_day(state: Dict, world_map=None) -> List[Dict]:
    """按 start_time 天数差结算领地经济，返回事件列表（tax/desert/starve）。

    经济闭环：农民产粮、采集工采资源、工匠加工成商品自动卖金 → 税收养军队；
    军队纯消耗（口粮+军饷），粮食不够会死人、军饷不够会逃兵。"""
    if not state or not isinstance(state.get("realm"), dict):
        return []
    realm = ensure_realm(state, world_map)
    cur_day = _now_day(state)
    last = int(realm.get("last_settle_day", cur_day))
    steps = max(0, cur_day - last)

    # 住房容量/领地人口变化要即时反映：即使当天已结算（steps=0）也刷新人口上限
    owned = [rid for rid in realm.get("regions", []) or [] if _is_player_region(state, world_map, rid)]
    realm["regions"] = owned
    res = realm["resources"]
    # 玩家领地人口上限 = 自建住房+领地民居容量（区域原住民不并入，招募/建房才算我的）
    res["population_max"] = housing_capacity(state) + house_capacity(state)
    normalize_labor(realm)

    if steps <= 0:
        return []
    events: List[Dict] = []
    n = len(owned)

    total_tax, total_goods, total_deaths, total_deserters = 0, 0, 0, 0
    for _ in range(steps):
        pop = int(res.get("population", 0) or 0)
        pmax = int(res.get("population_max", 0) or 0)
        # 人口增长（模拟城市式）：盖了房就有空房，居民自己搬进来，每天搬进空位的 1/25（最少 1 人）
        if pop < pmax:
            res["population"] = min(pmax, pop + max(1, (pmax - pop) // 25))
            pop = int(res["population"])
        normalize_labor(realm)

        labor = get_labor(realm)
        farmers, woodw = int(labor.get("farmers", 0)), int(labor.get("wood", 0))
        stonew, ironw = int(labor.get("stone", 0)), int(labor.get("iron", 0))
        copperw, artisans = int(labor.get("copper", 0)), int(labor.get("artisans", 0))

        # 产出：种田产粮、伐木/采石/铁矿/铜矿
        res["food"] = res.get("food", 0) + farmers * 4
        res["wood"] = res.get("wood", 0) + woodw * 3
        res["stone"] = res.get("stone", 0) + stonew * 3
        res["iron"] = res.get("iron", 0) + ironw * 1
        res["copper"] = res.get("copper", 0) + copperw * 1

        # 工匠加工：每工耗 4粮+2木+1石+1矿 → 2商品 → 自动卖 6金/件（缺原料少开工）
        worked = 0
        for _ in range(artisans):
            if (res.get("food", 0) >= 4 and res.get("wood", 0) >= 2
                    and res.get("stone", 0) >= 1 and (res.get("iron", 0) + res.get("copper", 0)) >= 1):
                res["food"] -= 4
                res["wood"] -= 2
                res["stone"] -= 1
                if res.get("iron", 0) >= 1:
                    res["iron"] -= 1
                else:
                    res["copper"] -= 1
                worked += 1
        goods = worked * 2
        res["goods"] = res.get("goods", 0) + goods
        res["gold"] = res.get("gold", 0) + goods * 20  # 商品售价 20金/件（增产后才够覆盖原料等值，工匠不亏本）
        total_goods += goods

        # 税收：人口×0.05 + 区域数×2（人多才能收税）
        tax_gold = int(pop * GOLD_TAX_PER_POP) + n * GOLD_TAX_PER_REGION
        res["gold"] = res.get("gold", 0) + tax_gold
        total_tax += tax_gold

        # 军饷：每兵每天 0.5 金，金库不足 → 逃兵
        soldiers = army_total(state)
        need_pay = int(soldiers * ARMY_PAY_PER_UNIT)
        paid = min(int(res.get("gold", 0) or 0), need_pay)
        res["gold"] = res.get("gold", 0) - paid
        if soldiers > 0 and paid < need_pay:
            short = need_pay - paid
            deserters = max(1, min(soldiers, int(soldiers * short / max(1, need_pay))))
            _reduce_army_units(state, deserters)
            soldiers = army_total(state)
            total_deserters += deserters

        # 口粮：士兵优先吃，再喂平民；缺粮→死人（先闲散→工匠→采集→农民）
        army_food = soldiers * ARMY_FOOD_PER_UNIT
        food = int(res.get("food", 0) or 0)
        if food >= army_food + pop:
            res["food"] = food - army_food - pop
        else:
            civ_food = max(0, food - army_food)
            shortage = max(0, pop - civ_food)
            res["food"] = 0
            total_deaths += _kill_starving_civilians(realm, shortage)

    realm["last_settle_day"] = cur_day
    if steps > 0 and (total_tax > 0 or n > 0):
        events.append({"type": "tax", "days": steps, "gold": total_tax, "regions": n, "day": cur_day})
    if total_deserters > 0:
        events.append({"type": "desert", "deserters": total_deserters, "day": cur_day})
    if total_deaths > 0:
        events.append({"type": "starve", "deaths": total_deaths, "day": cur_day})
    return events


def collect_tax(state: Dict, world_map=None) -> Dict:
    """「收税」指令：立即结算天数差并汇报。"""
    events = settle_realm_by_day(state, world_map)
    tax = next((e for e in events if e.get("type") == "tax"), None)
    desert = next((e for e in events if e.get("type") == "desert"), None)
    starve = next((e for e in events if e.get("type") == "starve"), None)
    parts = []
    if tax:
        parts.append(f"收税到账：金币+{tax['gold']}（{tax['regions']}块领地累计{tax['days']}天）")
    if starve:
        parts.append(f"⚠️ 粮仓见底，{starve['deaths']} 人饿死！")
    if desert:
        parts.append(f"⚠️ 军饷发不出，{desert['deserters']} 名士兵逃散")
    if not parts:
        parts.append("领地今日已结算，暂无新增税收")
    return {"ok": True, "msg": "，".join(parts)}


# ── 招农民 / 招兵 / 兵营 ──────────────────────────

def recruit_peasants(state: Dict, count: int, char: Dict, world_map=None) -> Dict:
    """招农民：花个人金币把平民雇进领地人口池。人口是兵源，无领地也能攒兵起步。"""
    realm = ensure_realm(state)
    count = int(count or 0)
    if count <= 0:
        return {"ok": False, "msg": "要招多少农民？比如「招募5名农民」"}
    count = min(count, 50)
    cost = PEASANT_COST * count
    gold = int(char.get("gold", 0))
    if gold < cost:
        return {"ok": False, "msg": f"金币不够：招 {count} 名农民需 {cost} 金（你身上 {gold} 金）。"}
    # 住房容量：农民得先有地方住（帝国时代式），占区后领地民居并入容量
    cap = housing_capacity(state) + house_capacity(state)
    cur = realm["resources"].get("population", 0)
    if cur + count > cap:
        return {"ok": False,
                "msg": f"住不下了：住房+领地最多容纳 {cap} 人（现有 {cur} 人）。先升级房屋、再买宅子，或打下一块领地吧。"}
    char["gold"] = gold - cost
    res = realm["resources"]
    res["population"] = cur + count
    return {"ok": True,
            "msg": f"你雇来 {count} 名农民开荒定居，领地人口 +{count}（当前 {res['population']}/{cap} 人）。"}


def _resolve_job(name: str) -> str:
    name = (name or "").strip().lower()
    if name in JOB_BASE_POWER:
        return name
    for k, v in JOB_NAMES.items():
        if v in name or name in v:
            return k
    return ""


def recruit_units(state: Dict, job: str, count: int, char: Dict) -> Dict:
    """招兵：消耗领地金库金币（金库不足用个人金币补）+ 领地人口。"""
    realm = ensure_realm(state)
    count = int(count or 0)
    if count <= 0:
        return {"ok": False, "msg": "要招多少兵？比如「招募10名战士」"}
    job = _resolve_job(job)
    if not job:
        return {"ok": False, "msg": "没有这种兵种。可招：" + "、".join(JOB_NAMES.get(j, j) for j in unlocked_jobs(state))}
    if job not in unlocked_jobs(state):
        lv = int(realm.get("barracks_level", 1) or 1)
        return {"ok": False, "msg": f"兵营等级不够（当前 Lv.{lv}）。先升级兵营解锁「{JOB_NAMES.get(job, job)}」。"}

    cost_gold = max(5, RECRUIT_BASE_COST - (int(realm.get("barracks_level", 1) or 1) - 1) * 2)
    need_gold = cost_gold * count
    res = realm["resources"]
    gold = res.get("gold", 0)
    pop = res.get("population", 0)
    # 金库优先，不足部分从个人金币补（无领地也能募兵）
    use_char = 0
    if gold < need_gold:
        use_char = min(need_gold - gold, int(char.get("gold", 0)) if char else 0)
        if use_char > 0 and char:
            char["gold"] = int(char.get("gold", 0)) - use_char
        gold += use_char
    if gold < need_gold:
        return {"ok": False, "msg": f"金币不够：招{count}名{JOB_NAMES[job]}需 {need_gold} 金（金库 {res.get('gold', 0)}，身上 {int(char.get('gold', 0))}）。"}
    if pop < count:
        return {"ok": False, "msg": f"领地人口不够：当前 {pop} 人，最多再招 {pop} 兵。招农民可增加人口。"}
    if army_total(state) + count > army_limit(state):
        return {"ok": False, "msg": f"超过兵营容量（上限 {army_limit(state)} 兵）。先升级兵营。"}

    res["gold"] = gold - need_gold
    res["population"] = pop - count
    normalize_labor(realm)  # 人进了军队，工种同步裁撤
    g = next((x for x in realm["army"] if x.get("job") == job), None)
    if g:
        g["count"] = g.get("count", 0) + count
    else:
        realm["army"].append({"job": job, "count": count, "level": 1, "general_id": None})
    pay = f"（金库 -{need_gold - use_char}" + (f"，个人 -{use_char}" if use_char else "") + " 金"
    return {"ok": True, "msg": f"招募 {count} 名{JOB_NAMES[job]}，人口 -{count}。现有兵力 {army_total(state)}。{pay}）"}


def upgrade_barracks(state: Dict, char: Dict) -> Dict:
    """升级兵营：消耗领地金库金币（金库不足用个人金币补）。"""
    realm = ensure_realm(state)
    lv = int(realm.get("barracks_level", 1) or 1)
    if lv >= 5:
        return {"ok": False, "msg": "兵营已到顶级 Lv.5。"}
    cost = BARRACKS_UPGRADE_COST.get(lv + 1)
    res = realm["resources"]
    gold = res.get("gold", 0)
    use_char = 0
    if gold < cost:
        use_char = min(cost - gold, int(char.get("gold", 0)) if char else 0)
        if use_char > 0 and char:
            char["gold"] = int(char.get("gold", 0)) - use_char
        gold += use_char
    if gold < cost:
        return {"ok": False, "msg": f"金币不够：升到 Lv.{lv + 1} 需 {cost} 金（金库 {res.get('gold', 0)}，身上 {int(char.get('gold', 0))}）。"}
    res["gold"] = gold - cost
    realm["barracks_level"] = lv + 1
    for b in realm.get("barracks", []) or []:  # 分兵营训练技术共享，等级跟随主营
        b["level"] = lv + 1
    names = "、".join(JOB_NAMES.get(j, j) for j in BARRACKS_UNLOCK.get(lv + 1, []))
    return {"ok": True, "msg": f"兵营升级到 Lv.{lv + 1}！解锁兵种：{names}，兵力上限 {army_limit(state)}（{barracks_count(state)} 座兵营）。"}


def build_barracks(state: Dict, region_id: str, char: Dict, world_map=None) -> Dict:
    """在已占领区域再建一座兵营（训练技术共享，等级跟随主营）→ 总兵力上限 = 单营容量×座数。"""
    realm = ensure_realm(state, world_map)
    if not realm.get("regions"):
        return {"ok": False, "msg": "还没有领地。兵营得建在占领的土地上——先打下一块领地吧。"}
    rid = region_id or ""
    region = world_map.regions.get(rid) if world_map else None
    if not region:
        return {"ok": False, "msg": "找不到要建兵营的区域。"}
    if region.owner != "player":
        return {"ok": False, "msg": f"「{region.name}」不是你的地盘，兵营不能建在别人的领土上。"}
    for b in realm.get("barracks", []) or []:
        if b.get("region_id") == rid:
            return {"ok": False, "msg": f"「{region.name}」已经有一座兵营了。"}
    cost = BARRACKS_BUILD_COST
    res = realm["resources"]
    gold = res.get("gold", 0)
    use_char = 0
    if gold < cost:
        use_char = min(cost - gold, int(char.get("gold", 0)) if char else 0)
        if use_char > 0 and char:
            char["gold"] = int(char.get("gold", 0)) - use_char
        gold += use_char
    if gold < cost:
        return {"ok": False, "msg": f"金币不够：建一座兵营需 {cost} 金（金库 {res.get('gold', 0)}，身上 {int(char.get('gold', 0))}）。"}
    res["gold"] = gold - cost
    realm.setdefault("barracks", []).append(
        {"region_id": rid, "level": int(realm.get("barracks_level", 1) or 1)})
    pay = f"（金库 -{cost - use_char}" + (f"，个人 -{use_char}" if use_char else "") + " 金"
    return {"ok": True, "msg": f"在「{region.name}」建起一座兵营！总兵力上限升到 {army_limit(state)}（{barracks_count(state)} 座）。{pay}）"}


def build_house(state: Dict, region_id: str, char: Dict, world_map=None) -> Dict:
    """盖民居（模拟城市式）：在已占区域盖房，可同区域多座。
    民居提供容量 → 空房吸引居民搬入（每日结算自动入住）→ 人口涨 → 税多。"""
    realm = ensure_realm(state, world_map)
    if not realm.get("regions"):
        return {"ok": False, "msg": "还没有领地。民居得盖在自己的地盘上——先打下一块领地吧。"}
    rid = region_id or ""
    region = world_map.regions.get(rid) if world_map else None
    if not region:
        return {"ok": False, "msg": "找不到要盖民居的区域。"}
    if region.owner != "player":
        return {"ok": False, "msg": f"「{region.name}」不是你的地盘，不能在这里盖房。"}
    cost = HOUSE_BUILD_COST
    res = realm["resources"]
    # 金库金币优先，不足个人补
    gold = res.get("gold", 0)
    use_char = 0
    if gold < cost["gold"]:
        use_char = min(cost["gold"] - gold, int(char.get("gold", 0)) if char else 0)
        if use_char > 0 and char:
            char["gold"] = int(char.get("gold", 0)) - use_char
        gold += use_char
    if (gold < cost["gold"] or res.get("wood", 0) < cost["wood"]
            or res.get("stone", 0) < cost["stone"]):
        return {"ok": False,
                "msg": f"材料不够：盖一座民居需 木材{cost['wood']} + 石材{cost['stone']} + 金币{cost['gold']}（现有 木{res.get('wood', 0)} 石{res.get('stone', 0)} 金{res.get('gold', 0)}，身上 {int(char.get('gold', 0))}）。"}
    res["gold"] = gold - cost["gold"]
    res["wood"] = max(0, res.get("wood", 0) - cost["wood"])
    res["stone"] = max(0, res.get("stone", 0) - cost["stone"])
    realm.setdefault("houses", []).append({"region_id": rid, "level": 1})
    # 人口上限即时刷新（不用等下次结算），空房吸引居民搬入
    res["population_max"] = house_capacity(state) + housing_capacity(state)
    new_max = res["population_max"]
    pay = f"（金库 -{cost['gold'] - use_char}" + (f"，个人 -{use_char}" if use_char else "") + " 金）"
    return {"ok": True,
            "msg": f"在「{region.name}」盖起一座民居！空房开始吸引居民搬入，人口容量 +{HOUSE_CAPACITY_PER}（总容量 {new_max} 人）。{pay}"}


# ── 军团战（自动结算） ────────────────────────────

def battle_region(state: Dict, world_map, region=None) -> Dict:
    """攻打区域（默认当前区域）→ 军团战自动结算。返回 {ok, won, msg, ...}
    无主野区不走军团战：先个人战斗清剿野怪，剩≤10%后「占领」即可。"""
    realm = ensure_realm(state, world_map)
    if region is None:
        region = world_map.get_current_region() if world_map else None
    if not region:
        return {"ok": False, "msg": "无法定位要攻打的目标区域。"}
    if region.owner == "player":
        return {"ok": False, "msg": f"「{region.name}」是你自己的地盘，无需攻打。"}
    if region.owner is None:
        # 无主野区：野怪清完才能占领，否则引导去清剿
        if not wild_beasts_claimable(region):
            ensure_wild_beasts(region)
            left = int(region.wild_beasts_left or 0)
            total = int(region.wild_beasts or 0)
            return {"ok": False, "won": False,
                    "msg": f"「{region.name}」是野怪盘踞的无主之地（野怪 {left}/{total}）。用战斗指令把野怪清剿到只剩十分之一，就能在此「占领」建城建兵营。"}
        return claim_region(state, world_map, region)
    army_po = army_power(state)
    player_po = hero_power(state.get("user_character") or {})
    ai_po = hero_power(state.get("character") or {})
    my_power = army_po + player_po + ai_po
    if my_power <= 0:
        return {"ok": False, "msg": "你还没有能上场的战力：军队是空的，你与A层也不在状态。先在兵营招募士兵吧。"}

    ensure_region_stats(region)
    terrain = TERRAIN_MOD.get(region.region_type, 1.0)
    enemy_power = max(1, int(region.war_power or 0)) * terrain + int(region.garrison or 0)
    win_rate = max(0.05, min(0.95, my_power / (my_power + enemy_power)))
    won = random.random() < win_rate
    faction_name = _faction_name(state, region.owner)

    if won:
        my_loss_ratio = random.uniform(0.15, 0.30)
        enemy_loss_ratio = random.uniform(0.5, 0.8)
        region.owner = "player"
        if region.region_id not in realm["regions"]:
            realm["regions"].append(region.region_id)
        region.garrison = 0
        region.population = max(5, int(region.population * 0.85))
        region.war_power = max(5, int(region.war_power * 0.6))  # 攻占后守备削弱
        who = f"从{faction_name}手中" if faction_name else "扫清此地守军"
        msg = f"⚔️ 军团战大捷！你率军攻占了「{region.name}」，{who}，该区域已归入你的领地。"
    else:
        my_loss_ratio = random.uniform(0.35, 0.55)
        enemy_loss_ratio = random.uniform(0.05, 0.2)
        who = f"{faction_name}守军顽强抵抗" if faction_name else "守军火力凶猛"
        msg = f"⚔️ 军团战失利……你攻打「{region.name}」未果，{who}，部队损失惨重。"

    my_loss = int(army_po * my_loss_ratio)
    _reduce_army_power(state, my_loss)
    enemy_loss = int(enemy_power * enemy_loss_ratio)
    msg += f"（胜率 {int(win_rate * 100)}%，我方战力 {int(my_power)}→{int(max(0, my_power - my_loss))}，敌方 {int(enemy_power)}→{int(max(0, enemy_power - enemy_loss))}）"
    return {"ok": True, "won": won, "win_rate": win_rate, "my_loss": my_loss,
            "enemy_loss": enemy_loss, "msg": msg, "region": region.region_id}


def claim_region(state: Dict, world_map, region=None) -> Dict:
    """清剿完野怪后占领无主野区（不需要军团战，直接收下）。
    校验：必须是无主区域，且野怪剩≤总数10%。"""
    realm = ensure_realm(state, world_map)
    if region is None:
        region = world_map.get_current_region() if world_map else None
    if not region:
        return {"ok": False, "msg": "无法定位要占领的目标区域。"}
    if region.owner == "player":
        return {"ok": False, "msg": f"「{region.name}」已经是你的地盘了。"}
    if region.owner is not None:
        return {"ok": False, "msg": f"「{region.name}」是有主之地（{_faction_name(state, region.owner)}），必须用军团战打下来。"}
    ensure_region_stats(region)
    total = int(region.wild_beasts or 0)
    left = int(region.wild_beasts_left or 0)
    if left > max(1, int(total * WILD_CLAIM_RATIO)):
        return {"ok": False, "msg": f"野怪还没清完（{left}/{total}）。先把野怪清剿到只剩十分之一，才能占领「{region.name}」。"}
    region.owner = "player"
    if region.region_id not in realm["regions"]:
        realm["regions"].append(region.region_id)
    region.garrison = 0
    region.population = max(5, int(region.population * 0.6))   # 野区人口薄，占领后收拢残民
    region.war_power = max(5, int(region.war_power * 0.5))     # 野怪清完，守备大减
    return {"ok": True, "won": True,
            "msg": f"🏴 野怪溃散殆尽，你正式占领了「{region.name}」！可在此修建住房、兵营，收税开垦。"}


# ── 玩家驻军（从全局 army 抽调，摆到哪里看见哪里）────────────────

def garrison_move(state: Dict, region_id: str, delta: int, world_map=None) -> Dict:
    """往某块占领地派驻/撤驻军。
    驻军从全局兵里抽调：待命兵 = 总兵力 − 已驻之和，不凭空造兵也不重复计数。
    delta>0 派驻军（从待命调），delta<0 撤走（回到待命）。
    返回 {ok, msg, region_id, garrison, idle}。"""
    realm = ensure_realm(state)
    if not realm.get("regions"):
        return {"ok": False, "msg": "还没有领地，无从驻军。先打下一块占领地吧。"}
    region = world_map.get_region(region_id) if world_map else None
    if not region or getattr(region, "owner", None) != "player":
        return {"ok": False, "msg": "这块地还不是你的领地，无法驻军。"}
    g = realm.setdefault("garrison", {})
    cur = int(g.get(region_id, 0) or 0)
    delta = int(delta or 0)
    total = army_total(state)
    idle = total - sum(int(v or 0) for v in g.values())
    if delta > 0:
        if idle <= 0:
            return {"ok": False, "msg": f"现在没有待命兵可派驻（总兵力 {total}，已全部分出去驻守）。先去兵营招兵吧。"}
        move = min(delta, idle)
        g[region_id] = cur + move
        return {"ok": True, "region_id": region_id, "garrison": g[region_id], "idle": idle - move,
                "msg": f"派 {move} 兵驻守「{region.name}」（该地驻军 {g[region_id]}，待命 {idle - move}）。"}
    move_now = min(-delta, cur)
    if move_now <= 0:
        return {"ok": False, "msg": f"「{region.name}」没有驻军可撤。"}
    g[region_id] = cur - move_now
    if g[region_id] <= 0:
        g.pop(region_id, None)
    return {"ok": True, "region_id": region_id, "garrison": int(g.get(region_id, 0) or 0), "idle": idle + move_now,
            "msg": f"从「{region.name}」撤 {move_now} 兵回待命（该地驻军 {int(g.get(region_id, 0) or 0)}，待命 {idle + move_now}）。"}


# ── 领地视图（前端） ──────────────────────────────

def get_realm_view(state: Dict, world_map) -> Dict:
    """军事页统一返回体：资源/领地/兵营/军队/势力/当前区域。"""
    realm = ensure_realm(state, world_map)
    res = realm["resources"]
    owned = [rid for rid in realm.get("regions", []) or [] if _is_player_region(state, world_map, rid)]

    regions_info = []
    pop_sum = 0
    gmap = realm.setdefault("garrison", {})
    # 占地税的"自建人口税"部分按区平分（区域原住民不计入玩家税收）
    _nctx = max(1, len(owned))
    _share_ctx = int(int(res.get("population", 0) or 0) * GOLD_TAX_PER_POP) // _nctx
    for rid in owned:
        r = world_map.regions.get(rid) if world_map else None
        p = int(r.population or 0) if r else 0
        pop_sum += p
        # 这座占地里的民居/兵营（只看所属该地的）
        houses_here = sum(1 for h in (realm.get("houses") or []) if h.get("region_id") == rid)
        barrack_here = any(b.get("region_id") == rid for b in (realm.get("barracks") or []))
        regions_info.append({
            "region_id": rid,
            "name": r.name if r else rid,
            "region_type": r.region_type if r else "unknown",
            "danger_level": r.danger_level if r else 0,
            "garrison": int(gmap.get(rid, 0) or 0),   # 玩家驻军（非该地原守军）
            "population": p,
            "war_power": r.war_power if r else 0,
            "home": bool(r and r.home),
            "tax_contribution": GOLD_TAX_PER_REGION + _share_ctx,   # 占地税+该区均摊的自建人口税（不再算区域原住民）
            "houses_here": houses_here,
            "barrack_here": barrack_here,
            "pop_share": (p / pop_sum) if p and pop_sum else 0,  # 该地人口占全局比重（估产分摊用）
        })

    army = []
    for g in realm.get("army", []) or []:
        job = g.get("job", "warrior")
        cnt = int(g.get("count", 0) or 0)
        if cnt <= 0:
            continue
        lv = int(g.get("level", 1) or 1)
        army.append({"job": job, "name": JOB_NAMES.get(job, job), "count": cnt, "level": lv,
                     "power": int(unit_power(job, lv) * cnt)})

    factions = []
    for f in state.get("factions", []) or []:
        rlist = []
        for rid in f.get("regions", []) or []:
            r = world_map.regions.get(rid) if world_map else None
            rlist.append({"region_id": rid, "name": r.name if r else rid})
        factions.append({"id": f.get("id"), "name": f.get("name"), "hostile": f.get("hostile", True),
                         "regions": rlist})

    cur = world_map.get_current_region() if world_map else None
    cur_info = None
    if cur:
        ensure_wild_beasts(cur)
        enemy_power = int(max(1, cur.war_power or 0) * TERRAIN_MOD.get(cur.region_type, 1.0)) + int(cur.garrison or 0)
        cur_info = {"region_id": cur.region_id, "name": cur.name, "region_type": cur.region_type,
                    "danger_level": cur.danger_level,
                    "owner": cur.owner,
                    "owner_name": "你的领地" if cur.owner == "player" else (_faction_name(state, cur.owner) or "中立"),
                    "garrison": cur.garrison, "population": cur.population, "war_power": cur.war_power,
                    "enemy_power": enemy_power,
                    "wild_beasts": int(cur.wild_beasts or 0),
                    "wild_beasts_left": int(cur.wild_beasts_left or 0),
                    "claimable": wild_beasts_claimable(cur),
                    "home": cur.home}

    # 人口上限即时反映（不依赖是否结算过）：仅玩家自建住房+领地民居容量
    res["population_max"] = housing_capacity(state) + house_capacity(state)
    pop = int(res.get("population", 0) or 0)
    normalize_labor(realm)  # 人口变动后工种不超编，UI 数字才真实
    labor = get_labor(realm)
    assigned = sum(labor.values())
    n = len(owned)
    tax_gold = int(pop * GOLD_TAX_PER_POP) + n * GOLD_TAX_PER_REGION
    farmers, woodw = int(labor.get("farmers", 0)), int(labor.get("wood", 0))
    stonew, ironw = int(labor.get("stone", 0)), int(labor.get("iron", 0))
    copperw, artisans = int(labor.get("copper", 0)), int(labor.get("artisans", 0))
    soldiers = army_total(state)
    # 工匠实际可开工数：按"当日产后原料库存"估算（与 settle 逐工耗料一致，缺料停工，避免虚高）
    _af = int(res.get("food", 0) or 0) + farmers * 4
    _aw = int(res.get("wood", 0) or 0) + woodw * 3
    _as = int(res.get("stone", 0) or 0) + stonew * 3
    _ao = int(res.get("iron", 0) or 0) + int(res.get("copper", 0) or 0) + ironw + copperw
    _workable = max(0, min(artisans, _af // 4, _aw // 2, _as, _ao))
    goods_income = _workable * 2
    labor_meta = [
        {"key": "farmers", "name": "农民", "desc": "产粮 4/人/天"},
        {"key": "wood", "name": "伐木工", "desc": "伐木 3/人/天"},
        {"key": "stone", "name": "采石工", "desc": "采石 3/人/天"},
        {"key": "iron", "name": "铁矿工", "desc": "采铁 1/人/天"},
        {"key": "copper", "name": "铜矿工", "desc": "采铜 1/人/天"},
        {"key": "artisans", "name": "工匠", "desc": "耗4粮2木1石1矿 → 2商品卖40金（净赚）"},
    ]
    for m in labor_meta:
        m["count"] = int(labor.get(m["key"], 0) or 0)
    daily = {
        "tax_gold": tax_gold,
        "food_income": farmers * 4,
        "food_need": pop + soldiers + artisans * 4,   # 含工匠原料粮（每工4粮），与实际结算一致
        "wood_income": woodw * 3,
        "stone_income": stonew * 3,
        "iron_income": ironw,
        "copper_income": copperw,
        "goods_income": goods_income,
        "gold_income": tax_gold + goods_income * 20,   # 商品 20金/件，且按"可开工数"不虚高
        "gold_need": int(soldiers * ARMY_PAY_PER_UNIT),
        "assigned": assigned,
        "idle": max(0, pop - assigned),
    }
    # 每块占地：按人口占比分摊全局产出（labor 是全局的，这里只做"估产"呈现）
    idle_army = soldiers - sum(int(x.get("garrison", 0) or 0) for x in regions_info)
    for ri in regions_info:
        sh = ri.get("pop_share", 0)
        ri["prod"] = {
            "food": int(farmers * 4 * sh), "wood": int(woodw * 3 * sh),
            "stone": int(stonew * 3 * sh), "iron": int(ironw * sh),
            "copper": int(copperw * sh),
        }
    # 兵营分布：主营 + 分兵营（带区域名，方便前端展示）
    barracks = realm.get("barracks", []) or []
    barracks_list = [{"region_id": "base", "name": "大本营",
                      "level": int(realm.get("barracks_level", 1) or 1)}]
    for b in barracks:
        nm = (world_map.regions.get(b.get("region_id")).name
              if world_map and b.get("region_id") in world_map.regions else "驻地")
        barracks_list.append({"region_id": b.get("region_id"), "name": nm,
                              "level": int(b.get("level", 1) or 1)})
    barracks_buildable = []
    for rid in owned:
        r = world_map.regions.get(rid) if world_map else None
        if r and not any(b.get("region_id") == rid for b in barracks):
            barracks_buildable.append({"region_id": rid, "name": r.name})
    # 民居（模拟城市式）：盖房→居民搬入→人口涨→税多；可同区域多座
    houses = realm.get("houses", []) or []
    houses_list = []
    for h in houses:
        nm = (world_map.regions.get(h.get("region_id")).name
              if world_map and h.get("region_id") in world_map.regions else "驻地")
        houses_list.append({"region_id": h.get("region_id"), "name": nm,
                            "level": int(h.get("level", 1) or 1)})
    house_buildable = [{"region_id": rid, "name": r.name}
                       for rid in owned if (r := (world_map.regions.get(rid) if world_map else None))]
    return {
        "regions": regions_info,
        "resources": {"gold": res.get("gold", 0), "food": res.get("food", 0),
                      "wood": res.get("wood", 0), "stone": res.get("stone", 0),
                      "iron": res.get("iron", 0), "copper": res.get("copper", 0),
                      "goods": res.get("goods", 0),
                      "population": pop, "population_max": res.get("population_max", 0)},
        "labor": labor,
        "labor_meta": labor_meta,
        "daily": daily,
        "housing_capacity": housing_capacity(state),
        "house_capacity": house_capacity(state),
        "houses": houses_list,
        "house_build_cost": HOUSE_BUILD_COST,
        "house_buildable": house_buildable,
        "barracks_level": int(realm.get("barracks_level", 1) or 1),
        "barracks": barracks_list,
        "barracks_count": barracks_count(state),
        "barracks_build_cost": BARRACKS_BUILD_COST,
        "barracks_buildable": barracks_buildable,
        "barracks_limit": army_limit(state),
        "barracks_upgrade_cost": barracks_upgrade_cost(state),
        "army": army,
        "army_total": soldiers,
        "garrison": {rid: cnt for rid, cnt in gmap.items() if int(cnt or 0) > 0},
        "idle_army": max(0, idle_army),
        "army_power": int(army_power(state)),
        "hero_power": hero_power(state.get("user_character") or {}),
        "hero_power_ai": hero_power(state.get("character") or {}),
        "food_cost_per_day": pop + soldiers + artisans * 4,   # 含工匠原料粮，与 food_need 一致
        "unlocked_jobs": [{"job": j, "name": JOB_NAMES.get(j, j)} for j in unlocked_jobs(state)],
        "factions": factions,
        "current_region": cur_info,
        "can_battle_here": bool(cur and cur.owner != "player"),
        "tax_per_day": {"gold": tax_gold, "food": farmers * 4},
        "peasant_cost": PEASANT_COST,
        "donate_balance": {  # 个人金币余额（捐献金库按钮显示用）
            "ai": int((state.get("character") or {}).get("gold", 0) or 0),
            "user": int((state.get("user_character") or {}).get("gold", 0) or 0),
        },
    }


# ── 个人金币捐献金库（冒险收入反哺领地，1:1 单向，无套利风险） ─────────

def donate_gold_to_realm(state: Dict, actor: Dict, amount: int) -> Dict:
    """把角色个人金币捐献进领地金库（1:1，金库金币只能花在领地上、不可转回个人）。
    actor: state["character"]（A层/焕灵）或 state["user_character"]（玩家）。
    返回 {ok, msg, amount}；金额非法或金币不足返回失败。"""
    if not isinstance(actor, dict):
        return {"ok": False, "msg": "找不到捐献人。"}
    try:
        amount = int(amount)
    except Exception:
        amount = 0
    if amount <= 0:
        return {"ok": False, "msg": "要捐献多少金币？说「捐献 1000」或「焕灵捐献 2000」即可。"}
    gold = int(actor.get("gold", 0) or 0)
    if gold < amount:
        return {"ok": False, "msg": f"个人金币不足：只有 {gold} 金，想捐 {amount} 金。"}
    realm = ensure_realm(state)
    actor["gold"] = gold - amount
    realm["resources"]["gold"] = int(realm["resources"].get("gold", 0) or 0) + amount
    return {"ok": True, "amount": amount,
            "msg": f"捐献成功：个人金币 -{amount} → 领地金库 +{amount}（现 {realm['resources']['gold']} 金）。"
                   f"金库可用于盖民居、建兵营、升级兵营、招兵。"}


# ── 个人金币购买领地资源（粮/木/石/铁/铜，双向补充，加速建设） ─────

# 参考生活商店原材价：粮2/木4/石3/铁10/铜7 金/单位（比个人商店略贵，鼓励生产但紧急可买）
RESOURCE_BUY_PRICES = {"food": 2, "wood": 4, "stone": 3, "iron": 10, "copper": 7}
RESOURCE_BUY_NAMES = {"food": "粮", "wood": "木", "stone": "石", "iron": "铁", "copper": "铜"}
_RES_BUY_ALIAS = {"粮": "food", "食物": "food", "粮食": "food", "木": "wood", "木材": "wood",
                  "木料": "wood", "石": "stone", "石材": "stone", "石头": "stone",
                  "铁": "iron", "铁矿": "iron", "铁矿石": "iron", "铜": "copper", "铜矿": "copper",
                  "铜矿石": "copper", "food": "food", "wood": "wood", "stone": "stone",
                  "iron": "iron", "copper": "copper"}


def _parse_res_key(text: str):
    """从口令文本里识别要买的资源名，返回内部 key（food/wood/...）或 None。找最长匹配避免「粮」误中「木头」这类。"""
    if not text:
        return None
    best, best_len = None, 0
    for word, key in _RES_BUY_ALIAS.items():
        if word in text and len(word) > best_len:
            best, best_len = key, len(word)
    return best


def buy_resource_to_realm(state: Dict, res_key: str, amount: int) -> Dict:
    """从领地金库买资源进仓库（先捐献个人金币进金库，再用金库买建材，金库单向消耗）。
    res_key: food/wood/stone/iron/copper。成功返回 {ok, msg, key, amount, gold_cost}。"""
    price = RESOURCE_BUY_PRICES.get(res_key)
    if not price:
        return {"ok": False, "msg": "可买的资源：粮/木/石/铁/铜。例「买铁 20」「买粮 100」。"}
    try:
        amount = int(amount)
    except Exception:
        amount = 0
    if amount <= 0:
        return {"ok": False, "msg": "要买多少？例「买铁 20」。"}
    cost = price * amount
    realm = ensure_realm(state)
    gold = int(realm["resources"].get("gold", 0) or 0)
    if gold < cost:
        return {"ok": False, "msg": f"领地金库金币不足：买 {amount} {RESOURCE_BUY_NAMES[res_key]} 要 {cost} 金，金库只有 {gold} 金。先捐献金币进金库（如「捐献 1000」）。"}
    realm["resources"]["gold"] = gold - cost
    realm["resources"][res_key] = int(realm["resources"].get(res_key, 0) or 0) + amount
    return {"ok": True, "key": res_key, "amount": amount, "gold_cost": cost,
            "msg": f"购买成功：金库金 -{cost} → 领地 {RESOURCE_BUY_NAMES[res_key]} +{amount}（现 {realm['resources'][res_key]}，金库余 {realm['resources']['gold']} 金）。"}


# ── 经营状态同步到区域文件 ────────────────────────────────
# 玩家家园(homes)/领地(realm)的"大状态"程序式写回区域 json 的 player_settlement 字段，
# 让经营成果进入世界数据层（读区域信息/LLM 看区域时可见）。
# 纯数据、无 LLM；由 process_action 每次行动（含世界自转）后调用，玩家不在也持续更新。

def sync_settlement_to_regions(state: Dict, world_map=None) -> None:
    """把玩家家园/领地经营快照同步到各玩家区域 json 的 player_settlement 字段。
    只写玩家占区（home 区域 ∪ realm.regions），数量少；失败不阻塞主流程。"""
    try:
        world_id = ((state.get("world_setting") or {}).get("world_id")) or ""
        if not world_id:
            return
        from simlife.worlds import world_manager as wm

        homes = state.get("homes", []) or []
        realm = state.get("realm", {}) or {}
        res = realm.get("resources", {}) or {}

        # 汇总家园：取最高宅子等级/地块/粮仓（多套房产取代表性数值）
        house_level = max([int(h.get("house_level", 0) or 0) for h in homes] or [0])
        plot_count = sum(len(h.get("plots") or []) for h in homes)
        food_stock = sum(int(h.get("food", 0) or 0) for h in homes)

        # 汇总领地：占区数/资源/兵营/兵力
        regions = [rid for rid in realm.get("regions", []) or []]
        barracks_level = int(realm.get("barracks_level", 1) or 1)
        army_total_n = sum(int(g.get("count", 0) or 0) for g in realm.get("army", []) or [])

        settlement = {
            "owner": "player",
            "claimed": True,
            "house_level": house_level,
            "plot_count": plot_count,
            "food_stock": food_stock,
            "barracks_level": barracks_level,
            "army_total": army_total_n,
            "resources_summary": {
                "gold": int(res.get("gold", 0) or 0),
                "food": int(res.get("food", 0) or 0),
                "wood": int(res.get("wood", 0) or 0),
                "stone": int(res.get("stone", 0) or 0),
                "population": int(res.get("population", 0) or 0),
            },
        }

        # 玩家涉及的区域 id 集合（home 区域 ∪ 领地占区）
        rids = [h.get("region_id") for h in homes if h.get("region_id")]
        rids += [rid for rid in regions if rid]
        for rid in dict.fromkeys(rids):
            try:
                region = wm.load_region(world_id, rid)
                if not region:
                    continue
                region["player_settlement"] = settlement
                wm.save_region(world_id, region)
            except Exception:
                continue
    except Exception as _sync_e:
        print(f"[Realm] 经营状态同步区域文件异常: {_sync_e}")
