"""
场景故事反馈 Agent — 分段生成剧情，用户选择后才推进

核心设计：
- 不预生成全天计划，而是根据用户选择逐段推进
- 每段生成：场景描述 + 2-4个选项
- 用户选择后：LLM 叙事 + 数值系统判定结果
- 支持自由输入行动（不只限于预设选项）
"""
import json
import re
from typing import Dict, List, Optional

from simlife.backend.world_simulation import WorldSimulation


from simlife.backend.intent_classifier import classify_action


def _hook_inject_mode(action: str) -> str:
    """向后兼容的薄封装：真正的意图判定在 intent_classifier（独立于剧情）。"""
    try:
        return classify_action(action).get("hook_mode", "soft")
    except Exception:
        return "soft"


class StoryAgent:
    """场景故事反馈 Agent"""

    def __init__(self, llm_client):
        self.llm = llm_client

    def _build_world_context(self, state: Dict) -> str:
        """构建世界观约束 — 区域驱动：
        先注入全局核心设定（世界背景），再注入玩家当前所在区域的完整本地设定。
        数据源优先级：
          1) world_manager 的区域独立文件（<world_id>/regions/<region>.json）
          2) 跨区域关系文件（<world_id>/relations.json）
          3) 兼容旧结构（world_setting.geography.regions 内嵌）
        """
        ws = state.get("world_setting", {})
        if not ws or not isinstance(ws, dict):
            return ""

        parts = []
        parts.append(f"世界：{ws.get('world_name', '未知')}（{ws.get('world_type', '未知')}）")

        # ── 1. 尝试从区域文件加载（新架构优先）──
        region_ctx, relations_ctx = "", ""
        try:
            from simlife.worlds import world_manager as wm
            world_id = ws.get("world_id", "")
            if world_id:
                # 确定当前区域
                region_name = self._get_current_region_name(state, ws)
                if region_name:
                    region = wm.load_region(world_id, region_name)
                    if region:
                        region_ctx = wm.build_region_context(region, ws)
                        # 注入跨区域关系
                        relations = wm.load_relations(world_id)
                        cur_rid = region.get("id", "")
                        relations_ctx = wm.build_relations_context(relations, cur_rid)
        except Exception:
            region_ctx, relations_ctx = "", ""

        # ── 2. 区域文件未命中时，从 world_map 中获取区域数据 ──
        if not region_ctx:
            # 优先从 world_map 的区域数据构建上下文
            wm_data = state.get("world_map", {})
            wm_regions = wm_data.get("regions", {})
            cur_region_id = wm_data.get("current_region_id", "")
            cur_location = state.get("story", {}).get("current_location", "")
            # 尝试匹配当前区域
            region_data = None
            for rid, rdata in wm_regions.items():
                if rid == cur_region_id or rid == cur_location or rdata.get("name") == cur_location:
                    region_data = rdata
                    break
            if region_data:
                r_name = region_data.get("name", cur_location or "未知")
                r_desc = region_data.get("description", "")
                r_type = region_data.get("region_type", "")
                r_danger = region_data.get("danger_level", 0)
                type_label = {"town": "城镇", "wild": "野外", "dungeon": "地下城", "boss_lair": "Boss巢穴", "secret": "隐秘区域"}.get(r_type, r_type)
                region_ctx = f"【当前区域】{r_name}（{type_label}，危险等级{r_danger}）\n{r_desc}"
            else:
                # 最终回退到内嵌 regions（统一调用 world_manager.build_region_context）
                current_region = self._resolve_current_region(state, ws)
                if current_region:
                    try:
                        from simlife.worlds import world_manager as wm
                        region_ctx = wm.build_region_context(current_region, ws)
                    except Exception:
                        region_ctx = self._build_region_context(current_region, ws)
                else:
                    regions = ws.get("geography", {}).get("regions", [])
                    if not regions:
                        # 新版世界设定用 geography.grid 结构存放区域
                        grid = ws.get("geography", {}).get("grid") or {}
                        regions = grid.get("main_regions") or grid.get("regions") or []
                    if regions:
                        names = [r.get("name", "") for r in regions[:6] if isinstance(r, dict)]
                        region_ctx = f"已知区域：{'、'.join(names)}"

        # ── 当前区域独立剧情（区域自己的故事，委托按区域生成）──
        region_story_ctx = self._build_region_story_ctx(state, ws)

        # ── 3. 世界地理概述 ──
        geo_overview = ws.get("geography", {}).get("overview", "")
        if geo_overview:
            parts.append(f"【世界地理】{geo_overview[:200]}")

        # ── 4. 当前区域本地设定 + 区域剧情 + 跨区域关系 ──
        if region_ctx:
            parts.append(region_ctx)
        if region_story_ctx:
            parts.append(region_story_ctx)
        if relations_ctx:
            parts.append(relations_ctx)

        return "\n".join(parts)

    def _build_region_story_ctx(self, state: Dict, ws: Dict) -> str:
        """当前区域的独立剧情进度（story_state/story_progress/completed，存于区域文件）。
        区域独立原则：区域有自己的生活，委托只出本区故事；区域完结后不再出新委托。"""
        try:
            from simlife.worlds import world_manager as wm
            world_id = ws.get("world_id", "")
            if not world_id:
                return ""
            # 候选区域：优先 world_map 的区域 id（current_location 可能是子场景名，不可靠）
            _wm_map = state.get("world_map") or {}
            candidates = [
                str(_wm_map.get("current_region_id", "") or "").strip(),
                str(_wm_map.get("current_region", "") or "").strip(),
                str(state.get("story", {}).get("current_location", "") or "").strip(),
            ]
            region = None
            for c in candidates:
                if not c:
                    continue
                region = wm.load_region(world_id, c)
                if region:
                    break
            if not region:
                return ""
            lines = []
            story = str(region.get("story_state") or region.get("story_progress") or "").strip()
            if story:
                lines.append(story)
            if region.get("completed"):
                lines.append("（该区域的核心故事已完结，不再产生新的区域委托）")
            if not lines:
                return ""
            return "【当前区域剧情】\n" + "\n".join(lines)
        except Exception:
            return ""

    def _get_current_region_name(self, state: Dict, ws: Dict) -> str:
        """获取当前所在区域名（候选：地点名/区域id/地图当前区域）"""
        candidates = [
            state.get("story", {}).get("current_location", ""),
            state.get("world_map", {}).get("current_region", ""),
            state.get("world_map", {}).get("current_region_id", ""),
        ]
        for c in candidates:
            if c:
                c = str(c).strip()
                if c:
                    return c
        return ""

    def _build_environment_desc(self, state: Dict) -> str:
        """将死亡模式独立环境层（昼夜/天气/室内外）格式化为剧情叙事可感知的文本"""
        try:
            env = state.get("environment") or {}
            if not isinstance(env, dict):
                return ""
            phase = env.get("day_phase_name", "")
            weather = env.get("current_weather_name", "")
            indoor = env.get("is_indoor", False)
            if not phase and not weather:
                return ""
            indoor_desc = "室内" if indoor else "室外"
            return f"当前环境：{phase} · {weather} · {indoor_desc}（请让场景感知并体现当前的天色与天气氛围）"
        except Exception:
            return ""

    def _resolve_current_region(self, state: Dict, ws: Dict):
        """根据当前状态解析玩家所在区域对象（优先匹配区域名）"""
        regions = ws.get("geography", {}).get("regions", [])
        if not regions or not isinstance(regions, list):
            return None
        regions = [r for r in regions if isinstance(r, dict)]

        # 候选：当前地点名、区域id、地图当前区域名
        candidates = []
        cur_loc = state.get("story", {}).get("current_location", "")
        region_id = state.get("world_map", {}).get("current_region_id", "")
        cur_region_name = state.get("world_map", {}).get("current_region", "")

        for c in (cur_loc, cur_region_name, region_id):
            if c:
                candidates.append(str(c).strip())

        # 精确匹配区域名
        for name in candidates:
            for r in regions:
                if r.get("name") and r.get("name").lower() == name.lower():
                    return r
        # 模糊匹配（区域名含在地点里，或反之）
        for name in candidates:
            for r in regions:
                rn = (r.get("name") or "").lower()
                if rn and (rn in name.lower() or name.lower() in rn):
                    return r
        return None

    def _build_region_context(self, region: Dict, ws: Dict) -> str:
        """构建当前区域的完整本地设定（地理/气候/地点/危险/势力/NPC）"""
        parts = []
        rname = region.get("name", "未知区域")
        parts.append(f"【当前区域：{rname}】")

        desc = region.get("description", "")
        climate = region.get("climate", "")
        if desc:
            parts.append(f"环境：{desc[:260]}")
        if climate:
            parts.append(f"气候：{climate[:100]}")

        key_locs = region.get("key_locations", [])
        if key_locs:
            parts.append(f"关键地点：{'、'.join(key_locs[:5])}")

        # 区域危险/怪物（带特性）
        region_dangers = region.get("dangers", [])
        monster_types = ws.get("dangers", {}).get("monster_types", [])
        if region_dangers:
            parts.append(f"本区危险：{'、'.join(region_dangers[:5])}")
        elif monster_types:
            names = [m.get("name", str(m)) for m in monster_types[:4] if isinstance(m, dict)]
            parts.append(f"常见怪物：{'、'.join(names)}")

        # ── 本区驻留势力（大势力跨区域，注入理念/领袖/立场）──
        factions = ws.get("factions", [])
        active_factions = []
        if factions:
            for f in factions[:3]:
                if isinstance(f, dict):
                    parts.append(
                        f"势力『{f.get('name','?')}』：{str(f.get('ideology') or f.get('description') or '')[:120]}"
                        f"{'，领袖：' + str(f.get('leader')) if f.get('leader') else ''}"
                    )
            active_factions = [f.get("name", "") for f in factions[:3] if isinstance(f, dict)]

        # ── 本区可交互 NPC（由势力/区域派生，保证与世界观一致）──
        npcs = self._derive_region_npcs(region, active_factions)
        if npcs:
            parts.append(f"本区人物：{'；'.join(npcs)}")

        return "\n".join(parts)

    def _derive_region_npcs(self, region: Dict, active_factions: list) -> list:
        """基于区域和势力派生本区NPC（规则化，不额外调LLM）"""
        rname = (region.get("name") or "").lower()
        key_locs = region.get("key_locations", [])
        locs_str = "，".join(key_locs[:3]) if key_locs else rname

        npcs = []
        # 取主要势力名（大势力在此区域的代表）
        main_faction = active_factions[0] if active_factions else "当地势力"

        # 通用但贴合区域的NPC类型
        if "forest" in rname or "wood" in rname or "magic" in rname:
            npcs.append(f"{main_faction}在此镇守的队长")
            npcs.append(f"{locs_str}的本地猎人/药师")
        elif "water" in rname or "lake" in rname or "river" in rname or "iron" in rname:
            npcs.append(f"{main_faction}在港口/矿区的管事")
            npcs.append(f"{locs_str}的船夫/矿工")
        elif "high" in rname or "wind" in rname or "sky" in rname:
            npcs.append(f"{main_faction}在高空据点的观察员")
            npcs.append(f"{locs_str}的风向导航员")
        elif "shadow" in rname or "dark" in rname or "tenebr" in rname:
            npcs.append(f"{main_faction}潜伏在此的密探")
            npcs.append(f"{locs_str}的守夜人")
        else:
            npcs.append(f"{locs_str}的{main_faction}联络人")
            npcs.append(f"{locs_str}的本地旅店老板")

        # 若区域有首领/守护者描述，补充
        return npcs[:3]

    def _build_character_context(self, state: Dict) -> str:
        """构建角色状态（含用户同伴角色）"""
        char = state.get("character", {})
        stats = char.get("stats", {})

        parts = [
            f"角色：{char.get('name', '无名')}（{char.get('class_name', '战士')} Lv.{char.get('level', 1)}）",
            f"HP: {char.get('hp', 0)}/{char.get('max_hp', 0)}",
            f"MP: {char.get('mp', 0)}/{char.get('max_mp', 0)}",
            f"属性：力量{stats.get('strength',5)} 敏捷{stats.get('agility',5)} 智力{stats.get('intelligence',5)} 体质{stats.get('vitality',5)} 运气{stats.get('luck',5)}",
            f"技能：{'、'.join(char.get('skills', [])) or '无'}",
            f"装备：{'、'.join([e.get('name','') for e in char.get('equipment', [])]) or '无'}",
            f"金币：{char.get('gold', 0)}",
        ]

        # 用户同伴角色（重要：让LLM知道有两个主角一起冒险）
        user_char = state.get("user_character", {})
        if user_char.get("class_name") or user_char.get("name"):
            u_stats = user_char.get("stats", {})
            parts.append("")
            parts.append(f"同伴：{user_char.get('name', '用户')}（{user_char.get('class_name', '冒险者')} Lv.{user_char.get('level', 1)}）")
            parts.append(f"同伴HP: {user_char.get('hp', 0)}/{user_char.get('max_hp', 0)}")
            parts.append(f"同伴MP: {user_char.get('mp', 0)}/{user_char.get('max_mp', 0)}")
            parts.append(f"同伴属性：力量{u_stats.get('strength',5)} 敏捷{u_stats.get('agility',5)} 智力{u_stats.get('intelligence',5)} 体质{u_stats.get('vitality',5)} 运气{u_stats.get('luck',5)}")
            parts.append(f"同伴技能：{'、'.join(user_char.get('skills', [])) or '无'}")
            parts.append(f"同伴装备：{'、'.join([e.get('name','') for e in user_char.get('equipment', [])]) or '无'}")
            parts.append(f"（{char.get('name', 'AI')} 与 {user_char.get('name', '用户')} 是一起冒险的同伴，行动中提到「两人」「我们」「他俩」时，默认就是指他们俩，不要写成其他NPC）")

        # 战斗状态（让 LLM 知道当前是否在战斗中）
        in_combat = state.get("in_combat", False)
        enemies = state.get("enemies", [])
        if in_combat and enemies:
            alive = [e for e in enemies if e.get("hp", 0) > 0]
            if alive:
                _enemy_descs = [f"{e.get('name','?')}(HP:{e.get('hp',0)})" for e in alive]
                parts.append("")
                parts.append(f"【战斗中】当前敌人：{', '.join(_enemy_descs)}")
                parts.append("战斗正在进行，叙事应描述交锋过程，不要生成新敌人或切换地点。")
            else:
                parts.append("")
                parts.append("【战斗中】所有敌人已被击败，战斗即将结束。")
        return "\n".join(parts)

    def _build_story_context(self, state: Dict, hook_mode: str = "soft") -> str:
        """构建故事上下文（最近5段，含行动和结果 + 未解决的剧情钩子）"""
        history = state.get("story", {}).get("history", [])
        if not history:
            return "（故事刚刚开始）"

        # 检查最近一条历史是否有战斗胜利，如有则在上下文最前面突出警告
        combat_warning = ""
        last_h = history[-1] if history else {}
        if last_h.get('combat_result') and last_h['combat_result'].get('victory'):
            _defeated = last_h['combat_result'].get('enemies_defeated', [])
            _defeated_str = "、".join(_defeated) if _defeated else "所有敌人"
            combat_warning = f"⚠️【重要·最近战斗结果】{_defeated_str} 已在上一回合被全部击败并死亡。叙事中绝不能让这些已死亡的敌人再次出现或还活着，应描述战后的场景（清理战场、休整、推进剧情）。\n\n"

        recent = history[-5:]
        parts = []
        for h in recent:
            chapter = h.get('chapter', 1)
            action = h.get('action', '')
            summary = h.get('summary', '')
            outcome = h.get('outcome', '')
            # 显示战斗结果
            combat_info = ""
            if h.get('combat_result'):
                cr = h['combat_result']
                if cr.get('victory'):
                    defeated = ', '.join(cr.get('enemies_defeated', []))
                    combat_info = f" [战斗胜利：击败{defeated}]"
                else:
                    combat_info = f" [战斗进行中：{cr.get('combat_summary', '')}]"
            if action:
                parts.append(f"[第{chapter}章] 行动：{action}\n结果：{summary}（{outcome}）{combat_info}")
            else:
                parts.append(f"[第{chapter}章] {summary}{combat_info}")
        text = combat_warning + "\n".join(parts)

        # 附加未解决的剧情钩子（按 hook_mode 决定是否/多强注入）
        hooks = state.get("story", {}).get("unresolved_hooks", [])
        if hooks and hook_mode != "off":
            if hook_mode == "force":
                text += "\n\n【必须承接的剧情钩子】（本轮行动与旧线索相关，叙事必须呼应其中至少一个）"
            else:
                text += ("\n\n【可选的剧情钩子】（不强制承接：只在与当前场景自然相关时轻描一笔；"
                         "无关就忽略，不得硬塞旧悬念或把角色拽回旧剧情）")
            for hook in hooks[-4:]:  # 最近 4 个钩子
                text += f"\n- {hook}"

        # 附加剧情线（关键设定，防止前后矛盾）
        plot_threads = state.get("plot_threads", [])
        active_threads = [t for t in plot_threads if t.get("status") in ("introduced", "active")]
        if active_threads:
            text += "\n\n【剧情线·必须遵守】"
            for t in active_threads:
                title = t.get("title", "")
                facts = "；".join(t.get("key_facts", []))
                text += f"\n▶ {title}：{facts}"

        # 附加剧情摘要（长期记忆）
        story_summary = state.get("story_summary", "")
        if story_summary:
            text += f"\n\n【剧情摘要】\n{story_summary}"

        # 附加《世界状态·不可更改》：冲突弧/承诺/既定事实——叙事必须遵守，不得编造世界真相
        try:
            world_sim_blob = WorldSimulation.build_world_facts_blob(state)
            if world_sim_blob:
                text += "\n\n「世界状态·不可更改」\n" + world_sim_blob
        except Exception:
            pass

        return text

    def _build_settlement_context(self, state: Dict) -> str:
        """构建经营概况上下文（程序式：家园/领地数据直接拼字符串，不经过LLM生成）。
        让 LLM 承接经营线（收成/税收/士兵/兵营升级），避免剧情与家园军事脱节。
        玩家/角色去其他区域探索时，这些数据照常由 settle_realm_by_day 惰性结算更新，
        每次 generate_scene 都重新读取，保证永远是最新快照。"""
        try:
            homes = state.get("homes", []) or []
            realm = state.get("realm", {}) or {}
            res = realm.get("resources", {}) or {}
            owned = realm.get("regions", []) or []

            # 家园：宅子等级/粮仓/田地
            house_lines = []
            for h in homes:
                if not isinstance(h, dict):
                    continue
                lv = int(h.get("house_level", 1) or 1)
                food = int(h.get("food", 0) or 0)
                plots = h.get("plots") or []
                planted = sum(1 for p in plots if isinstance(p, dict) and p.get("crop"))
                plot_str = f"田{len(plots)}块" + (f"(已种{planted})" if planted else "")
                house_lines.append(f"宅子Lv{lv}（粮仓{food}粮、{plot_str}）")

            # 领地：块数/兵营/军队/资源
            realm_parts = []
            if owned:
                realm_parts.append(f"领地{len(owned)}块")
            blv = int(realm.get("barracks_level", 1) or 1)
            if blv > 1:
                realm_parts.append(f"兵营Lv{blv}")
            army_total_n = sum(int(g.get("count", 0) or 0) for g in realm.get("army", []) or [])
            if army_total_n > 0:
                realm_parts.append(f"兵{army_total_n}名")
            res_parts = []
            for k, label in (("gold", "金"), ("food", "粮"), ("wood", "木"), ("stone", "石"), ("population", "人口")):
                v = int(res.get(k, 0) or 0)
                if v > 0:
                    res_parts.append(f"{label}{v}")
            if res_parts:
                realm_parts.append("、".join(res_parts))

            parts = house_lines
            if realm_parts:
                parts.append("；".join(realm_parts))
            if not parts:
                return ""
            return "\n【📦经营概况】" + "；".join(parts)
        except Exception:
            return ""

    def generate_scene(self, state: Dict, map_context: str = "") -> Dict:
        """
        生成新场景：场景描述 + 2-4个选项。
        不预生成后续内容，等用户选择后再推进。
        map_context: 地图上下文信息（区域、怪物、NPC等）
        """
        char = state.get("character", {})
        world_ctx = self._build_world_context(state)
        char_ctx = self._build_character_context(state)
        # 用上一条行动判断钩子强度：逃离/休闲不注入，追查/赴约强制，其余可选
        _last_action = ""
        try:
            _hist = state.get("story", {}).get("history") or []
            if _hist:
                _last_action = str(_hist[-1].get("action", "") or "")
        except Exception:
            pass
        story_ctx = self._build_story_context(state, hook_mode=_hook_inject_mode(_last_action))
        settlement_ctx = self._build_settlement_context(state)
        chapter = state.get("story", {}).get("current_chapter", 1)
        day = state.get("play_time_days", 1)

        # 当前场景提示
        current_scene = state.get("story", {}).get("scene_description", "")
        current_location = state.get("story", {}).get("current_location", "")

        # 环境氛围（昼夜/天气/室内外）——死亡模式独立环境层，注入剧情让场景感知天气时间
        env_desc = self._build_environment_desc(state)

        # ── 隐藏结局方向提示（仅系统可见，不透露结局）──
        ending_hint = ""
        ending_region_hint = ""
        try:
            ending_data = state.get("hidden_ending")
            if ending_data and not ending_data.get("triggered", False):
                from simlife.backend.ending_system import HiddenEnding
                ending = HiddenEnding.from_dict(ending_data)
                stage = ending.get_current_stage()
                # ── 主线定点化：只有当前区域与主线阶段相关才注入【世界暗流】。
                #    arrival（指定区域）/explore（指定类型区域）只在这些区域提示；
                #    combat/collect/task/climax 绑怪/物品/任务不绑区域，保持全局推进。
                #    无关区域【世界暗流】完全不提，纯自由探索，避免"处处是主线"。
                _cur_wm = state.get("world_map") or {}
                _cur_rid = str(_cur_wm.get("current_region_id", "") or "")
                _cur_reg = (_cur_wm.get("regions") or {}).get(_cur_rid) or {}
                _cur_type = str(_cur_reg.get("region_type", "") or "")
                _inject = True
                if stage:
                    _st = stage.get("type", "")
                    if _st == "arrival":
                        _target = stage.get("conditions", {}).get("region_id", "")
                        _inject = bool(_target) and _cur_rid == _target
                    elif _st == "explore":
                        _target_type = stage.get("conditions", {}).get("region_type", "")
                        _inject = bool(_target_type) and _cur_type == _target_type
                if _inject:
                    hint = ending.get_stage_hint()
                    if hint:
                        ending_hint = f"【世界暗流】{hint}"
                    if stage:
                        stage_type = stage.get("type", "")
                        conditions = stage.get("conditions", {})
                        if stage_type == "arrival":
                            target_region = conditions.get("region_id", "")
                            if target_region:
                                ending_region_hint = f"（暗中引导：角色的探索方向应逐步指向『{target_region}』，但不是强制的）"
                        elif stage_type == "explore":
                            target_type = conditions.get("region_type", "")
                            type_label = {"town": "城镇", "wild": "野外", "dungeon": "地下城", "boss_lair": "Boss巢穴", "secret": "隐秘区域"}.get(target_type, target_type)
                            if target_type:
                                ending_region_hint = f"（暗中引导：角色应逐步前往未探索的{type_label}区域探索）"
        except Exception:
            pass

        # ── 区域完成状态约束 ──
        region_completed_hint = ""
        try:
            wm_data = state.get("world_map", {})
            wm_regions = wm_data.get("regions", {})
            cur_region_id = wm_data.get("current_region_id", "")
            if cur_region_id and cur_region_id in wm_regions:
                rdata = wm_regions[cur_region_id]
                if rdata.get("completed", False):
                    region_completed_hint = f"\n【区域已完成】当前区域『{rdata.get('name', '')}』的探索已经完成。场景不应在此区域生成新的冲突或任务，叙事应自然收尾并引导角色前往其他区域。\n"
        except Exception:
            pass

        # ── 野区清剿状态约束（叙事中的怪物数量与清剿进度一致，避免「巢穴只有3只怪」这类矛盾）──
        wild_clearing_hint = ""
        try:
            wm_data = state.get("world_map", {})
            wm_regions = wm_data.get("regions", {})
            cur_region_id = wm_data.get("current_region_id", "")
            if cur_region_id and cur_region_id in wm_regions:
                rdata = wm_regions[cur_region_id]
                if rdata.get("owner") is None:
                    _total = int(rdata.get("wild_beasts") or 0)
                    _left = int(rdata.get("wild_beasts_left") if rdata.get("wild_beasts_left") is not None else _total)
                    if _total > 0:
                        _act = "活跃" if _left > _total * 0.5 else ("渐弱" if _left > _total * 0.1 else "濒临溃散")
                        wild_clearing_hint = (
                            f"\n【野区清剿】当前区域『{rdata.get('name', '')}』是无主野区，野怪还剩 {_left}/{_total} 只（{_act}）。"
                            f"场景中的野怪数量应与剩余规模匹配：剩得多时成群结队（一次撞见数只至十余只），"
                            f"快清完时零零散散，剩≤10%时会出现一只兽王头目。"
                            f"若已清剿殆尽，应提示玩家可去「军事·领地」页占领此地修建住房/兵营。\n")
        except Exception:
            pass

        prompt = f"""你是死亡模式人生模拟器的叙事Agent。请为角色生成下一段场景。

【世界观】
{world_ctx}

【角色状态】
{char_ctx}

{settlement_ctx}

【故事背景】（最近行动记录）
{story_ctx}
当前：第{chapter}章 · 第{day}天
当前地点：{current_location or '未知（刚开始冒险）'}
{env_desc}

【地图信息】
{map_context or '（无地图信息）'}

{ending_hint}

{ending_region_hint}

{region_completed_hint}

{wild_clearing_hint}

【设计原则】
1. 场景必须有明确的地点名称，地点要在世界观范围内，不能随意跳跃
2. 场景要有紧张感和危险可能，但不一定每场都战斗
3. 选项要有策略性：不同选项对应不同风险/收益
4. 选项中至少包含一个"冒险"选项和一个"保守"选项
5. 场景描述要沉浸，2-4句话描述环境和氛围，必须提到角色所在的地点
6. 不要透露选项背后的具体数值后果，保持信息不对称
7. 严格贴合世界观，不出现世界观外的元素
8. 场景可以是：探索、遭遇战、NPC互动、陷阱、休息点、宝箱等
9. 【地点连续性·最重要】新场景必须承接上一段行动的结果。如果上一段行动在某个地点发生，新场景必须在同一地点或合理延伸的相邻地点。绝不能凭空跳转到与上一段行动无关的地点。
9a.【区域一致性·最重要】玩家当前区域已在【世界观】的"【当前区域】"列出。所有场景必须在当前区域的真实设定范围内发生：只能使用该区域的【关键地点】【本区危险】【本区人物】【驻留势力】，绝不能凭空发明该区域不存在的地点、势力或生物。
10. 如果故事背景中显示角色刚到达某处，新场景应描述该处的环境，而非其他地方
11. 如果地图信息中有NPC，场景中可以包含与NPC互动的选项
12. 如果地图信息中有怪物，场景中可以包含战斗或躲避的选项
13. 如果地图信息中有BOSS，高风险选项可以触发BOSS战
14. 【剧情终点约束】每个区域和剧情线都应有自然终点。如果区域已完成或主线线索已明朗，场景不应生成新的分支冲突或任务，而应让故事自然收尾并引导角色前往最终方向。不要为了延续而无限生成新内容。
15. 【经营承接·📦经营概况】若【📦经营概况】显示有宅子/领地/兵营/军队，场景应自然承接经营线：收成、税收、士兵、兵营升级等可作为剧情素材或支线诱因（如路过自家领地、收到领地信使的汇报、粮仓见底引发的烦恼），绝不得否认或无视家园/领地的存在；若【📦经营概况】为空（暂无家园/领地），则忽略本条。

返回JSON格式：
{{
  "scene_id": "scene_唯一英文id",
  "location": "具体地点名称（必须与上一段行动的地点一致或相邻）",
  "description": "场景描述（2-4句，沉浸式，必须包含地点信息，必须承接上一段行动的结果）",
  "choices": [
    {{"id": "A", "text": "选项描述", "risk": "low/medium/high", "type": "combat/explore/social/escape/rest/trade"}},
    {{"id": "B", "text": "选项描述", "risk": "low/medium/high", "type": "combat/explore/social/escape/rest/trade"}},
    ...
  ]
}}

只返回JSON，不要其他文字。"""

        try:
            response = self.llm.generate(prompt, max_tokens=800, temperature=0.85, thinking=False)
            response = response.strip()
            # 清理 LLM 输出：提取 JSON
            result = self._extract_json(response)

            # 如果返回数组，取第一个
            if isinstance(result, list):
                result = result[0] if result and isinstance(result[0], dict) else {}

            if not isinstance(result, dict):
                return self._default_scene(chapter, day)

            return {
                "scene_id": str(result.get("scene_id", f"scene_{chapter}_{day}")),
                "location": str(result.get("location", "")),
                "description": str(result.get("description", "")),
                "choices": [
                    {
                        "id": str(c.get("id", chr(65 + i))),
                        "text": str(c.get("text", "")),
                        "risk": str(c.get("risk", "medium")),
                        "type": str(c.get("type", "explore")),
                    }
                    for i, c in enumerate(result.get("choices", [])[:4])
                    if isinstance(c, dict)
                ],
            }
        except Exception as e:
            print(f"[DeathMode] 场景生成失败: {e}")
            return self._default_scene(chapter, day)

    def process_action(self, state: Dict, action: str, action_type: str = "choice", sender: str = "user") -> Dict:
        """
        处理用户行动，生成叙事结果。
        action: 用户选择的选项ID 或 自由输入的行动描述
        action_type: "choice" (选择预设选项) / "free" (自由输入)
        sender: "user"（用户发的指令）或 "ai"（系统角色发的指令，行动中的「我」指AI角色）
        返回: {"narrative": "叙事文本", "outcome": "...", "combat_triggered": bool}
        """
        char = state.get("character", {})
        user_char = state.get("user_character", {})
        world_ctx = self._build_world_context(state)
        char_ctx = self._build_character_context(state)
        current_scene = state.get("story", {}).get("scene_description", "")
        current_location = state.get("story", {}).get("current_location", "")
        env_desc = self._build_environment_desc(state)
        choices = state.get("story", {}).get("choices", [])

        # 构建可移动方向上下文（供LLM知道哪些方向可走）
        _avail_dirs = state.get("story", {}).get("available_directions", [])
        directions_ctx = ""
        if _avail_dirs:
            _dir_parts = []
            for _d in _avail_dirs:
                if _d.get("has_region") and _d.get("explored"):
                    _dir_parts.append(f"{_d['direction']}→{_d['region_name']}")
                elif _d.get("has_region"):
                    _dir_parts.append(f"{_d['direction']}→未探索")
                else:
                    _dir_parts.append(f"{_d['direction']}→未知区域")
            directions_ctx = f"可移动方向：{'、'.join(_dir_parts)}（移动由系统自动处理，你只需描述当前区域内的行动）"

        # ── 构建最近行动历史（让LLM知道之前发生了什么）──
        history = state.get("story", {}).get("history", [])
        recent_history = history[-5:] if history else []  # 最近5条
        history_ctx = ""
        if recent_history:
            history_lines = []
            for h in recent_history:
                _act = h.get("action", "")
                _sum = h.get("summary", "")
                _loc = h.get("location", "")
                _combat = h.get("combat_result")
                _combat_info = ""
                if _combat:
                    if _combat.get("victory"):
                        _defeated = "、".join(_combat.get("enemies_defeated", [])) or "所有敌人"
                        _combat_info = f" [✅战斗胜利：{_defeated}已被全部击败并死亡，不能再出现]"
                    else:
                        _combat_info = f" [⚔️战斗中：{_combat.get('combat_summary', '')}]"
                if _act and _sum:
                    history_lines.append(f"  • 行动：{_act}\n    结果：{_sum[:120]}{_combat_info}" + (f"（地点：{_loc}）" if _loc else ""))
            if history_lines:
                history_ctx = "【最近行动记录】（必须保持连续性，不能与以下内容矛盾）\n" + "\n".join(history_lines) + "\n"

            # 如果最近一条是战斗胜利，在history_ctx最前面加醒目警告
            _last = recent_history[-1] if recent_history else {}
            if _last.get("combat_result") and _last["combat_result"].get("victory"):
                _defeated = "、".join(_last["combat_result"].get("enemies_defeated", [])) or "所有敌人"
                history_ctx = f"⚠️【重要·上一回合战斗结果】{_defeated} 已在上一回合被全部击败并死亡。叙事中绝不能让这些已死亡的敌人再次出现或还活着，应描述战后的场景（清理战场、休整、推进剧情、引出新威胁）。\n\n" + history_ctx

        # ── 重复行动检测：连续3次做同一类事 → 强制收尾 ──
        repeat_action_hint = ""
        try:
            _actions_in_history = [h.get("action", "") for h in recent_history if h.get("action")]
            _current_action = (action or "").strip()
            if len(_actions_in_history) >= 3 and _current_action:
                # 取当前行动的前几个字符作为关键词（如"继续封印"→"封印"）
                import re
                _current_keywords = re.findall(r'[\u4e00-\u9fff]{2,}', _current_action)  # 提取中文词
                _similar_count = 0
                for _past in _actions_in_history[-3:]:
                    _past_keywords = set(re.findall(r'[\u4e00-\u9fff]{2,}', _past))
                    if _current_keywords and _past_keywords:
                        # 检查是否有共同的关键词
                        _common = set(_current_keywords) & _past_keywords
                        if _common:
                            _similar_count += 1
                if _similar_count >= 2:
                    repeat_action_hint = (
                        "\n⚠️【重复行动警告·关键】用户已经连续{0}次做同一类行动（{1}）。"
                        "这条剧情线必须在此回合自然收尾，不能再留悬念，不能再生成新的转折或意外。"
                        "叙事应直接描述行动的结果——成功或失败，然后让场景切换或推进到下一步。"
                        "绝不能再生成类似'但暗处还有东西在动'、'似乎还未完全解决'、'某种力量仍在涌动'等延续性描述。\n"
                    ).format(_similar_count + 1, "、".join(_current_keywords[:2]))
        except Exception:
            pass

        # 未解决的剧情钩子：按本轮行动意图决定强度（逃离/休闲→不注入）
        hooks = state.get("story", {}).get("unresolved_hooks", [])
        _hook_mode = _hook_inject_mode(action)
        hooks_ctx = ""
        if hooks and _hook_mode != "off":
            if _hook_mode == "force":
                hooks_ctx = ("【必须承接的剧情钩子】\n"
                             + "\n".join(f"  - {h}" for h in hooks)
                             + "\n（本轮行动与旧线索相关，必须显式呼应其中至少一个）\n")
            else:
                hooks_ctx = ("【可选的剧情钩子】（不强制承接：只在与本轮行动自然相关时轻描一笔；"
                             "无关就忽略，绝不为了呼应而硬塞旧悬念或把角色拽回旧剧情）\n"
                             + "\n".join(f"  - {h}" for h in hooks) + "\n")

        # 已击败的特殊敌人列表（只有elite/boss，小怪不屏蔽）
        defeated_unique = state.get("defeated_unique_enemies", [])
        defeated_ctx = ""
        if defeated_unique:
            recent_defeated = defeated_unique[-15:]  # 最近15个特殊敌人
            defeated_ctx = f"【已击败的特殊敌人·绝不能复活】以下精英/Boss已被击败并死亡，叙事中绝不能让它们再次出现、还活着或重新战斗：{', '.join(recent_defeated)}\n"

        # ── 已死亡NPC记录（坏人路线核心：杀死的NPC绝不能复活）──
        npc_death_records = state.get("npc_death_records", [])
        npc_death_ctx = ""
        if npc_death_records:
            recent_dead = npc_death_records[-10:]  # 最近10个死亡NPC
            dead_lines = []
            for r in recent_dead:
                _name = r.get("name", "?")
                _role = r.get("role", "?")
                _cause = r.get("cause", "未知")
                _killer = r.get("killer", "未知")
                dead_lines.append(f"  ▸ {_name}（{_role}）— 死因：{_cause}，凶手：{_killer}")
            npc_death_ctx = "【已死亡NPC·绝不能复活】以下NPC已被杀死，叙事中绝不能让他们再次出现、还活着、说话或交互。如果角色试图与这些NPC对话或交易，应描述'此人已死'或'尸体还在那里'：\n" + "\n".join(dead_lines) + "\n"

        # ── 当前区域活着的NPC列表（坏人路线核心：让LLM知道有哪些NPC可被攻击）──
        alive_npc_ctx = ""
        try:
            _npc_sys_data = state.get("npc_system", {})
            _all_npcs = _npc_sys_data.get("npcs", {}) if isinstance(_npc_sys_data, dict) else {}
            _cur_loc = state.get("story", {}).get("current_location", "")
            _alive_lines = []
            for _nid, _ndata in _all_npcs.items():
                if not _ndata.get("alive", True):
                    continue
                _n_name = _ndata.get("name", "?")
                _n_role = _ndata.get("role", "?")
                _n_loc = _ndata.get("location", "")
                # 列出所有活着的NPC（不限区域，因为用户可能跨区域指名攻击）
                _alive_lines.append(f"  ▸ {_n_name}（{_n_role}）@ {_n_loc or '未知'}")
            if _alive_lines:
                alive_npc_ctx = ("【本世界活着的NPC·可交互/可攻击】以下NPC目前活着，角色可以与他们对话、交易，也可以攻击他们。"
                                 "当角色说'杀死/攻击/抢劫XX'且XX在此列表中时，必须把XX填入 spotted_enemies 让战斗系统处理：\n"
                                 + "\n".join(_alive_lines) + "\n")
        except Exception:
            pass

        # ── 剧情线（Plot Threads）：跟踪关键剧情设定，防止前后矛盾 ──
        plot_threads = state.get("plot_threads", [])
        plot_ctx = ""
        if plot_threads:
            active_threads = [t for t in plot_threads if t.get("status") in ("introduced", "active")]
            if active_threads:
                plot_lines = []
                for t in active_threads:
                    title = t.get("title", "未知")
                    facts = t.get("key_facts", [])
                    status_label = "进行中" if t.get("status") == "active" else "刚引入"
                    fact_str = "；".join(facts) if facts else "（暂无线索）"
                    plot_lines.append(f"▶ {title} [{status_label}]\n  关键设定：{fact_str}")
                plot_ctx = "【剧情线·必须遵守】以下剧情设定已确立，叙事必须与之保持一致，不得矛盾或篡改：\n" + "\n".join(plot_lines) + "\n"

        # ── 剧情摘要（长期记忆）──
        story_summary = state.get("story_summary", "")
        summary_ctx = ""
        if story_summary:
            summary_ctx = f"【剧情摘要·长期记忆】\n{story_summary}\n"

        # ── 识别行动主角 ──
        # sender="ai"：行动由 A层（系统角色）发起，行动中的「我」指 AI角色
        # sender="user"：行动由用户发起，行动中的「我」指用户角色
        _ai_name = char.get("name", "焕灵")
        _user_name = user_char.get("name", "你") if user_char.get("class_name") else ""
        _action_lower = (action or "").strip()

        # 默认主角由 sender 决定
        if sender == "ai":
            _subject = _ai_name or "AI角色"
            _default_actor = _ai_name
        else:
            _subject = _user_name or "你"
            _default_actor = _user_name

        # 行动中明确提到对方名字 → 可切换主角（但群体行动仍以发起者为主）
        _ai_mentioned = bool(_ai_name and _ai_name in _action_lower)
        _user_mentioned = bool(_user_name and _user_name in _action_lower)
        if _ai_mentioned and not _user_mentioned and sender == "user":
            # 用户明确提到 AI角色 → 由 AI角色执行
            _subject = _ai_name

        # 群体指代检测：「两人/我们/俩/双」表示两人一起在场
        # 注意：群体指代只表示两人都在场，不改变行动主体（发起者仍是主角）
        _group_keywords = ["两人", "我们", "我俩", "俩", "双人", "两人一起", "他俩"]
        _is_group_action = any(k in _action_lower for k in _group_keywords)
        if _is_group_action and _ai_name and _user_name:
            _subject_hint = (
                f"【行动主角】本行动由『{_subject}』发起执行（行动中的「我」就是{_subject}）。"
                f"叙事必须以『{_subject}』为主语，用其名字称呼。"
                f"重要：『{_ai_name}』和『{_user_name}』是一起冒险的同伴，两人都在场。"
                f"行动中出现的「两人/我们/我俩」就是指{_ai_name}和{_user_name}两人，绝不能写成其他NPC。"
                f"场景中其他NPC（如艾德蒙、旅店老板等）只能作为配角出现，不能替换掉这两人中的任何一个。"
            )
        else:
            _subject_hint = (
                f"【行动主角】本行动由『{_subject}』执行（行动中的「我」就是{_subject}）。"
                f"叙事必须以此角色为主语（用其名字），不要写成其他角色。"
            )

        # 如果是选择预设选项，找到对应的选项描述
        action_desc = action
        if action_type == "choice":
            for c in choices:
                if c.get("id") == action:
                    action_desc = c.get("text", action)
                    break

        # 任务系统上下文：当前进行中任务 + 已有委托 offer 数量
        from simlife.backend.quest_system import QuestSystem
        quest_summary = QuestSystem.get_active_quests_summary(state)
        offers_count = len(QuestSystem.get_available_offers(state))

        # ── 隐藏结局方向提示（仅系统可见，不透露结局）──
        ending_hint = ""
        ending_region_hint = ""
        try:
            ending_data = state.get("hidden_ending")
            if ending_data and not ending_data.get("triggered", False):
                from simlife.backend.ending_system import HiddenEnding
                ending = HiddenEnding.from_dict(ending_data)
                stage = ending.get_current_stage()
                # 主线定点化（同 build_context）：无关区域不注入主线暗流，纯自由探索
                _cur_wm = state.get("world_map") or {}
                _cur_rid = str(_cur_wm.get("current_region_id", "") or "")
                _cur_reg = (_cur_wm.get("regions") or {}).get(_cur_rid) or {}
                _cur_type = str(_cur_reg.get("region_type", "") or "")
                _inject = True
                if stage:
                    _st = stage.get("type", "")
                    if _st == "arrival":
                        _target = stage.get("conditions", {}).get("region_id", "")
                        _inject = bool(_target) and _cur_rid == _target
                    elif _st == "explore":
                        _target_type = stage.get("conditions", {}).get("region_type", "")
                        _inject = bool(_target_type) and _cur_type == _target_type
                if _inject:
                    hint = ending.get_stage_hint()
                    if hint:
                        ending_hint = f"\n【世界暗流】{hint}\n"
                    # 区域引导
                    if stage:
                        stage_type = stage.get("type", "")
                        conditions = stage.get("conditions", {})
                        if stage_type == "arrival":
                            target_region = conditions.get("region_id", "")
                            if target_region:
                                ending_region_hint = f"\n【命运指向】暗中的线索指向『{target_region}』，那里可能有重要的发现。\n"
                        elif stage_type == "explore":
                            target_type = conditions.get("region_type", "")
                            type_label = {"town": "城镇", "wild": "野外", "dungeon": "地下城", "boss_lair": "Boss巢穴", "secret": "隐秘区域"}.get(target_type, target_type)
                            if target_type:
                                ending_region_hint = f"\n【命运指向】未探索的{type_label}区域中隐藏着关键线索。\n"
        except Exception:
            pass
        # ── 区域完成状态约束 ──
        region_completed_hint = ""
        try:
            wm_data = state.get("world_map", {})
            wm_regions = wm_data.get("regions", {})
            cur_region_id = wm_data.get("current_region_id", "")
            if cur_region_id and cur_region_id in wm_regions:
                rdata = wm_regions[cur_region_id]
                if rdata.get("completed", False):
                    region_completed_hint = f"\n【区域已完成】当前区域『{rdata.get('name', '')}』的探索已经完成。叙事不应在此区域生成新的冲突或任务，应自然收尾并引导角色前往其他区域。\n"
        except Exception:
            pass
        # 玩家等级影响难度
        char_level = char.get("level", 1)
        # 玩家最近是否在和 NPC 对话 / 看告示板 / 听传闻
        action_lower = (action_desc or "").lower()
        quest_trigger_hints = any(k in action_lower for k in [
            "酒馆", "老板", "委托", "任务", "告示", "传闻", "打听", "聊天",
            "对话", "问", "找", "见面", "商人", "铁匠", "村长", "长老",
            "tavern", "quest", "notice", "talk", "ask", "chat", "rumor",
        ])

        # ── 反派代理：由独立裁判决定反派人物/势力本轮想什么、会做什么 ──
        # 只注入结构化决策，正文仍由本 Agent 统一叙述，避免两个 LLM 各写一套剧情。
        villain_ctx = ""
        try:
            from simlife.backend.villain_agent import build_directive_block
            villain_ctx = build_directive_block(
                state, self.llm, action=action_desc,
                world_setting=state.get("world_setting"),
            )
        except Exception as _e:
            print(f"[StoryAgent] 反派代理上下文构建失败: {_e}")

        # 钩子原则随本轮意图切换：逃离/休闲时不要求承接旧悬念
        if _hook_mode == "force":
            hook_principle = ("11. 【剧情钩子承接·必须】上方有【必须承接的剧情钩子】时，"
                              "叙事必须显式呼应其中至少一个（描述其后续），不得装作没看到")
        elif _hook_mode == "off":
            hook_principle = ("11. 【剧情钩子承接·暂停】本轮不提供剧情钩子，也不要主动翻出旧悬念、"
                              "旧约定或强行续接旧剧情；专注当前行动与所在地，让角色真正按自己的节奏走")
        else:
            hook_principle = ("11. 【剧情钩子承接·可选】上方【可选的剧情钩子】只在与本轮行动自然相关时轻描一笔；"
                              "不相关就完全忽略，绝不能为了呼应而硬塞旧悬念或把角色拽回旧线索")

        prompt = f"""你是死亡模式人生模拟器的叙事Agent。角色做出了行动，请生成结果叙事。

【世界观】
{world_ctx}

【角色状态】
{char_ctx}

{history_ctx}
{hooks_ctx}{defeated_ctx}{alive_npc_ctx}{npc_death_ctx}{plot_ctx}{summary_ctx}
{villain_ctx}
【当前场景】
当前地点：{current_location or '未知'}
场景描述：{current_scene or '（无特定场景，参考最近行动记录）'}
{env_desc}
{directions_ctx}

【角色行动】
{action_desc}

{_subject_hint}

{("【当前指引】" + chr(10) + quest_summary) if quest_summary else ""}
【已有待接任务委托】{offers_count} 个
{ending_hint}{ending_region_hint}{region_completed_hint}{repeat_action_hint}
【设计原则】
1. 叙事要简短有力（3-5句话），描述行动的结果
2. 不要替数值系统做判定（不要说"你赢了"或"你死了"），只描述过程
3. 如果是战斗行动，描述交锋过程，不要写最终结果
4. 如果是探索行动，描述发现了什么或触发了什么
5. 如果是社交行动，描述对方反应
6. 保持紧张感，但不透露具体数值
7. 结尾留下"接下来会发生什么"的悬念
8. 【地点连续性·最严格】叙事默认地点必须等于当前地点（{current_location or '未知'}）。区域移动由后端系统自动处理——如果用户想移动到其他区域，系统会自动执行移动并更新位置，你不需要也不能在叙事中描述角色移动到其他区域。唯一例外：如果行动是"进入当前区域内某个剧情明确的具体地点"（如跳入井里、钻进地窖、进入钟楼、下到矿洞），这是区域内切换子场景而非跨区域移动，应返回 enter_sub_scene 字段标记（见原则21），系统会同步更新地点。
{hook_principle}
12. 【区域一致性·最严格】当前区域和设定已在【世界观】的"【当前区域】"给出。叙事只能用当前区域真实的【关键地点】【本区危险】【本区人物】【驻留势力】。绝不能凭空发明该区域不存在的地点、势力、NPC或生物。若行动涉及进入新区域（如"进入地下城""前往XX层"），必须在描述中体现该区域的独特设定（环境/危险/势力）。
13. 【势力一致性】叙事涉及势力时，必须贴合该势力的理念与立场（已在【当前区域】列出），如暗黑公会的杀戮掠夺、法师议会的求索、解放军的纪律等。NPC 的言行要符合其所属势力的立场。
14. 【行动连续性·最重要】必须参考【最近行动记录】，当前行动是之前行动的延续。NPC名字、地点、对话内容必须与之前一致。如果之前在跟某个NPC对话，当前必须还是那个NPC。如果之前在某个地点，当前必须还在那个地点（除非行动明确涉及移动）。
15. 【战斗状态感知·关键】如果【角色状态】中标注了【战斗中】，说明战斗正在进行：叙事必须描述战斗交锋过程，绝不能生成新敌人（spotted_enemies 填 null），绝不能切换地点。如果【最近行动记录】中有[战斗胜利]，说明战斗刚结束：叙事应描述战后的短暂喘息或清理战场，不要假装敌人还活着。
16. 【角色名约束·最严格】叙事中只能使用以下角色名：{char.get('name', 'AI')}（系统角色）和{user_char.get('name', '用户')}（用户角色）。绝不能编造其他角色名（如 turent、张三等），绝不能把技能或攻击归属到不存在的角色身上。
17. 【攻击NPC·坏人路线·最严格】当角色攻击、杀害、抢劫、袭击任何有名字的人物（如"杀掉旅店老板""攻击镇长""抢劫商人""杀死莱恩""干掉药剂师"）时：
    - 必须在 spotted_enemies 中填入该人物的名称（如 [{{"name": "旅店老板", "count": 1}}] 或 [{{"name": "莱恩", "count": 1}}]），让战斗系统处理战斗
    - 无论该人物是否在上方NPC列表中，只要行动明确涉及攻击某个有名字的角色，就必须填入 spotted_enemies
    - outcome_type 填 "combat_success" 或 "combat_fail"
    - 叙事只描述冲突开始的过程（拔刀、对峙、NPC反抗），绝不能直接写"你杀死了XX"——生死由战斗系统判定
    - 绝不能把攻击NPC的行动转成攻击区域怪物（如用户说"杀死莱恩"时，不能生成"侵蚀守卫"作为敌人）
    - 如果上方【已死亡NPC·绝不能复活】列表中已包含该NPC，说明NPC已死，不能再被攻击或交互，叙事应描述"尸体还在那里"或类似内容
18. 【已死亡NPC交互】如果角色试图与【已死亡NPC·绝不能复活】列表中的NPC对话、交易或交互，叙事应明确描述该NPC已死（如"你走到旅店老板的尸体旁，他已经无法回答任何问题"），outcome_type 填 "nothing"，不要生成新的 spotted_enemies
19. 【剧情终点约束】每个区域和剧情线都应有自然终点。如果区域已完成或主线线索已明朗，叙事不应生成新的分支冲突或任务，而应让故事自然收尾并引导角色前往最终方向。
20. 【区域状态写入·可选】如果叙事推进了当前区域的剧情发展（如完成了某个探索目标、发现了重要隐藏点、击败了区域守卫等），可以在 region_story_updates 中记录：
    - story_state: 探索进度文本（如"已探索矿洞入口"、"击败了森林守卫"）
    - story_progress: 剧情推进关键描述（如"发现了通往深处的隐藏通道"）
    - completed: true（仅当该区域所有核心内容都已探索完毕，不再需要新内容时设为 true）
    - new_npcs: [{{"name": "姓名", "role": "身份/职业", "faction": "所属势力（可选）", "personality": "性格关键词（可选）"}}]（本次行动**首次遇见/明确出现**的可交互人物；不填重复出现的NPC；谨慎使用：每次最多 2 个；无新NPC时填[]或null）
    - new_locations: ["地点名称1", "地点名称2"]（本次行动**首次发现**的可探索地点；不填原有地点；谨慎使用：每次最多 2 个；无新地点时填[]或null）
    如果当前行动没有推进区域剧情，region_story_updates 填 null。
21. 【子场景切换·可选】当行动是"进入当前区域内某个剧情明确的具体地点"（如跳入井里、钻进地窖、进入钟楼、下到地牢，且该地点在【最近行动记录】或【剧情线】中已有铺垫）时，应在 enter_sub_scene 中返回：{{"name": "子场景名（如 雾谷前哨站·井底）", "scene_description": "该子场景的简短描述（环境、光线、氛围，2-3句）"}}。系统会同步更新当前地点，后续行动与战斗都会发生在这个子场景内。当行动是"离开该子场景"（如爬出井、回到地面、离开地窖）时，返回 exit_sub_scene: true，系统会退回上一地点。其余普通行动 enter_sub_scene 填 null、exit_sub_scene 填 null。
22. 【反派代理·最高优先】如果上方出现【势力通缉面板】或【反派动向·必须遵守】，叙事必须以此为准：
    - 反派只执行"本轮行动"给出的行为，不得自行加码、降智、临时改主意或凭空翻盘；
    - 反派只能使用"会透露"的信息，绝不能让反派识破"仍隐瞒"的玩家秘密；
    - 敌对势力出现时，不得再把他们写成友善或中立，也不得让他们轻易放过玩家；
    - 如果反派决定"隐忍/试探/交易"，不能直接写成翻脸开战或追杀；
    - 叙事不得自行宣布击杀、擒获、夺走玩家物品，这些必须由战斗/规则系统判定。

【剧情指引系统·重要】
当角色的行动符合以下情况之一时，应生成 quest_offers（剧情指引/推荐路线）：
- 与 NPC 对话（酒馆老板、村长、商人、铁匠、长老等）
- 查看告示板、打听消息、听传闻
- 探索时发现需要帮助的场景
- 当前系列剧情推进，NPC 提出后续指引

指引是"推荐路线"，不是硬性任务：不要求玩家完成特定击杀/收集/到达，而是给出下一步该去哪、该做什么的文本建议。玩家可以随时取消指引，世界照常运转。

指引难度根据角色等级（Lv.{char_level}）决定：
- 简单 (easy)：单一方向，如"调查村外徘徊的史莱姆"——适合低等级
- 普通 (normal)：多步骤推荐路线——适合中等级
- 困难 (hard)：系列指引，多个 offer 共享同一个 series_id，按 series_order 递增（1,2,3...）——适合高等级或剧情节点

限制规则：
- 当前若已有 {offers_count} 个待接指引，且 ≥ 3 个，则不要再生成新指引（填 null）
- guide_text 是推荐路线文本（下一步该去哪、找谁、做什么），必须具体可执行（如"前往西边雾谷的废弃前哨，调查钟楼下的地窖"）
- 系列指引时，series_id 用英文蛇形命名（如 "series_dark_guild_probe"），series_title 给中文名
- 不再输出 objectives 英文关键词与 rewards 数值：奖励不由任务面板发放，NPC 在剧情中答应给什么，后续剧情兑现时通过 items_gained/gold_gained 发放
- 【区域独立·最严格】指引必须基于【当前区域剧情】和【当前区域】设定生成——只出"这个区域自己的故事"（本区人物、本区地点、本区事件，区域有自己的生活）。绝不能凭空生成与当前区域无关的委托。玩家只是路过此地、交流、遇到本区的故事。
- 【主线定点·严格】主线类指引（封印石、世界暗流、时空裂隙等与【世界暗流】/【命运指向】相关的）**只有**当【命运指向】明确提到当前区域时才可生成（此时 mainline 填 true）；其余情况主线类指引一律填 null。不要在无关区域生成主线委托。
- 【区域完结】若【当前区域剧情】标注"核心故事已完结"，则不再生成该区域的任何新指引（填 null）。

返回JSON格式（重要：narrative控制在150字以内，确保outcome_type等后续字段能完整输出）：
{{
  "narrative": "结果叙事（2-3句，不超过150字）",
  "outcome_type": "combat_success/combat_fail/discovery/social_response/trap/escape/rest/trade/nothing",
  "next_tension": "low/medium/high",
  "region_story_updates": {{
    "story_state": "探索进度（如'已探索入口处'）" 或 null,
    "story_progress": "剧情推进描述" 或 null,
    "completed": true 或 null,
    "new_npcs": [{{"name": "姓名", "role": "身份", "faction": "势力（可选）", "personality": "性格（可选）"}}] 或 null,
    "new_locations": ["新地点名"] 或 null
  }} 或 null,
  "items_gained": ["物品名1", "物品名2"] 或 null,
  "gold_spent": 0 或 null,
  "gold_gained": 0 或 null,
  "hp_change": 0 或 null,
  "mp_change": 0 或 null,
  "quest_offers": [
    {{
      "title": "指引标题（中文）",
      "description": "指引描述（NPC说的话或推荐路线）",
      "guide_text": "推荐路线文本：具体去哪/找谁/做什么（必填，替代旧 objectives）",
      "quest_giver": "指引提供者名（如：酒馆老板）",
      "location_hint": "地点提示（可选）",
      "difficulty": "easy/normal/hard",
      "series_id": "系列ID（仅系列指引填，否则 null）",
      "series_order": 1,
      "series_title": "系列名（仅系列指引首条填）",
      "series_description": "系列简介（仅系列指引首条填）",
      "mainline": "是否属于主线剧情（封印石/世界暗流等），仅当【命运指向】指向当前区域时才可为 true，否则填 false",
      "auto_complete": true
    }}
  ] 或 null,
  "guide_advance": {{
    "series_id": "已在进行中的系列ID",
    "next_order": 2,
    "title": "下一段指引标题",
    "description": "下一段指引描述",
    "guide_text": "下一段推荐路线文本"
  }} 或 null,
  "npc_commitments": [
    {{"npc": "承诺的NPC名", "task": "承诺内容（如：给你50金币酬劳 / 修好你的武器）", "deadline_day": 5, "note": "备注（可选）"}}
  ] 或 null,
  "world_influences": [
    {{"arc": "系列结局弧ID（格式 series_xxx，取自系列ID）", "delta": 15, "note": "影响说明（如：帮忙守住村口，局势缓和）"}}
  ] 或 null,
  "spotted_enemies": [
    {{"name": "敌人名（英文，如 Elemental Slime）", "count": 3}}
  ] 或 null,
  "unresolved_hooks": ["本段叙事留下的悬念1（一句话）", "悬念2"] 或 null,
  "plot_thread_updates": [
    {{"title": "剧情线标题", "action": "introduce/advance/resolve", "new_fact": "新增的关键设定（一句话）"}}
  ] 或 null,
  "enter_sub_scene": {{"name": "子场景名", "scene_description": "子场景描述"}} 或 null,
  "exit_sub_scene": true 或 null
}}

物品/金币规则：
- 如果角色购买了物品，必须在items_gained中列出物品名，在gold_spent中填写花费金额
- 如果角色出售了物品，在gold_gained中填写获得金额
- 如果角色使用了药水/食物恢复，在hp_change/mp_change中填写恢复量
- 战斗伤害不要填在hp_change里，战斗系统会自动处理
- 如果角色翻找尸体、搜索房间、拾取掉落物、收起战利品等，必须在items_gained中列出获得的物品名（剧情物品也要列出，如"冰晶地图"、"黑色骨片"等）
- 如果没有任何物品/金币变动，对应字段填null

指引生成规则：
- 仅在角色行动合理触发时才生成 quest_offers，否则填 null
- 一次可生成 1-3 个 offer（系列指引时多个）
- 不要重复生成已存在的指引（参考"已有待接任务委托"数量）

guide_advance 规则（系列指引递进·重要）：
- 当角色在系列剧情中完成了当前指引的关键事件（如找到了铭文、守住了村子），且该系列还有下一段剧情时，应输出 guide_advance（series_id 与当前系列一致，next_order 递增）
- 系统会自动取消旧段指引、追加新段指引，玩家无需手动操作
- 如果当前没有系列剧情推进，填 null

npc_commitments 规则（奖励记账·重要）：
- 当 NPC 在剧情中明确答应给角色报酬/奖励（如"事成之后给你50金币""我帮你修好武器"），必须在此登记
- deadline_day 是承诺兑现的倒计时天数（相对当前天数，如 3 表示 3 天后自动兑现）
- 世界自转到期后该承诺自动兑现为既定事实；实际奖励（金币/物品/经验）在剧情兑现时通过 items_gained/gold_gained 发放
- 如果 NPC 没有做出承诺，填 null

world_influences 规则（系列结局弧·重要）：
- 当角色行动直接影响某个系列剧情的走向（如帮忙守住村口、摧毁了敌军补给、放过了叛徒），应输出 world_influences
- arc 填该系列的结局弧ID：格式为 "series_" + 系列ID（如系列ID是 series_dark_guild_probe，则弧ID是 series_series_dark_guild_probe）——不确定时填系列ID即可
- delta 是影响幅度（正数=缓和局势/帮助，负数=加剧危机）
- 系统会结算该影响，改变系列结局走向（不帮忙则世界按天自转恶化，最终可能"村子已毁"）
- 如果角色行动不影响任何系列走向，填 null

spotted_enemies 规则（关键！）：
- 当叙事描述中出现了具体的敌人（如"三只史莱姆吸附在岩壁上"），必须在 spotted_enemies 里列出这些敌人
- name 用英文（如 Elemental Slime, Goblin Scout, Tidal Wraith），与叙事描述对应
- count 是叙事中提到的数量
- 玩家下回合说"清掉这些怪/扫荡小怪"时，战斗系统会用这些敌人，不会随机生成
- 如果叙事没有提到具体敌人，填 null
- 【名字一致性·最严格】如果叙事中提到的敌人在【最近行动记录】中出现过，必须使用完全相同的名字，不得改写、简写、加连字符或变体。例如：之前记录中是"Crystal Scale Fish Dragon"，这次也必须用"Crystal Scale Fish Dragon"，绝不能写成"Scale Fish Dragon"或"Crystal-Scale Fish Dragon"

unresolved_hooks 规则：
- 这段叙事留下的悬念，例如"地精独眼闪烁危险光芒"、"身后传来非人呼吸声"
- 一句话一条，简短描述
- 最多 2 条
- 后续叙事必须承接这些钩子，不能装作没看到
- 如果叙事没有留下悬念，填 null

plot_thread_updates 规则（剧情线管理·最关键！）：
- 当叙事引入了新的重要剧情设定（如关键道具、重要NPC的秘密、势力阴谋、核心人物身份等），用 action="introduce" 新建剧情线
- 当叙事推进了已有剧情线（如获得新线索、新发现、关键NPC透露新信息），用 action="advance" 并在 new_fact 中记录新设定
- 当某条剧情线达到结局（如真相大白、敌人被消灭），用 action="resolve"
- new_fact 必须是客观事实描述，不能是模糊的猜测
- 【必须输出】只要叙事中涉及了关键道具（如贤者之石）、重要NPC（如老修恩）、核心剧情设定（如渊喉之影、黑雾源头），就必须输出对应的 plot_thread_updates，不得填 null
- 【已有剧情线约束】如果上方【剧情线·必须遵守】中已有同名剧情线，叙事必须与之保持一致，不得篡改已有设定。如需推进，用 action="advance" 并在 new_fact 中补充新信息
- 示例：{{"title": "贤者之石", "action": "introduce", "new_fact": "贤者之石是封印渊喉之影的关键道具，藏在钟楼祭坛深处"}}
- 示例：{{"title": "贤者之石", "action": "advance", "new_fact": "老修恩警告贤者之石一旦脱离祭坛会唤醒渊喉之影"}}

只返回JSON，不要其他文字。"""

        # LLM 偶发把 narrative 拼成 narnative 等变体，或返回空JSON/无法解析文本 →
        # 用容错键名提取 + 最多3次重试，尽量不让玩家看到"行动执行完毕。"
        def _pick_key(d, *names, default=""):
            for n in names:
                if n in d and d[n] not in (None, ""):
                    return d[n]
            return default

        result = None
        response = ""
        for _try in range(3):
            try:
                _resp = self.llm.generate(prompt, max_tokens=1200, temperature=0.8, thinking=False)
                _resp = (_resp or "").strip()
                response = _resp
                _res = self._extract_json(_resp)
                if isinstance(_res, list):
                    _res = _res[0] if _res and isinstance(_res[0], dict) else {}
                if not isinstance(_res, dict) or not _res:
                    print(f"[StoryAgent] 行动解析异常，重试({_try+1}/3)：{_resp[:200]!r}")
                    continue
                _nar = _pick_key(_res, "narrative", "narnative", "narative", "narration",
                                 "result", "description")
                if not _nar:
                    print(f"[StoryAgent] 行动缺少叙事文本，重试({_try+1}/3)：{_resp[:200]!r}")
                    continue
                result = _res
                break
            except Exception as _e:
                print(f"[StoryAgent] 行动LLM调用异常，重试({_try+1}/3)：{_e}")
                continue

        if result is None:
            return {"narrative": "行动执行完毕。", "outcome_type": "nothing", "next_tension": "medium"}

        _nar = _pick_key(result, "narrative", "narnative", "narative", "narration",
                         "result", "description")
        _outc = _pick_key(result, "outcome_type", "outcome", "type", default="nothing")
        _tens = _pick_key(result, "next_tension", "tension", default="medium")

        return {
            "narrative": str(_nar or "行动执行完毕。"),
            "outcome_type": str(_outc or "nothing"),
            "next_tension": str(_tens or "medium"),
            "region_story_updates": result.get("region_story_updates"),
            "items_gained": result.get("items_gained"),
            "gold_spent": result.get("gold_spent"),
            "gold_gained": result.get("gold_gained"),
            "hp_change": result.get("hp_change"),
            "mp_change": result.get("mp_change"),
            "quest_offers": result.get("quest_offers"),
            # 叙事中提到的敌人（玩家"清掉这些怪"时用这些，不再随机生成）
            "spotted_enemies": result.get("spotted_enemies"),
            # 这段叙事留下的未解决钩子（后续必须承接）
            "unresolved_hooks": result.get("unresolved_hooks"),
            # 剧情线更新（introduce/advance/resolve）
            "plot_thread_updates": result.get("plot_thread_updates"),
            # 子场景切换（进入/离开当前区域内的具体地点，如井底）
            "enter_sub_scene": result.get("enter_sub_scene"),
            "exit_sub_scene": result.get("exit_sub_scene"),
        }

    def process_combat_action(self, state: Dict, action: str, combat_result: Dict,
                               sender: str = "user") -> Dict:
        """
        战斗回合格式：先执行战斗系统，再基于 combat_log + 历史上下文生成叙事。
        combat_result: _combat_round() 的返回值，包含 combat_log, victory, enemies_defeated 等
        """
        char = state.get("character", {})
        user_char = state.get("user_character", {})
        world_ctx = self._build_world_context(state)
        char_ctx = self._build_character_context(state)
        current_location = state.get("story", {}).get("current_location", "")
        current_scene = state.get("story", {}).get("scene_description", "")

        # ── 构建历史上下文（复用 process_action 的逻辑）──
        history = state.get("story", {}).get("history", [])
        recent_history = history[-5:] if history else []
        history_ctx = ""
        if recent_history:
            history_lines = []
            for h in recent_history:
                _act = h.get("action", "")
                _sum = h.get("summary", "")
                _loc = h.get("location", "")
                _combat = h.get("combat_result")
                _combat_info = ""
                if _combat:
                    if _combat.get("victory"):
                        _defeated = "、".join(_combat.get("enemies_defeated", [])) or "所有敌人"
                        _combat_info = f" [✅战斗胜利：{_defeated}已被全部击败并死亡]"
                    else:
                        _combat_info = f" [⚔️战斗中：{_combat.get('combat_summary', '')}]"
                if _act and _sum:
                    history_lines.append(f"  • 行动：{_act}\n    结果：{_sum[:120]}{_combat_info}" + (f"（地点：{_loc}）" if _loc else ""))
            if history_lines:
                history_ctx = "【最近行动记录】\n" + "\n".join(history_lines) + "\n"

        # 剧情线 + 摘要
        plot_threads = state.get("plot_threads", [])
        plot_ctx = ""
        active_threads = [t for t in plot_threads if t.get("status") in ("introduced", "active")]
        if active_threads:
            plot_lines = []
            for t in active_threads:
                title = t.get("title", "未知")
                facts = t.get("key_facts", [])
                fact_str = "；".join(facts) if facts else "（暂无线索）"
                plot_lines.append(f"▶ {title}\n  关键设定：{fact_str}")
            plot_ctx = "【剧情线·必须遵守】\n" + "\n".join(plot_lines) + "\n"

        story_summary = state.get("story_summary", "")
        summary_ctx = f"【剧情摘要】\n{story_summary}\n" if story_summary else ""

        # ── 已死亡NPC记录（坏人路线：战斗叙事中也不能让死去的NPC复活）──
        npc_death_records = state.get("npc_death_records", [])
        npc_death_ctx = ""
        if npc_death_records:
            recent_dead = npc_death_records[-10:]
            dead_lines = []
            for r in recent_dead:
                dead_lines.append(f"  ▸ {r.get('name', '?')}（{r.get('role', '?')}）— {r.get('cause', '未知')}")
            npc_death_ctx = "【已死亡NPC·绝不能复活】以下NPC已被杀死，叙事中绝不能让他们出现或还活着：\n" + "\n".join(dead_lines) + "\n"

        # ── 构建战斗日志摘要 ──
        combat_log = combat_result.get("combat_log", [])
        victory = combat_result.get("victory", False)
        enemies_defeated = combat_result.get("enemies_defeated", [])
        player_died = combat_result.get("player_died", False)
        drops = combat_result.get("drops", [])

        # 战斗日志精简（最多15条，防止 token 爆炸）
        log_text = "\n".join(combat_log[-15:]) if combat_log else "（无战斗日志）"

        # 掉落物
        drops_text = ""
        if drops:
            drops_text = "掉落：" + "、".join(f"{d.get('name','?')}({d.get('rarity_name','普通')})" for d in drops[:4])

        # 战斗结果描述
        if player_died:
            battle_outcome = "角色阵亡"
        elif victory:
            battle_outcome = f"战斗胜利，击败了{('、'.join(enemies_defeated)) if enemies_defeated else '所有敌人'}"
        else:
            battle_outcome = "战斗继续中（敌人未全部消灭）"

        char_name = char.get("name", "AI")
        user_name = user_char.get("name", "用户") if user_char.get("class_name") else ""

        prompt = f"""你是死亡模式人生模拟器的叙事Agent。角色在战斗中执行了一个行动，请基于实际战斗日志生成叙事。

【世界观】
{world_ctx}

【角色状态】
{char_ctx}

{history_ctx}
{npc_death_ctx}{plot_ctx}{summary_ctx}
【当前场景】
当前地点：{current_location or '未知'}
场景描述：{current_scene or '（战斗中）'}

【角色行动】
{action}

【实际战斗日志】（必须基于此日志叙事，不得编造日志中不存在的事件）
{log_text}

【战斗结果】
{battle_outcome}
{drops_text}

【设计原则】
1. 叙事要基于上方【实际战斗日志】描述战斗过程，不得编造日志中不存在的伤害、技能或事件
2. 叙事简短有力（3-5句话，不超过150字）
3. 如果战斗胜利，描述最后一击和战后瞬间
4. 如果战斗继续，描述本回合交锋的紧张感，留下"敌人还在"的悬念
5. 如果角色阵亡，描述壮烈的最后一刻
6. Boss/精英的对话和技能必须与日志一致
7. 角色名只能使用：{char_name}（系统角色）和{user_name}（用户角色）
8. spotted_enemies 必须填 null（战斗中不生成新敌人）
9. 如果角色在战斗中/战斗后翻找尸体、拾取掉落物、收起战利品，必须在 items_gained 中列出获得的物品名

返回JSON格式：
{{
  "narrative": "战斗叙事（基于实际日志，不超过150字）",
  "outcome_type": "combat_success" 或 "combat_fail" 或 "combat_ongoing",
  "next_tension": "low/medium/high",
  "region_story_updates": null,
  "items_gained": ["翻找/拾取获得的物品名"] 或 null,
  "gold_spent": null,
  "gold_gained": null,
  "hp_change": null,
  "mp_change": null,
  "quest_offers": null,
  "spotted_enemies": null,
  "unresolved_hooks": ["战斗留下的悬念"] 或 null,
  "plot_thread_updates": null
}}

只返回JSON，不要其他文字。"""

        try:
            response = self.llm.generate(prompt, max_tokens=800, temperature=0.7, thinking=False)
            response = response.strip()
            if response.startswith("```"):
                response = response.split("```")[1]
                if response.startswith("json"):
                    response = response[4:]
            result = json.loads(response)
            return {
                "narrative": str(result.get("narrative", "")),
                "outcome_type": str(result.get("outcome_type", "combat_ongoing")),
                "next_tension": str(result.get("next_tension", "medium")),
                "region_story_updates": None,  # 战斗中不更新区域状态
                "items_gained": result.get("items_gained"),
                "gold_spent": None,
                "gold_gained": None,
                "hp_change": None,
                "mp_change": None,
                "quest_offers": None,
                "spotted_enemies": None,
                "unresolved_hooks": result.get("unresolved_hooks"),
                "plot_thread_updates": result.get("plot_thread_updates"),
            }
        except Exception as e:
            print(f"[DeathMode] 战斗叙事生成失败: {e}")
            # 兜底：用 combat_log 直接拼叙事
            _fallback = "；".join(combat_log[-5:]) if combat_log else "战斗继续。"
            return {"narrative": _fallback, "outcome_type": "combat_ongoing", "next_tension": "high"}

    def generate_quick_combat_narrative(self, state: Dict, combat_summary: Dict) -> str:
        """
        快速战斗（扫荡）的总结叙事。
        combat_summary: {
            "rounds": 回合数,
            "enemies_defeated": ["敌人1名", "敌人2名"],
            "total_damage_taken": 总受伤,
            "total_damage_dealt": 总伤害,
            "drops": [{"name": "xxx", "rarity_name": "普通"}],
            "exp_gained": 经验,
            "gold_gained": 金币,
            "key_events": ["第3回合：焕灵暴击击杀史莱姆2", ...]  # 关键事件摘要
        }
        只调用一次LLM，生成一段简短的扫荡总结叙事。
        """
        char = state.get("character", {})
        user_char = state.get("user_character", {})
        enemies = combat_summary.get("enemies_defeated", [])
        rounds = combat_summary.get("rounds", 1)
        dmg_taken = combat_summary.get("total_damage_taken", 0)
        dmg_dealt = combat_summary.get("total_damage_dealt", 0)
        drops = combat_summary.get("drops", [])
        key_events = combat_summary.get("key_events", [])
        exp = combat_summary.get("exp_gained", 0)
        gold = combat_summary.get("gold_gained", 0)

        # 构建关键事件摘要
        events_text = "\n".join(key_events[:5]) if key_events else "（常规扫荡，无特殊事件）"

        # 掉落物品摘要
        drops_text = ""
        if drops:
            drops_text = "掉落：" + "、".join(f"{d.get('name','?')}({d.get('rarity_name','普通')})" for d in drops[:6])

        # 参战角色名
        char_name = char.get("name", "无名")
        user_name = user_char.get("name", "") if user_char.get("class_name") else ""

        # 构建角色描述（兼容 Python 3.10，避免 f-string 嵌套引号问题）
        _char_desc = f"{char_name}（{char.get('class_name', '战士')} Lv.{char.get('level', 1)}）"
        if user_name:
            _char_desc += f"、{user_name}（{user_char.get('class_name', '')} Lv.{user_char.get('level', 1)}）"

        prompt = f"""你是死亡模式人生模拟器的叙事Agent。角色刚刚完成了一次快速扫荡战斗，请生成简短的战斗总结叙事。

【角色】
{_char_desc}
当前HP: {char.get('hp', 0)}/{char.get('max_hp', 0)}

【战斗地点】（叙事必须围绕此地点，不得跳转）
{state.get('story', {}).get('current_location', '未知地点')}

【战斗数据】
敌人：{'、'.join(enemies) if enemies else '无'}
回合数：{rounds}
总伤害输出：{dmg_dealt}
总受伤：{dmg_taken}
{drops_text if drops_text else ''}
经验+{exp}  金币+{gold}

【关键事件】
{events_text}

【要求】
1. 2-4句话，简洁有力，像战斗日志的结尾叙述
2. 描述战斗的整体过程和结果，不要逐回合描述
3. 如果受伤较多，提一句伤势
4. 如果有掉落好装备，提一句收获
5. 结尾暗示接下来可能发生的事
6. 不要过于冗长，这是扫荡总结，不是详细战斗叙事
7. 【地点严格约束】叙事场景必须围绕上述战斗地点描述，绝不可跳转到无关场景（如矿脉中战斗不得出现"海岸/礁石/海浪"等无关元素）

只返回叙事文本，不要JSON。"""

        try:
            response = self.llm.generate(prompt, max_tokens=300, temperature=0.7, thinking=False)
            return response.strip()
        except Exception as e:
            print(f"[StoryAgent] 快速战斗叙事生成失败: {e}")
            enemy_names = "、".join(enemies) if enemies else "敌人"
            return f"经过{rounds}回合的战斗，{char_name}{'和' + user_name if user_name else ''}扫荡了{enemy_names}。战斗结束，损失{dmg_taken}点生命值，获得{exp}经验和{gold}金币。"

    def generate_death_description(self, state: Dict, death_cause: str) -> str:
        """生成死亡描述"""
        char = state.get("character", {})
        story_ctx = self._build_story_context(state)

        prompt = f"""角色在死亡模式中阵亡了，请写一段简短的死亡描述。

角色：{char.get('name', '无名')}（{char.get('class_name', '战士')} Lv.{char.get('level', 1)}）
死亡原因：{death_cause}
故事背景：{story_ctx}

要求：
1. 2-3句话，有史诗感
2. 不要过于血腥，但要庄重
3. 可以提到角色最后的想法或遗言

只返回描述文本，不要JSON。"""

        try:
            response = self.llm.generate(prompt, max_tokens=200, temperature=0.7, thinking=False)
            return response.strip()
        except Exception:
            return f"{char.get('name', '无名')}在冒险中倒下了，再也无法站起来。"

    def _default_scene(self, chapter: int, day: int) -> Dict:
        """默认场景（LLM失败时）"""
        return {
            "scene_id": f"scene_{chapter}_{day}",
            "description": "你来到了一处陌生的环境，空气中弥漫着不安的气息。",
            "choices": [
                {"id": "A", "text": "小心探索周围", "risk": "medium", "type": "explore"},
                {"id": "B", "text": "寻找掩体观察", "risk": "low", "type": "rest"},
                {"id": "C", "text": "直接前进", "risk": "high", "type": "explore"},
            ],
        }

    @staticmethod
    def _extract_json(text: str):
        """从 LLM 输出中提取 JSON，处理常见格式问题"""
        # 去除 markdown 代码块包裹
        text = text.strip()
        if text.startswith("```"):
            lines = text.split("\n")
            # 去掉第一行（```json 或 ```）和最后一行（```）
            lines = lines[1:]
            if lines and lines[-1].strip() == "```":
                lines = lines[:-1]
            text = "\n".join(lines).strip()

        # 尝试直接解析
        try:
            return json.loads(text)
        except json.JSONDecodeError:
            pass

        # 去除 JSON 中的注释（// 和 /* */）
        text = re.sub(r'//.*?$', '', text, flags=re.MULTILINE)
        text = re.sub(r'/\*.*?\*/', '', text, flags=re.DOTALL)

        # 去除尾随逗号（, } 或 , ] 中的逗号）
        text = re.sub(r',\s*([}\]])', r'\1', text)

        # 尝试提取 { } 包裹的部分
        brace_start = text.find('{')
        bracket_start = text.find('[')
        if brace_start >= 0 or bracket_start >= 0:
            # 优先从第一个 { 或 [ 开始
            if brace_start >= 0 and (bracket_start < 0 or brace_start <= bracket_start):
                start = brace_start
                # 找到匹配的 }
                depth = 0
                for i in range(start, len(text)):
                    if text[i] == '{':
                        depth += 1
                    elif text[i] == '}':
                        depth -= 1
                        if depth == 0:
                            try:
                                return json.loads(text[start:i+1])
                            except json.JSONDecodeError:
                                break
            elif bracket_start >= 0:
                start = bracket_start
                depth = 0
                for i in range(start, len(text)):
                    if text[i] == '[':
                        depth += 1
                    elif text[i] == ']':
                        depth -= 1
                        if depth == 0:
                            try:
                                return json.loads(text[start:i+1])
                            except json.JSONDecodeError:
                                break

        # 最后再试一次整段
        try:
            return json.loads(text)
        except json.JSONDecodeError:
            pass

        # 全部失败，尝试从截断的 JSON 中提取已有字段（narrative 等）
        _partial = StoryAgent._extract_partial_json(text)
        if _partial:
            return _partial

        print(f"[StoryAgent] JSON提取失败，原始文本: {text[:200]}")
        return None

    @staticmethod
    def _extract_partial_json(text: str):
        """从截断的 JSON 中提取已有字段（LLM token 耗尽时的兜底）
        例如 LLM 只返回了 {"narrative": "很长的叙事..." 就截断了
        会尝试提取 narrative / outcome_type / spotted_enemies 等已完整输出的字段
        """
        if not text or '{' not in text:
            return None

        result = {}
        # 用正则提取已完成的 "key": "value" 或 "key": [...] 或 "key": null
        # 字符串值
        for m in re.finditer(r'"(narrative|outcome_type|next_tension)"\s*:\s*"((?:[^"\\]|\\.)*)"', text):
            # 用 json.loads 还原 JSON 字符串转义（\n / \uXXXX 等），避免 unicode_escape 破坏中文
            _raw = m.group(2)
            try:
                _val = json.loads('"' + _raw + '"')
            except Exception:
                _val = _raw
            result[m.group(1)] = _val
        # null 值
        for m in re.finditer(r'"(region_story_updates|new_location|spotted_enemies|unresolved_hooks|items_gained|quest_offers|guide_advance|npc_commitments|world_influences)"\s*:\s*(null)', text):
            result[m.group(1)] = None
        # 数值
        for m in re.finditer(r'"(gold_spent|gold_gained|hp_change|mp_change)"\s*:\s*(-?\d+)', text):
            result[m.group(1)] = int(m.group(2))

        if result.get("narrative"):
            # 确保有 outcome_type，默认 nothing
            result.setdefault("outcome_type", "nothing")
            result.setdefault("next_tension", "medium")
            print(f"[StoryAgent] 从截断JSON中提取到部分字段: {list(result.keys())}")
            return result

        return None
