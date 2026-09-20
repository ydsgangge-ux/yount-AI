"""
家园系统 — 房产 / 种菜 / 储物箱 / 店铺 / 睡觉
数据全部存于 state["homes"]（列表，支持多套房产）。
每套房产独立挂在某个区域，互不影响；可买下多处宅子、各自种菜/储物/开店铺。
作物按现实时间成熟（人不在它也长），在访问时惰性结算，无需后台定时任务。
"""
import time
from typing import Dict, List, Optional

HOUSE_MAX_LEVEL = 5

# ── 作物表（按现实时间成熟）────────────────────────────
# grow_sec: 成熟耗时（秒）  yield: 收获粮食量
CROPS: List[Dict] = [
    {"id": "wheat",    "name": "小麦",   "icon": "🌾", "grow_sec": 300,  "yield": 3,  "desc": "新手作物，5分钟成熟"},
    {"id": "corn",     "name": "玉米",   "icon": "🌽", "grow_sec": 600,  "yield": 6,  "desc": "10分钟成熟，产量翻倍"},
    {"id": "carrot",   "name": "胡萝卜", "icon": "🥕", "grow_sec": 900,  "yield": 9,  "desc": "15分钟成熟，口粮充足"},
    {"id": "potato",   "name": "土豆",   "icon": "🥔", "grow_sec": 1800, "yield": 16, "desc": "30分钟成熟，囤粮首选"},
    {"id": "pumpkin",  "name": "南瓜",   "icon": "🎃", "grow_sec": 3600, "yield": 30, "desc": "1小时成熟，丰收大户"},
    {"id": "herb",     "name": "药草",   "icon": "🌿", "grow_sec": 7200, "yield": 40, "desc": "2小时成熟，珍贵的粮草"},
]
CROP_BY_NAME = {c["name"]: c for c in CROPS}

FOOD_SELL_PRICE = 2            # 每单位粮食可卖金币数
UPGRADE_COSTS = {1: 150, 2: 400, 3: 800, 4: 1500}   # 升到下一级的花费

# ── 农场（雇农工 + 管家，挂机自动运作） ─────────────────
FARM_PEASANT_MAX = 5        # 每套宅子的农工上限
FARM_PEASANT_COST = 30      # 每名农工招募金币
FARM_STEWARD_COST = 200     # 管家雇佣金币
FARM_GRAIN_PER_HOUR = 2     # 每名农工每小时产粮（房屋等级越高效率越高）
FARM_RESERVE_FOOD = 50      # 管家自动卖出时粮仓保留的底线（防断粮）


# ── 数值规则 ─────────────────────────────────────────

def house_price(region) -> int:
    """买房价格：城镇地段贵、荒野便宜（地广人稀）。基础 6000，城镇 10000，危险区减 2000，最低 3000。"""
    price = 6000
    rtype = getattr(region, "region_type", "wild") or "wild"
    if rtype in ("town", "city", "village", "castle", "settlement"):
        price += 4000
    danger = int(getattr(region, "danger_level", 1) or 1)
    if danger >= 4:
        price -= 2000
    return max(3000, price)


def upgrade_cost(home: Dict) -> Optional[int]:
    lv = home.get("house_level", 1)
    if lv >= HOUSE_MAX_LEVEL:
        return None
    return UPGRADE_COSTS.get(lv, lv * 500)


def storage_capacity(home: Dict) -> int:
    return 20 + (home.get("house_level", 1) - 1) * 15


def plot_capacity(home: Dict) -> int:
    return 2 + (home.get("house_level", 1) - 1)


def shop_rate(home: Dict) -> int:
    """店铺每小时自动进账金币（随房屋等级）"""
    return 2 + (home.get("house_level", 1) - 1) * 3


# ── 状态管理 ─────────────────────────────────────────

def init_home(region_id: str) -> Dict:
    return {
        "region_id": region_id,
        "house_level": 1,
        "created_at": int(time.time()),
        "food": 0,                       # 粮仓（收获的粮食，阶段2喂军队）
        "plots": [{"crop": None, "crop_name": "", "planted_at": 0, "ready_at": 0, "status": "empty"}
                  for _ in range(plot_capacity({"house_level": 1}))],
        "storage": {"items": []},        # 储物箱（容量随等级）
        "shop": {"open": True, "last_collected": int(time.time()), "collected": 0},
        "farm": {"peasants": 0, "steward": False, "last_settle": int(time.time()), "produced": 0},
    }


def ensure_homes(state: Dict) -> List[Dict]:
    """确保 state["homes"] 存在且字段齐全（兼容旧存档）"""
    homes = state.get("homes")
    if not isinstance(homes, list):
        homes = []
        state["homes"] = homes
    for h in homes:
        h.setdefault("region_id", "")
        h.setdefault("house_level", 1)
        h.setdefault("created_at", int(time.time()))
        h.setdefault("food", 0)
        if not isinstance(h.get("plots"), list):
            h["plots"] = []
        for p in h["plots"]:
            p.setdefault("crop", None)
            p.setdefault("crop_name", "")
            p.setdefault("planted_at", 0)
            p.setdefault("ready_at", 0)
            p.setdefault("status", "empty")
        if not isinstance(h.get("storage"), dict):
            h["storage"] = {"items": []}
        h["storage"].setdefault("items", [])
        if not isinstance(h.get("shop"), dict):
            h["shop"] = {"open": True, "last_collected": int(time.time()), "collected": 0}
        h["shop"].setdefault("open", True)
        h["shop"].setdefault("last_collected", int(time.time()))
        h["shop"].setdefault("collected", 0)
        if not isinstance(h.get("farm"), dict):
            h["farm"] = {"peasants": 0, "steward": False, "last_settle": int(time.time()), "produced": 0}
        h["farm"].setdefault("peasants", 0)
        h["farm"].setdefault("steward", False)
        h["farm"].setdefault("last_settle", int(time.time()))
        h["farm"].setdefault("produced", 0)
        # 随等级补齐菜地格子
        while len(h["plots"]) < plot_capacity(h):
            h["plots"].append({"crop": None, "crop_name": "", "planted_at": 0, "ready_at": 0, "status": "empty"})
    return homes


def find_home(state: Dict, region_id: str) -> Optional[Dict]:
    homes = ensure_homes(state)
    return next((h for h in homes if h.get("region_id") == region_id), None)


def settle_plots(home: Dict):
    """惰性结算：到时间的作物标记为 ready"""
    now = int(time.time())
    for p in home.get("plots", []):
        if p.get("status") == "growing" and p.get("ready_at") and now >= p["ready_at"]:
            p["status"] = "ready"


# ── 操作 ─────────────────────────────────────────────

def buy_home(state: Dict, region, char: Dict) -> Dict:
    if find_home(state, region.region_id):
        return {"ok": False, "msg": "这片区域已经有你的宅子了。"}
    price = house_price(region)
    gold = char.get("gold", 0)
    if gold < price:
        return {"ok": False, "msg": f"金币不足：买房需要 {price} 金币，你身上只有 {gold}。"}
    char["gold"] = gold - price
    home = init_home(region.region_id)
    ensure_homes(state)
    state["homes"].append(home)
    return {"ok": True, "msg": f"你花 {price} 金币买下了「{region.name}」的一处宅子，终于有个能遮风挡雨的家了。",
            "home": home}


def upgrade_home(state: Dict, home: Dict, char: Dict) -> Dict:
    lv = home.get("house_level", 1)
    if lv >= HOUSE_MAX_LEVEL:
        return {"ok": False, "msg": "房屋已经升到顶级，再扩建就得去占领更大的地盘了。"}
    cost = UPGRADE_COSTS.get(lv, lv * 500)
    gold = char.get("gold", 0)
    if gold < cost:
        return {"ok": False, "msg": f"金币不足：扩建到 Lv.{lv + 1} 需要 {cost} 金币。"}
    char["gold"] = gold - cost
    home["house_level"] = lv + 1
    while len(home["plots"]) < plot_capacity(home):
        home["plots"].append({"crop": None, "crop_name": "", "planted_at": 0, "ready_at": 0, "status": "empty"})
    return {"ok": True, "msg": f"宅子扩建完成！房屋升到 Lv.{lv + 1}，储物箱和菜地都变大了。"}


def sleep_at_home(state: Dict, home: Dict, region) -> Dict:
    healed = []
    for key, label in (("character", "AI角色"), ("user_character", "玩家")):
        c = state.get(key)
        if c:
            c["hp"] = c.get("max_hp", c.get("hp", 0))
            c["mp"] = c.get("max_mp", c.get("mp", 0))
            healed.append(label)
    return {"ok": True, "msg": f"你在「{region.name}」的宅子里踏踏实实睡了一觉，"
                               f"{('、'.join(healed) if healed else '角色')}满血满蓝，一夜安稳无事。"}


def plant_crop(state: Dict, home: Dict, crop_name: str = "小麦") -> Dict:
    crop = CROP_BY_NAME.get(crop_name)
    if not crop:
        return {"ok": False, "msg": f"没有叫「{crop_name}」的作物。"}
    settle_plots(home)
    for p in home.get("plots", []):
        if p.get("status") == "empty":
            now = int(time.time())
            p.update({"crop": crop["id"], "crop_name": crop["name"], "planted_at": now,
                      "ready_at": now + crop["grow_sec"], "status": "growing"})
            mins = max(1, crop["grow_sec"] // 60)
            return {"ok": True, "msg": f"你在菜地上种下了{crop['name']}，约{mins}分钟后成熟，到时候记得来收。"}
    return {"ok": False, "msg": "菜地格子都占满了，等收成、或升级房屋腾出位置吧。"}


def harvest_plots(state: Dict, home: Dict) -> Dict:
    settle_plots(home)
    total = 0
    names = []
    for p in home.get("plots", []):
        if p.get("status") == "ready":
            crop = CROP_BY_NAME.get(p.get("crop_name", ""))
            y = crop["yield"] if crop else 1
            total += y
            names.append(f"{p.get('crop_name', '作物')}×{y}")
            p.update({"crop": None, "crop_name": "", "planted_at": 0, "ready_at": 0, "status": "empty"})
    if total <= 0:
        return {"ok": False, "msg": "菜地还没有成熟的作物，再等等吧。"}
    home["food"] = home.get("food", 0) + total
    return {"ok": True, "msg": f"你收获了{'、'.join(names)}，共 {total} 份粮食存入粮仓（现有 {home['food']} 份）。"}


def sell_food(state: Dict, home: Dict, qty: Optional[int] = None) -> Dict:
    food = home.get("food", 0)
    if food <= 0:
        return {"ok": False, "msg": "粮仓空空如也，没有粮食可卖。"}
    if qty is None:
        qty = food
    else:
        qty = max(1, int(qty))
    qty = min(qty, food)
    gold = qty * FOOD_SELL_PRICE
    home["food"] = food - qty
    state["character"]["gold"] = state["character"].get("gold", 0) + gold
    return {"ok": True, "msg": f"你卖出了 {qty} 份粮食，换来 {gold} 金币（粮仓剩余 {home['food']} 份）。"}


def collect_shop(state: Dict, home: Dict) -> Dict:
    """店铺挂机收钱：按距上次收取的时长 × 时薪结算"""
    shop = home["shop"]
    now = int(time.time())
    last = shop.get("last_collected") or now
    if last > now:
        last = now
    earned = int((now - last) / 3600.0 * shop_rate(home))
    shop["last_collected"] = now
    shop["collected"] = shop.get("collected", 0) + earned
    if earned <= 0:
        return {"ok": True, "msg": "店铺还没开张多久，暂时没有进账（每小时约" + str(shop_rate(home)) + "金币）。"}
    state["character"]["gold"] = state["character"].get("gold", 0) + earned
    return {"ok": True, "msg": f"店铺这段时间进账 {earned} 金币（累计营业 {shop['collected']} 金币）。"}


# ── 农场（雇农工 + 管家，自动运作） ─────────────────────

def farm_rate(home: Dict) -> int:
    """农场每小时产粮：农工数 × 基础产量 × 房屋等级加成（等级越高效率越高）"""
    lv = home.get("house_level", 1)
    peasants = (home.get("farm", {}) or {}).get("peasants", 0)
    return int(peasants * FARM_GRAIN_PER_HOUR * (1 + (lv - 1) * 0.25))


def hire_farmer(state: Dict, home: Dict, char: Dict) -> Dict:
    """雇农工：花个人金币（每套宅子最多 FARM_PEASANT_MAX 名）。农工自动种地，产量按现实时间结算进粮仓。"""
    farm = home.setdefault("farm", {})
    peasants = farm.get("peasants", 0)
    if peasants >= FARM_PEASANT_MAX:
        return {"ok": False, "msg": f"这座农场的农工已满（{FARM_PEASANT_MAX}人）。想再多雇，去别处置办宅子吧。"}
    cost = FARM_PEASANT_COST
    gold = char.get("gold", 0)
    if gold < cost:
        return {"ok": False, "msg": f"金币不足：雇一名农工需要 {cost} 金（你身上 {gold} 金）。"}
    char["gold"] = gold - cost
    farm["peasants"] = peasants + 1
    return {"ok": True,
            "msg": f"你雇来一名农工（{farm['peasants']}/{FARM_PEASANT_MAX}）。他卷起袖子下田了，农场现在每小时产粮 {farm_rate(home)} 份。"}


def hire_steward(state: Dict, home: Dict, char: Dict) -> Dict:
    """请管家：需要至少 1 名农工。有管家后农场自动收获，多余的粮自动卖掉换成金币。"""
    farm = home.setdefault("farm", {})
    if farm.get("steward"):
        return {"ok": False, "msg": "已经有管家打理农场了。"}
    if not farm.get("peasants", 0):
        return {"ok": False, "msg": "先雇至少一名农工，再请管家来打理。"}
    cost = FARM_STEWARD_COST
    gold = char.get("gold", 0)
    if gold < cost:
        return {"ok": False, "msg": f"金币不足：请管家打理需要 {cost} 金（你身上 {gold} 金）。"}
    char["gold"] = gold - cost
    farm["steward"] = True
    farm.setdefault("last_settle", int(time.time()))
    return {"ok": True, "msg": "你请来一位管家。此后农场自动收获，超过底线的粮食还会自动卖掉换成金币，不用你操心了。"}


def settle_farm(state: Dict, home: Dict) -> Dict:
    """农场惰性结算（人不在它也运作）：农工按现实时间产粮入粮仓；
    有管家则把超出底线的粮食自动卖出换金币（进个人钱包）。
    返回本次结算统计，供视图展示。"""
    farm = home.setdefault("farm", {})
    now = int(time.time())
    last = farm.get("last_settle") or now
    if last > now:
        last = now
    farm["last_settle"] = now
    hours = (now - last) / 3600.0
    grain = int(farm_rate(home) * hours)
    sold, sold_gold = 0, 0
    if grain > 0:
        home["food"] = home.get("food", 0) + grain
        farm["produced"] = farm.get("produced", 0) + grain
    if farm.get("steward") and home.get("food", 0) > FARM_RESERVE_FOOD:
        sell = home["food"] - FARM_RESERVE_FOOD
        sold_gold = sell * FOOD_SELL_PRICE
        home["food"] = FARM_RESERVE_FOOD
        sold = sell
        char = state.get("character", {})
        char["gold"] = char.get("gold", 0) + sold_gold
    return {"hours": hours, "grain": grain, "sold": sold, "gold": sold_gold}


def _inventory_qty(item: Dict) -> int:
    try:
        return max(1, int(item.get("qty", 1) or 1))
    except Exception:
        return 1


def storage_deposit(state: Dict, home: Dict, item_name: str, qty: int = 1) -> Dict:
    inv = state.get("shared_inventory", [])
    target = next((it for it in inv if it.get("name") == item_name), None)
    if not target:
        return {"ok": False, "msg": f"共享背包里没有「{item_name}」。"}
    qty = min(max(1, int(qty)), _inventory_qty(target))
    items = home["storage"]["items"]
    st = next((s for s in items if s.get("name") == item_name), None)
    if st:
        st["qty"] = st.get("qty", 0) + qty
    else:
        items.append({"name": item_name, "qty": qty})
    remaining = _inventory_qty(target) - qty
    if remaining > 0:
        target["qty"] = remaining
    else:
        inv.remove(target)
    return {"ok": True, "msg": f"你把 {qty} 份「{item_name}」存进了储物箱。"}


def storage_withdraw(state: Dict, home: Dict, item_name: str, qty: int = 1) -> Dict:
    items = home["storage"]["items"]
    target = next((s for s in items if s.get("name") == item_name), None)
    if not target:
        return {"ok": False, "msg": f"储物箱里没有「{item_name}」。"}
    qty = min(max(1, int(qty)), _inventory_qty(target))
    inv = state.setdefault("shared_inventory", [])
    st = next((x for x in inv if x.get("name") == item_name), None)
    if st:
        st["qty"] = st.get("qty", 0) + qty
    else:
        inv.append({"name": item_name, "qty": qty})
    remaining = _inventory_qty(target) - qty
    if remaining > 0:
        target["qty"] = remaining
    else:
        items.remove(target)
    return {"ok": True, "msg": f"你从储物箱取出 {qty} 份「{item_name}」。"}


# ── 视图（供网页/接口使用，不写回存档）──────────────────

def get_home_view(state: Dict, world_map=None) -> Dict:
    homes = ensure_homes(state)
    name_map = {}
    if world_map is not None:
        for h in homes:
            r = world_map.get_region(h.get("region_id"))
            name_map[h.get("region_id")] = r.name if r else h.get("region_id")
    now = int(time.time())
    result = []
    for h in homes:
        settle_plots(h)
        settle_farm(state, h)
        farm = h.get("farm", {})
        plots = []
        for p in h.get("plots", []):
            item = dict(p)
            if p.get("status") == "growing" and p.get("ready_at"):
                item["remaining"] = max(0, p["ready_at"] - now)
            plots.append(item)
        result.append({
            "region_id": h.get("region_id"),
            "region_name": name_map.get(h.get("region_id"), h.get("region_id")),
            "house_level": h.get("house_level", 1),
            "max_level": HOUSE_MAX_LEVEL,
            "upgrade_cost": upgrade_cost(h),
            "plots": plots,
            "plot_capacity": plot_capacity(h),
            "food": h.get("food", 0),
            "storage": h.get("storage", {"items": []}),
            "storage_capacity": storage_capacity(h),
            "shop": h.get("shop", {}),
            "shop_rate": shop_rate(h),
            "farm": {"peasants": farm.get("peasants", 0), "peasant_max": FARM_PEASANT_MAX,
                     "steward": bool(farm.get("steward")), "rate": farm_rate(h),
                     "produced": farm.get("produced", 0),
                     "peasant_cost": FARM_PEASANT_COST, "steward_cost": FARM_STEWARD_COST},
        })
    return {"homes": result, "crops": CROPS, "food_sell_price": FOOD_SELL_PRICE,
            "house_max_level": HOUSE_MAX_LEVEL, "farm_peasant_max": FARM_PEASANT_MAX,
            "farm_reserve_food": FARM_RESERVE_FOOD}
