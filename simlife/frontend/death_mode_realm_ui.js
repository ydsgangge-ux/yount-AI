/*
 * 领地·军事 UI（资源人口 / 领地 / 兵营招兵 / 势力）
 * - 领地：金库/粮仓/人口、占领区域列表、当前区域攻打、收税
 * - 兵营：等级升级、军队列表、招募士兵（解锁兵种）
 * - 势力：静态势力（不主动扩张，只留边缘摩擦给后续版本）
 */
const RealmUI = {
  _data: null,
  _curTab: 'realm',
  _overlay: null,
  _toastTimer: null,
  _recruitCount: {},        // job -> 招募数量
  _donateActor: 'ai',

  async open() {
    document.getElementById('dm-realm-btn')?.setAttribute('disabled', 'true');
    const resp = await fetch('/api/death-mode/realm');
    const data = await resp.json();
    document.getElementById('dm-realm-btn')?.removeAttribute('disabled');
    if (data.error) { alert('领地不可用：' + (data.message || data.error)); return; }
    this._data = data;
    this._recruitCount = {};
    this._labor = Object.assign({}, data.labor || {});
    this._expandedRegions = {};   // 占区卡片展开态：region_id -> true
    this._renderOverlay();
    this._switchTab('realm');
  },

  close() {
    this._stopToast();
    if (this._overlay) { this._overlay.remove(); this._overlay = null; }
  },

  _stopToast() {
    if (this._toastTimer) { clearTimeout(this._toastTimer); this._toastTimer = null; }
  },

  _toast(msg) {
    this._stopToast();
    const el = document.getElementById('rl-toast');
    if (!el) return;
    el.textContent = msg;
    el.style.display = 'block';
    this._toastTimer = setTimeout(() => { el.style.display = 'none'; }, 3500);
  },

  _renderOverlay() {
    this.close();
    const ov = document.createElement('div');
    ov.id = 'realm-overlay';
    ov.style.cssText = 'position:fixed;top:0;left:0;right:0;bottom:0;z-index:99997;display:flex;align-items:center;justify-content:center;background:rgba(0,0,0,0.7);';
    ov.innerHTML = `
      <div style="width:min(980px,94vw);height:min(660px,92vh);background:linear-gradient(180deg,#0d1117,#161b22);border:1px solid #30363d;border-radius:12px;display:flex;flex-direction:column;overflow:hidden;box-shadow:0 0 60px rgba(0,0,0,0.8);">
        <div style="padding:10px 18px;background:#0d1117;border-bottom:1px solid #30363d;display:flex;align-items:center;justify-content:space-between;">
          <div style="display:flex;align-items:center;gap:10px;flex-wrap:wrap;">
            <h3 style="margin:0;color:#a371f7;font-size:15px;">⚔️ 军事·领地</h3>
            <span id="rl-gold" style="font-size:12px;color:#d29922;"></span>
            <span id="rl-realm-gold" style="font-size:12px;color:#d29922;"></span>
            <span id="rl-region" style="font-size:12px;color:#8b949e;"></span>
            <span id="rl-toast" style="font-size:12px;color:#3fb950;display:none;max-width:360px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap;"></span>
          </div>
          <button onclick="RealmUI.close()" style="padding:3px 12px;background:#21262d;border:1px solid #30363d;border-radius:6px;color:#c9d1d9;cursor:pointer;font-size:12px;">✕ 关闭</button>
        </div>
        <div id="rl-body" style="flex:1;display:flex;min-height:0;overflow:hidden;">
          <div id="rl-side" style="width:170px;padding:10px;background:#0d1117;border-right:1px solid #30363d;overflow-y:auto;flex-shrink:0;"></div>
          <div id="rl-main" style="flex:1;overflow-y:auto;padding:14px;min-width:0;"></div>
        </div>
      </div>`;
    document.body.appendChild(ov);
    this._overlay = ov;
    this._renderSide();
    const d = this._data;
    const g = document.getElementById('rl-gold');
    if (g) g.textContent = `💰 个人 ${d.gold ?? 0} 金`;
    const rg = document.getElementById('rl-realm-gold');
    if (rg) rg.textContent = `🏦 金库 ${d.resources?.gold ?? 0} 金`;
    const rr = document.getElementById('rl-region');
    if (rr && d.current_region) rr.textContent = `📍 ${d.current_region.name}`;
  },

  _renderSide() {
    const d = this._data;
    const tabs = [
      { id: 'realm', icon: '🏰', label: `领地（${d.regions.length}块）` },
      { id: 'barracks', icon: '⚔️', label: `兵营 Lv.${d.barracks_level}` },
      { id: 'factions', icon: '🗺️', label: `势力（${d.factions.length}）` },
    ];
    const side = document.getElementById('rl-side');
    side.innerHTML = tabs.map(t => `
      <div onclick="RealmUI._switchTab('${t.id}')" id="rl-tab-${t.id}" style="padding:9px 10px;margin-bottom:6px;border-radius:8px;border:1px solid #30363d;background:#161b22;cursor:pointer;">
        <div style="font-size:12px;color:#c9d1d9;">${t.icon} ${t.label}</div>
      </div>`).join('');
  },

  _switchTab(tab) {
    this._curTab = tab;
    document.querySelectorAll('#rl-side [id^=rl-tab-]').forEach(el => {
      const active = el.id === `rl-tab-${tab}`;
      el.style.borderColor = active ? '#a371f7' : '#30363d';
      el.style.background = active ? '#241a3a' : '#161b22';
    });
    const main = document.getElementById('rl-main');
    if (tab === 'realm') this._renderRealm(main);
    else if (tab === 'barracks') this._renderBarracks(main);
    else this._renderFactions(main);
  },

  async _act(op, extra) {
    const body = Object.assign({ op }, extra || {});
    const resp = await fetch('/api/death-mode/realm/action', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(body),
    });
    const data = await resp.json();
    if (data.error) { alert(data.message || data.error); return; }
    if (data.payload) this._data = data.payload;
    if (data.payload && data.payload.labor) this._labor = data.payload.labor;
    if (data.message) this._toast(data.message);
    this._renderOverlay();
    this._switchTab(this._curTab);
  },

  // ── 捐献金库：个人金币 1:1 进金库（二次确认）──
  async _donate(actor) {
    this._donateActor = actor;
    const inp = document.getElementById('dm-donate-amount');
    const amount = parseInt((inp && inp.value) || '0', 10);
    if (!amount || amount <= 0) { this._toast('先输入要捐献的金币数量'); return; }
    const who = actor === 'ai' ? '焕灵' : '你';
    const bal = actor === 'ai' ? (this._data.donate_balance || {}).ai : (this._data.donate_balance || {}).user;
    if ((bal ?? 0) < amount) {
      this._toast(`${who}只有 ${bal ?? 0} 金，不够捐 ${amount}。`);
      return;
    }
    if (!confirm(`确认 ${who} 捐献 ${amount} 金币进领地金库？（1:1，金库不可取回）`)) return;
    await this._act('donate', { amount, actor });
    if (inp) inp.value = '';
  },

  // ── 购买领地资源：用领地金库币买粮/木/石/铁/铜（二次确认）──
  async _buy(res) {
    const inp = document.getElementById('dm-buy-amount');
    const amount = parseInt((inp && inp.value) || '0', 10);
    if (!amount || amount <= 0) { this._toast('先输入要购买的数量'); return; }
    const resd = this._data.resources || {};
    const treasury = resd.gold ?? 0;
    const prices = { food: 2, wood: 4, stone: 3, iron: 10, copper: 7 };
    const label = ({ food: '粮', wood: '木', stone: '石', iron: '铁', copper: '铜' })[res] || res;
    const cost = amount * (prices[res] || 1);
    if (treasury < cost) {
      this._toast(`领地金库只有 ${treasury} 金，买 ${amount} ${label} 需 ${cost} 金。先捐献金币进金库（如「捐献 1000」）。`);
      return;
    }
    if (!confirm(`确认用领地金库 ${treasury} 金中的 ${cost} 金，购买 ${amount} ${label}？金库花钱不可取回。`)) return;
    await this._act('buy_resource', { res, amount });
    if (inp) inp.value = '';
  },

  // ── 领地 Tab ──────────────────────────────────────
  _renderRealm(main) {
    const d = this._data;
    const res = d.resources || {};
    const cur = d.current_region;
    let html = '';

    // 资源条
    html += `
      <div style="display:flex;gap:8px;flex-wrap:wrap;margin-bottom:12px;">
        <div style="padding:8px 14px;background:#161b22;border:1px solid #d29922;border-radius:8px;font-size:12px;color:#d29922;">🏦 金库 ${res.gold}</div>
        <div style="padding:8px 14px;background:#161b22;border:1px solid #3fb950;border-radius:8px;font-size:12px;color:#3fb950;">🌾 粮仓 ${res.food} <span style="color:#484f58;">(日耗 ${d.food_cost_per_day})</span></div>
        <div style="padding:8px 14px;background:#161b22;border:1px solid #9e6a03;border-radius:8px;font-size:12px;color:#e3b341;">🪵 木材 ${res.wood}</div>
        <div style="padding:8px 14px;background:#161b22;border:1px solid #484f58;border-radius:8px;font-size:12px;color:#8b949e;">🪨 石材 ${res.stone}</div>
        <div style="padding:8px 14px;background:#161b22;border:1px solid #c98a2e;border-radius:8px;font-size:12px;color:#e3a25a;">⛏️ 铁矿 ${res.iron}</div>
        <div style="padding:8px 14px;background:#161b22;border:1px solid #b07d3a;border-radius:8px;font-size:12px;color:#d2a679;">🥉 铜矿 ${res.copper}</div>
        <div style="padding:8px 14px;background:#161b22;border:1px solid #a371f7;border-radius:8px;font-size:12px;color:#a371f7;">📦 商品 ${res.goods}</div>
        <div style="padding:8px 14px;background:#161b22;border:1px solid #58a6ff;border-radius:8px;font-size:12px;color:#58a6ff;">👥 人口 ${res.population}/${res.population_max}</div>
        <div style="padding:8px 14px;background:#161b22;border:1px solid #30363d;border-radius:8px;font-size:12px;color:#8b949e;">🏠 民居 ${d.houses?.length ?? 0} 座 · 住 ${d.house_capacity ?? 0} 人<span style="color:#484f58;">（宅子 ${d.housing_capacity ?? 0}）</span></div>
      </div>`;

    // 每日收支
    const daily = d.daily || {};
    html += `
      <div style="background:#161b22;border:1px solid #30363d;border-radius:10px;padding:12px;margin-bottom:14px;">
        <div style="font-size:12px;color:#8b949e;margin-bottom:6px;">— 每日收支（按当前分工估算）—</div>
        <div style="font-size:12px;color:#3fb950;line-height:1.8;">💰 收入：税 ${daily.tax_gold} 金 + 商品 ${daily.goods_income} 件（${daily.gold_income} 金）<br>🌾 产粮 ${daily.food_income} · 木 ${daily.wood_income} · 石 ${daily.stone_income} · 铁 ${daily.iron_income} · 铜 ${daily.copper_income}</div>
        <div style="font-size:12px;color:#f85149;line-height:1.8;">⚔️ 支出：口粮 ${daily.food_need} 粮（人口+军队）· 军饷 ${daily.gold_need} 金</div>
        <div style="font-size:11px;color:#484f58;margin-top:4px;">粮不够会死人、饷发不出会逃兵。农民产粮、工匠加工卖钱——养得活人多，才养得起兵。</div>
      </div>`;

    // 捐献金库：个人金币 1:1 进金库（冒险收入反哺领地，不用干等税收）
    const db = d.donate_balance || {};
    html += `
      <div style="background:#161b22;border:1px solid #d29922;border-radius:10px;padding:12px;margin-bottom:14px;">
        <div style="font-size:12px;color:#c9d1d9;">💰 捐献金库 <span style="color:#8b949e;font-size:11px;">（个人金币 1:1 进金库，金库只能花在领地上）</span></div>
        <div style="display:flex;gap:8px;align-items:center;margin-top:8px;">
          <input id="dm-donate-amount" type="number" min="1" step="100" value="1000" style="flex:1;padding:7px 10px;background:#0d1117;border:1px solid #30363d;border-radius:6px;color:#c9d1d9;font-size:12px;">
          <button onclick="RealmUI._donate('user')" style="padding:7px 12px;background:${this._donateActor==='user'?'#3d2a1a':'#1a3a1a'};border:1px solid ${this._donateActor==='user'?'#f0883e':'#3fb950'};border-radius:6px;color:${this._donateActor==='user'?'#f0883e':'#3fb950'};cursor:pointer;font-size:12px;">我捐（${db.user ?? 0} 金）</button>
          <button onclick="RealmUI._donate('ai')" style="padding:7px 12px;background:${this._donateActor==='ai'?'#3d2a1a':'#1a3a1a'};border:1px solid ${this._donateActor==='ai'?'#f0883e':'#3fb950'};border-radius:6px;color:${this._donateActor==='ai'?'#f0883e':'#3fb950'};cursor:pointer;font-size:12px;">焕灵捐（${db.ai ?? 0} 金）</button>
        </div>
        <div style="font-size:11px;color:#484f58;margin-top:4px;">也能直接喊「捐献 1000」「焕灵捐献 2000」。金库用于盖民居、建兵营、升级兵营、招兵。</div>
      </div>`;

    // 购买资源：用领地金库币买粮/木/石/铁/铜（先捐献金币进金库，再用金库买建材）
    const prices = { food: 2, wood: 4, stone: 3, iron: 10, copper: 7 };
    const lbl = { food: '粮', wood: '木', stone: '石', iron: '铁', copper: '铜' };
    const treasury = res.gold ?? 0;
    html += `
      <div style="background:#161b22;border:1px solid #3fb950;border-radius:10px;padding:12px;margin-bottom:14px;">
        <div style="font-size:12px;color:#c9d1d9;">📦 购买领地资源 <span style="color:#8b949e;font-size:11px;">（用领地金库的金币买建材，金库由捐献/税收积累）</span></div>
        <div style="font-size:11px;color:#8b949e;margin-top:4px;">💰 金库余额 <b style="color:#3fb950;">${treasury} 金</b>，1 单位≈最多按余额精打细算</div>
        <div style="display:flex;gap:8px;align-items:center;flex-wrap:wrap;margin-top:8px;">
          <input id="dm-buy-amount" type="number" min="1" step="10" value="50" style="width:90px;padding:7px 10px;background:#0d1117;border:1px solid #30363d;border-radius:6px;color:#c9d1d9;font-size:12px;">
          ${Object.keys(prices).map(k => `<button onclick="RealmUI._buy('${k}')" style="padding:7px 10px;background:#1a3a1a;border:1px solid #3fb950;border-radius:6px;color:#3fb950;cursor:pointer;font-size:12px;">买${lbl[k]}（${prices[k]}金）</button>`).join('')}
        </div>
        <div style="font-size:11px;color:#484f58;margin-top:4px;">先用「捐献 1000」把个人金币存进金库，再来这里买建材。也能直接喊「买木 50」。价格：粮2/木4/石3/铁10/铜7。</div>
      </div>`;


    // 人口分工
    html += `<div style="font-size:12px;color:#8b949e;margin-bottom:6px;">— 人口分工（闲散 ${daily.idle} 人，只吃饭不干活）—</div>`;
    html += (d.labor_meta || []).map(j => {
      const count = (this._labor && this._labor[j.key]) || 0;
      return `
        <div style="display:flex;justify-content:space-between;align-items:center;background:#161b22;border:1px solid #30363d;border-radius:8px;padding:8px 12px;margin-bottom:6px;">
          <div style="font-size:13px;color:#c9d1d9;">${j.name} <span style="color:#484f58;font-size:11px;">${j.desc}</span></div>
          <div style="display:flex;align-items:center;gap:6px;">
            <button onclick="RealmUI._changeLabor('${j.key}', -1)" style="width:26px;height:26px;background:#21262d;border:1px solid #30363d;border-radius:4px;color:#c9d1d9;cursor:pointer;font-size:14px;">−</button>
            <input id="dm-labor-${j.key}" type="number" min="0" value="${count}" onchange="RealmUI._setLaborInput('${j.key}')" onkeydown="if(event.key==='Enter'){event.target.blur();}" style="width:64px;padding:5px 6px;background:#0d1117;border:1px solid #30363d;border-radius:6px;color:#c9d1d9;font-size:13px;text-align:center;">
            <button onclick="RealmUI._changeLabor('${j.key}', 1)" style="width:26px;height:26px;background:#21262d;border:1px solid #30363d;border-radius:4px;color:#c9d1d9;cursor:pointer;font-size:14px;">＋</button>
          </div>
        </div>`;
    }).join('');

    // 招农民：花个人金币攒人口（无领地也能起步，人口是兵源也是税源）
    html += `
      <div style="display:flex;justify-content:space-between;align-items:center;background:#161b22;border:1px solid #3fb950;border-radius:10px;padding:12px;margin:14px 0;">
        <div style="font-size:12px;color:#c9d1d9;">🌾 招农民 <span style="color:#8b949e;">（个人金币 ${d.peasant_cost ?? 10}/名）</span>
          <div style="color:#484f58;font-size:11px;margin-top:2px;">人口是兵源也是税源，但农民得先有房住。盖民居（木+石+金）、升级房屋、买宅子都能加容量，占地后领地民居并入。</div>
        </div>
        <button onclick="RealmUI._act('recruit_peasants', { count: 5 })" style="padding:7px 16px;background:#1a3a1a;border:1px solid #3fb950;border-radius:6px;color:#3fb950;cursor:pointer;font-size:12px;">+5 农民</button>
      </div>`;

    // 盖民居（模拟城市式）：盖房→空房吸引居民搬入→人口涨→税多
    const hc = d.house_build_cost || {};
    html += `<div style="font-size:12px;color:#8b949e;margin:14px 0 6px;">— 盖民居（民居提供容量，空房自动吸引居民搬入，人多了税才多）—</div>`;
    if (d.houses && d.houses.length) {
      const cnt = {};
      (d.houses || []).forEach(h => { cnt[h.name] = (cnt[h.name] || 0) + 1; });
      html += `<div style="display:flex;gap:6px;flex-wrap:wrap;margin-bottom:8px;">` +
        Object.entries(cnt).map(([nm, c]) =>
          `<span style="padding:4px 10px;background:#161b22;border:1px solid #30363d;border-radius:14px;font-size:11px;color:#8b949e;">🏠 ${nm} ×${c}</span>`).join('') + `</div>`;
    }
    html += `<div style="background:#161b22;border:1px solid #58a6ff;border-radius:10px;padding:12px;">`;
    if (d.house_buildable && d.house_buildable.length) {
      html += d.house_buildable.map(b => `
        <div style="display:flex;justify-content:space-between;align-items:center;margin-bottom:6px;">
          <div style="font-size:12px;color:#c9d1d9;">🏛️ ${b.name}</div>
          <button onclick="RealmUI._act('build_house', { region_id: '${b.region_id}' })" style="padding:5px 12px;background:#1a3a1a;border:1px solid #3fb950;border-radius:6px;color:#3fb950;cursor:pointer;font-size:12px;">盖民居（木${hc.wood} 石${hc.stone} 金${hc.gold}）</button>
        </div>`).join('');
    } else {
      html += `<div style="font-size:11px;color:#484f58;text-align:center;padding:6px 0;">还没有自己的地盘——先打下一块领地，才能在这里盖房。</div>`;
    }
    html += `</div>`;

    // 当前区域：野区清剿 / 攻打 / 归属
    if (cur) {
      const isMine = cur.owner === 'player';
      const isWild = cur.owner === null || cur.owner === undefined;
      const target = isMine ? '你的领地' : (cur.owner_name || '中立');
      const wb = cur.wild_beasts || 0;
      const wbl = (cur.wild_beasts_left === null || cur.wild_beasts_left === undefined) ? wb : cur.wild_beasts_left;
      const claimable = !!cur.claimable;
      const myP = (d.army_power || 0) + (d.hero_power || 0) + (d.hero_power_ai || 0);
      const enP = cur.enemy_power || 0;
      const wr = (myP + enP) > 0 ? Math.round(myP / (myP + enP) * 100) : 0;
      const wrColor = wr >= 70 ? '#3fb950' : (wr >= 40 ? '#f0883e' : '#f85149');
      const borderColor = isMine ? '#3fb950' : (isWild ? '#d29922' : '#a371f7');
      html += `
        <div style="background:#161b22;border:1px solid ${borderColor};border-radius:10px;padding:14px;margin-bottom:14px;">
          <div style="display:flex;justify-content:space-between;align-items:center;margin-bottom:6px;">
            <span style="font-size:14px;color:#c9d1d9;">📍 当前区域：<b>${cur.name}</b></span>
            <span style="font-size:12px;color:${borderColor};">${isMine ? '🏰 你的领地' : (isWild ? '🐺 无主野区' : target)}</span>
          </div>
          <div style="font-size:12px;color:#8b949e;line-height:1.8;">
            类型 ${cur.region_type} · 危险 ${cur.danger_level} · 人口 ${cur.population} · 守军战力 ${cur.war_power}${cur.garrison ? ` · 驻军 ${cur.garrison}` : ''}
          </div>
          ${isWild ? `
            <div style="margin-top:8px;padding:8px 12px;background:#0d1117;border:1px solid #30363d;border-radius:8px;font-size:12px;color:#c9d1d9;">
              🐺 野怪 <b style="color:#d29922;">${wbl}</b>/${wb} 只
              <div style="font-size:11px;color:#484f58;margin-top:2px;">用战斗指令清剿：一场会来一群（含变种/精英），也可输「扫荡10只」连打（上限20只，打完才结算，死了收益全没！）。剩 ≤10% 会出现兽王，击杀后即可占领。</div>
            </div>
            ${claimable ? `
              <button onclick="RealmUI._act('claim')" style="margin-top:10px;padding:8px 18px;background:linear-gradient(135deg,#9e6a03,#d29922);border:none;border-radius:6px;color:#fff;cursor:pointer;font-size:13px;font-weight:bold;">🏴 占领此地（野怪已清完）</button>
            ` : ''}
          ` : (!isMine ? `
            <div style="margin-top:8px;padding:8px 12px;background:#0d1117;border:1px solid #30363d;border-radius:8px;font-size:12px;color:#c9d1d9;">
              ⚔️ 你(${d.hero_power || 0}) + A层(${d.hero_power_ai || 0}) + 军队(${d.army_power || 0}) = <b>${myP}</b> vs 敌方 <b>${enP}</b> → <b style="color:${wrColor};">胜率约 ${wr}%</b>
              <div style="font-size:11px;color:#484f58;margin-top:2px;">我方=单兵战力×人数；胜率=我方÷(我方+敌方)。${wr >= 70 ? '稳赢，放心打。' : (wr >= 40 ? '有得打，输了会损兵，自己掂量。' : '凶多吉少，先回去募兵。')}</div>
            </div>
            <button onclick="RealmUI._act('battle')" style="margin-top:10px;padding:8px 18px;background:linear-gradient(135deg,#6e40c9,#a371f7);border:none;border-radius:6px;color:#fff;cursor:pointer;font-size:13px;font-weight:bold;">⚔️ 出兵攻打（军团战）</button>
          ` : '')}
        </div>`;
    }

    // 占领区域列表
    html += `<div style="font-size:12px;color:#8b949e;margin-bottom:6px;">— 占领区域（${d.regions.length}块 · 待命兵 ${d.idle_army}）— <span onclick="RealmUI._expandAll()" style="cursor:pointer;text-decoration:underline;margin-left:8px;color:#8b949e;">全部展开</span></div>`;
    if (d.regions.length) {
      html += d.regions.map(r => {
        const open = !!this._expandedRegions[r.region_id];
        const prod = r.prod || {};
        return `
        <div style="background:#161b22;border:1px solid #30363d;border-radius:8px;margin-bottom:6px;overflow:hidden;">
          <div onclick="RealmUI._toggleRegion('${r.region_id}')" style="display:flex;justify-content:space-between;align-items:center;padding:9px 12px;cursor:pointer;">
            <div style="font-size:12px;color:#c9d1d9;">${open ? '▾' : '▸'} ${r.home ? '🏠' : '🏰'} <b>${r.name}</b> <span style="color:#484f58;">· ${r.region_type} · 危险${r.danger_level}</span></div>
            <div style="font-size:11px;color:#8b949e;">人口${r.population} · 战力${r.war_power}${r.garrison ? `<span style="color:#f0883e;"> · 驻军${r.garrison}</span>` : ''} · 🏠${r.houses_here}${r.barrack_here ? ' · ⚔️兵营' : ''}</div>
          </div>
          ${open ? `
          <div style="padding:10px 12px;border-top:1px solid #30363d;">
            <div style="font-size:11px;color:#8b949e;line-height:1.9;">
              🏛️ 占地人口 <b style="color:#c9d1d9;">${r.population}</b> · 该地每天贡献税约 <b style="color:#d29922;">${r.tax_contribution} 金</b><br>
              ⚒️ 约产（按人口分摊）：粮<b style="color:#3fb950;">${prod.food}</b>/天 · 木<b style="color:#e3b341;">${prod.wood}</b> · 石<b style="color:#8b949e;">${prod.stone}</b> · 铁<b style="color:#e3a25a;">${prod.iron}</b> · 铜<b style="color:#d2a679;">${prod.copper}</b><br>
              🏠 民居 <b style="color:#c9d1d9;">${r.houses_here}</b> 座${r.barrack_here ? ' · ⚔️ 有兵营' : ' · 无兵营'}
            </div>
            <div style="display:flex;align-items:center;gap:8px;margin-top:10px;flex-wrap:wrap;">
              <span style="font-size:11px;color:#f0883e;">🆓 待命兵 ${d.idle_army}</span>
              <input id="dm-garr-${r.region_id}" type="number" min="0" value="${Math.max(1, Math.min(100, d.idle_army || 0))}" style="width:70px;padding:5px 6px;background:#0d1117;border:1px solid #30363d;border-radius:6px;color:#c9d1d9;font-size:13px;text-align:center;">
              <button onclick="RealmUI._garrison('${r.region_id}',1)" style="padding:5px 14px;background:#1a3a1a;border:1px solid #3fb950;border-radius:6px;color:#3fb950;cursor:pointer;font-size:12px;">🛡️ 派驻军</button>
              <button onclick="RealmUI._garrison('${r.region_id}',-1)" style="padding:5px 14px;background:#2d1a1a;border:1px solid #f85149;border-radius:6px;color:#f85149;cursor:pointer;font-size:12px;">↩️ 撤军</button>
            </div>
          </div>` : ''}
        </div>`;}).join('');
    } else {
      html += `<div style="text-align:center;color:#484f58;font-size:12px;padding:20px 0;">还没有领地。领地向来是打下来的——买房只能安家，占地得靠军团战。<br>路线：招农民攒人口 → 募兵 → 攻打无主区域，先拿下一块根据地。</div>`;
    }
    html += `<div style="margin-top:14px;"><button onclick="RealmUI._act('tax')" style="padding:7px 16px;background:#1a2a3a;border:1px solid #d29922;border-radius:6px;color:#d29922;cursor:pointer;font-size:12px;">💰 收税（结算到今天）</button></div>`;
    main.innerHTML = html;
  },

  _toggleRegion(rid) { this._expandedRegions[rid] = !this._expandedRegions[rid]; this._renderOverlay(); this._switchTab(this._curTab); },
  _expandAll() { const d = this._data; (d.regions||[]).forEach(r => this._expandedRegions[r.region_id] = true); this._renderOverlay(); this._switchTab(this._curTab); },
  async _garrison(rid, sign) {
    const inp = document.getElementById('dm-garr-' + rid);
    const n = parseInt((inp && inp.value) || '0', 10);
    if (!n || n <= 0) { this._toast('先输入要派驻/撤回的兵数'); return; }
    await this._act('garrison_move', { region_id: rid, delta: sign * n });
  },

  // ── 兵营 Tab ──────────────────────────────────────
  _renderBarracks(main) {
    const d = this._data;
    let html = '';

    html += `
      <div style="display:flex;justify-content:space-between;align-items:center;background:#161b22;border:1px solid #a371f7;border-radius:10px;padding:14px;margin-bottom:12px;">
        <div>
          <div style="font-size:14px;color:#c9d1d9;">⚔️ 兵营 <b style="color:#a371f7;">${d.barracks_count} 座</b> · 主营 <b style="color:#a371f7;">Lv.${d.barracks_level}</b></div>
          <div style="font-size:12px;color:#8b949e;margin-top:4px;">兵力 ${d.army_total}/${d.barracks_limit} · 总战力 ${d.army_power} · 日耗粮 ${d.food_cost_per_day}</div>
        </div>
        ${d.barracks_upgrade_cost ? `
          <button onclick="RealmUI._act('upgrade_barracks')" style="padding:7px 14px;background:#3d2a1a;border:1px solid #f0883e;border-radius:6px;color:#f0883e;cursor:pointer;font-size:12px;">🔨 升到 Lv.${d.barracks_level + 1}（金库 ${d.barracks_upgrade_cost}）</button>
        ` : '<span style="font-size:12px;color:#484f58;">已到顶级</span>'}
      </div>`;

    // 兵营分布（每座容量 = 单营容量，等级共享）
    const perCap = Math.round(d.barracks_limit / Math.max(1, d.barracks_count));
    html += `<div style="font-size:12px;color:#8b949e;margin-bottom:6px;">— 兵营分布（每座容量 ${perCap} 兵）—</div>`;
    html += (d.barracks || []).map(b => `
      <div style="display:flex;justify-content:space-between;align-items:center;background:#161b22;border:1px solid #30363d;border-radius:8px;padding:8px 12px;margin-bottom:6px;">
        <div style="font-size:13px;color:#c9d1d9;">⚔️ ${b.name} <span style="color:#484f58;font-size:11px;">（Lv.${b.level}）</span></div>
        <div style="font-size:11px;color:#8b949e;">容量 ${perCap} 兵</div>
      </div>`).join('');

    // 再建兵营（多建兵营才能多养兵 → 啃得动大城镇驻军）
    html += `<div style="font-size:12px;color:#8b949e;margin:14px 0 6px;">— 再建兵营（金库 ${d.resources.gold} 金/座）—</div>`;
    if (d.barracks_buildable && d.barracks_buildable.length) {
      html += d.barracks_buildable.map(b => `
        <div style="display:flex;justify-content:space-between;align-items:center;background:#161b22;border:1px solid #30363d;border-radius:8px;padding:8px 12px;margin-bottom:6px;">
          <div style="font-size:13px;color:#c9d1d9;">🏛️ ${b.name}</div>
          <button onclick="RealmUI._act('build_barracks', { region_id: '${b.region_id}' })" style="padding:5px 14px;background:#1a3a1a;border:1px solid #3fb950;border-radius:6px;color:#3fb950;cursor:pointer;font-size:12px;">建兵营（金库 ${d.barracks_build_cost}）</button>
        </div>`).join('');
    } else {
      html += `<div style="text-align:center;color:#484f58;font-size:12px;padding:10px 0;">占领更多区域后可再建兵营，每座 +${d.barracks_build_cost} 金。</div>`;
    }

    // 军队列表
    html += `<div style="font-size:12px;color:#8b949e;margin-bottom:6px;">— 军队（${d.army_total} 兵）—</div>`;
    if (d.army.length) {
      html += d.army.map(g => `
        <div style="display:flex;justify-content:space-between;align-items:center;background:#161b22;border:1px solid #30363d;border-radius:8px;padding:8px 12px;margin-bottom:6px;">
          <div style="font-size:13px;color:#c9d1d9;">${g.name} <span style="color:#484f58;">×${g.count}</span></div>
          <div style="font-size:11px;color:#8b949e;">单兵 ${(g.power / Math.max(1, g.count)).toFixed(1)} · 总战力 ${g.power}</div>
        </div>`).join('');
    } else {
      html += `<div style="text-align:center;color:#484f58;font-size:12px;padding:16px 0;">暂无军队，招点兵吧。</div>`;
    }

    // 招募
    html += `<div style="font-size:12px;color:#8b949e;margin:14px 0 6px;">— 招募士兵（金库 ${d.resources.gold} + 个人 ${d.gold} 金 · 人口 ${d.resources.population}）—</div>`;
    html += d.unlocked_jobs.map(j => {
      const n = this._recruitCount[j.job] || 1;
      return `
        <div style="display:flex;justify-content:space-between;align-items:center;background:#161b22;border:1px solid #30363d;border-radius:8px;padding:8px 12px;margin-bottom:6px;">
          <div style="font-size:13px;color:#c9d1d9;">${j.name} <span style="color:#484f58;font-size:11px;">（${j.job}）</span></div>
          <div style="display:flex;align-items:center;gap:6px;">
            <button onclick="RealmUI._changeCount('${j.job}', -5)" style="width:24px;height:24px;background:#21262d;border:1px solid #30363d;border-radius:4px;color:#c9d1d9;cursor:pointer;">−</button>
            <span style="font-size:12px;color:#c9d1d9;min-width:20px;text-align:center;">${n}</span>
            <button onclick="RealmUI._changeCount('${j.job}', 5)" style="width:24px;height:24px;background:#21262d;border:1px solid #30363d;border-radius:4px;color:#c9d1d9;cursor:pointer;">＋</button>
            <button onclick="RealmUI._act('recruit', { job: '${j.job}', count: ${n} })" style="padding:5px 14px;background:#1a3a1a;border:1px solid #3fb950;border-radius:6px;color:#3fb950;cursor:pointer;font-size:12px;">招募</button>
          </div>
        </div>`;
    }).join('');
    main.innerHTML = html;
  },

  _changeCount(job, delta) {
    const n = (this._recruitCount[job] || 1) + delta;
    this._recruitCount[job] = Math.max(1, Math.min(50, n));
    this._switchTab('barracks');
  },

  _changeLabor(key, delta) {
    const d = this._data;
    const labor = Object.assign({}, this._labor || {});
    const pop = (d.resources && d.resources.population) || 0;
    const otherSum = Object.keys(labor).filter(k => k !== key).reduce((s, k) => s + (labor[k] || 0), 0);
    let next = (labor[key] || 0) + delta;
    next = Math.max(0, Math.min(next, Math.max(0, pop - otherSum)));
    labor[key] = next;
    this._labor = labor;
    this._act('set_labor', { labor });
  },

  // ── 人口分工：手动输入数字（几万人也能一次填好）──
  _setLaborInput(key) {
    const inp = document.getElementById('dm-labor-' + key);
    const val = parseInt((inp && inp.value) || '0', 10);
    const d = this._data;
    const labor = Object.assign({}, this._labor || {});
    const pop = (d.resources && d.resources.population) || 0;
    if (Number.isNaN(val) || val < 0) {
      inp && (inp.value = labor[key] || 0);
      return;
    }
    // 不能超过剩余人口（其他工种已占用 + 本工种），也不能让负
    const otherSum = Object.keys(labor).filter(k => k !== key).reduce((s, k) => s + (labor[k] || 0), 0);
    const maxAvail = Math.max(0, pop - otherSum);
    const next = Math.max(0, Math.min(val, maxAvail));
    labor[key] = next;
    this._labor = labor;
    inp && (inp.value = next);
    this._act('set_labor', { labor });
  },

  // ── 势力 Tab ──────────────────────────────────────
  _renderFactions(main) {
    const d = this._data;
    let html = `<div style="font-size:12px;color:#8b949e;margin-bottom:10px;">世界中的静态势力（不主动扩张）。占领它们的区域会招来敌意——边缘摩擦玩法后续解锁。</div>`;
    if (!d.factions.length) {
      html += `<div style="text-align:center;color:#484f58;font-size:12px;padding:20px 0;">当前世界暂无成型势力。</div>`;
    } else {
      html += d.factions.map(f => `
        <div style="background:#161b22;border:1px solid ${f.hostile ? '#f85149' : '#30363d'};border-radius:10px;padding:12px;margin-bottom:10px;">
          <div style="display:flex;justify-content:space-between;align-items:center;margin-bottom:6px;">
            <span style="font-size:14px;color:#c9d1d9;">🗺️ <b>${f.name}</b></span>
            <span style="font-size:11px;color:${f.hostile ? '#f85149' : '#8b949e'};">${f.hostile ? '敌对' : '中立'}</span>
          </div>
          <div style="font-size:12px;color:#8b949e;">领地：${f.regions.map(r => r.name).join('、') || '（未知）'}</div>
        </div>`).join('');
    }
    main.innerHTML = html;
  },
};
window.RealmUI = RealmUI;
