/*
 * 家园 UI（房产 / 菜地 / 储物箱 / 店铺）
 * 支持多套房产：每套独立挂在某个区域，可分别种菜/储物/开店铺。
 * - 房产：买房/修房/睡觉回血
 * - 菜地：种菜 → 按现实时间成熟 → 收获粮食（粮仓可卖）
 * - 储物箱：共享背包 ↔ 储物箱 双向存取
 * - 店铺：挂机收钱，随房屋等级时薪提高
 */
const HomeUI = {
  _data: null,
  _curTab: 'home',
  _selHome: 0,          // 多房产时当前选中的房产下标
  _overlay: null,
  _toastTimer: null,

  async open() {
    document.getElementById('dm-home-btn')?.setAttribute('disabled', 'true');
    const resp = await fetch('/api/death-mode/home');
    const data = await resp.json();
    document.getElementById('dm-home-btn')?.removeAttribute('disabled');
    if (data.error) { alert('家园不可用：' + (data.message || data.error)); return; }
    this._data = data;
    this._selHome = 0;
    this._renderOverlay();
    this._switchTab('home');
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
    const el = document.getElementById('hm-toast');
    if (!el) return;
    el.textContent = msg;
    el.style.display = 'block';
    this._toastTimer = setTimeout(() => { el.style.display = 'none'; }, 3000);
  },

  _renderOverlay() {
    this.close();
    const ov = document.createElement('div');
    ov.id = 'home-overlay';
    ov.style.cssText = 'position:fixed;top:0;left:0;right:0;bottom:0;z-index:99998;display:flex;align-items:center;justify-content:center;background:rgba(0,0,0,0.7);';
    ov.innerHTML = `
      <div style="width:min(960px,94vw);height:min(640px,92vh);background:linear-gradient(180deg,#0d1117,#161b22);border:1px solid #30363d;border-radius:12px;display:flex;flex-direction:column;overflow:hidden;box-shadow:0 0 60px rgba(0,0,0,0.8);">
        <div style="padding:10px 18px;background:#0d1117;border-bottom:1px solid #30363d;display:flex;align-items:center;justify-content:space-between;">
          <div style="display:flex;align-items:center;gap:10px;">
            <h3 style="margin:0;color:#58a6ff;font-size:15px;">🏰 家园</h3>
            <span id="hm-gold" style="font-size:12px;color:#d29922;"></span>
            <span id="hm-region" style="font-size:12px;color:#8b949e;"></span>
            <span id="hm-toast" style="font-size:12px;color:#3fb950;display:none;max-width:320px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap;"></span>
          </div>
          <button onclick="HomeUI.close()" style="padding:3px 12px;background:#21262d;border:1px solid #30363d;border-radius:6px;color:#c9d1d9;cursor:pointer;font-size:12px;">✕ 关闭</button>
        </div>
        <div id="hm-body" style="flex:1;display:flex;min-height:0;overflow:hidden;">
          <div id="hm-side" style="width:170px;padding:10px;background:#0d1117;border-right:1px solid #30363d;overflow-y:auto;flex-shrink:0;"></div>
          <div id="hm-main" style="flex:1;overflow-y:auto;padding:14px;min-width:0;"></div>
        </div>
      </div>`;
    document.body.appendChild(ov);
    this._overlay = ov;
    this._renderSide();
    const gold = document.getElementById('hm-gold');
    if (gold) gold.textContent = `💰 ${this._data.gold ?? 0} 金币`;
    const rg = document.getElementById('hm-region');
    if (rg && this._data.current_region) rg.textContent = `📍 ${this._data.current_region.name}`;
  },

  _renderSide() {
    const d = this._data;
    const tabs = [
      { id: 'home', icon: '🏠', label: `房产（${d.homes.length}处）` },
      { id: 'farm', icon: '🌾', label: '菜地' },
      { id: 'ranch', icon: '🚜', label: '农场' },
      { id: 'storage', icon: '📦', label: '储物箱' },
      { id: 'shop', icon: '🏪', label: '店铺' },
    ];
    const side = document.getElementById('hm-side');
    side.innerHTML = tabs.map(t => `
      <div onclick="HomeUI._switchTab('${t.id}')" id="hm-tab-${t.id}" style="padding:9px 10px;margin-bottom:6px;border-radius:8px;border:1px solid #30363d;background:#161b22;cursor:pointer;">
        <div style="font-size:12px;color:#c9d1d9;">${t.icon} ${t.label}</div>
      </div>`).join('');
  },

  _switchTab(tab) {
    this._curTab = tab;
    document.querySelectorAll('#hm-side [id^=hm-tab-]').forEach(el => {
      const active = el.id === `hm-tab-${tab}`;
      el.style.borderColor = active ? '#58a6ff' : '#30363d';
      el.style.background = active ? '#1a2a3a' : '#161b22';
    });
    const main = document.getElementById('hm-main');
    if (tab === 'home') this._renderHome(main);
    else if (tab === 'farm') this._renderFarm(main);
    else if (tab === 'ranch') this._renderRanch(main);
    else if (tab === 'storage') this._renderStorage(main);
    else this._renderShop(main);
  },

  _home() {
    return this._data.homes[this._selHome];
  },

  // 多房产切换条（菜地/储物箱/店铺共用）
  _renderHomeChips(main) {
    const d = this._data;
    if (!d.homes || d.homes.length <= 1) return;
    main.insertAdjacentHTML('beforeend', `
      <div style="margin-bottom:12px;display:flex;gap:6px;flex-wrap:wrap;">
        ${d.homes.map((h, i) => `
          <button onclick="HomeUI._selectHome(${i})" style="padding:4px 10px;background:${i===this._selHome?'#1a3a2a':'#161b22'};border:1px solid ${i===this._selHome?'#3fb950':'#30363d'};border-radius:14px;color:${i===this._selHome?'#3fb950':'#8b949e'};cursor:pointer;font-size:11px;">
            🏠 ${h.region_name} Lv.${h.house_level}
          </button>`).join('')}
      </div>`);
  },

  _selectHome(i) {
    if (this._data.homes[i]) this._selHome = i;
    this._switchTab(this._curTab);
  },

  async _act(op, extra) {
    const body = Object.assign({ op }, extra || {});
    const resp = await fetch('/api/death-mode/home/action', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(body),
    });
    const data = await resp.json();
    if (data.error) { alert(data.message || data.error); return; }
    if (data.payload) {
      this._data = data.payload;
      this._selHome = Math.min(this._selHome, Math.max(0, this._data.homes.length - 1));
    }
    if (data.message) this._toast(data.message);
    this._renderOverlay();
    this._switchTab(this._curTab);
  },

  // ── 房产 Tab ──────────────────────────────────────
  _renderHome(main) {
    const d = this._data;
    const cur = d.current_region;
    let html = '';
    if (cur) {
      if (d.has_home_here) {
        const h = d.homes.find(x => x.region_id === cur.id);
        html += this._homeCard(h);
        html += `<div style="margin-top:10px;display:flex;gap:8px;flex-wrap:wrap;">
          <button onclick="HomeUI._act('sleep')" style="padding:7px 16px;background:#1a2a3a;border:1px solid #58a6ff;border-radius:6px;color:#58a6ff;cursor:pointer;font-size:12px;">🛏️ 睡觉（回满血蓝）</button>
          ${h.upgrade_cost ? `<button onclick="HomeUI._act('upgrade')" style="padding:7px 16px;background:#3d2a1a;border:1px solid #f0883e;border-radius:6px;color:#f0883e;cursor:pointer;font-size:12px;">🔨 修房扩建 Lv.${h.house_level}→${h.house_level+1}（${h.upgrade_cost}金）</button>` : '<span style="padding:7px 12px;color:#484f58;font-size:12px;">已升到顶级</span>'}
        </div>`;
      } else {
        html += `
          <div style="background:#161b22;border:1px solid #30363d;border-radius:10px;padding:16px;">
            <div style="font-size:14px;color:#c9d1d9;margin-bottom:6px;">📍 当前区域：<b style="color:#58a6ff;">${cur.name}</b></div>
            <div style="font-size:12px;color:#8b949e;margin-bottom:12px;">这里还没有你的房产。买下一处宅子，就能睡觉回血、种菜囤粮、储物开店。</div>
            <button onclick="HomeUI._act('buy')" style="padding:8px 20px;background:linear-gradient(135deg,#238636,#2ea043);border:none;border-radius:6px;color:#fff;cursor:pointer;font-size:13px;font-weight:bold;">🏠 买房（${d.buy_price ?? '?'} 金币）</button>
          </div>`;
      }
    }
    // 全部房产一览
    if (d.homes && d.homes.length) {
      html += `<div style="margin-top:16px;font-size:12px;color:#8b949e;margin-bottom:6px;">— 名下房产（${d.homes.length}处）—</div>`;
      html += d.homes.map(h => `
        <div style="display:inline-block;margin:0 6px 6px 0;padding:6px 12px;background:#161b22;border:1px solid #30363d;border-radius:8px;font-size:12px;color:#c9d1d9;">
          🏠 ${h.region_name} · Lv.${h.house_level} · 粮仓${h.food} · 菜地${h.plots.length}/${h.plot_capacity}
        </div>`).join('');
    } else {
      html += `<div style="margin-top:20px;text-align:center;color:#484f58;font-size:12px;">尚未拥有任何房产，快去一个有人的地方买一间吧。</div>`;
    }
    main.innerHTML = html;
  },

  _homeCard(h) {
    return `
      <div style="background:#161b22;border:1px solid #58a6ff;border-radius:10px;padding:14px;">
        <div style="display:flex;justify-content:space-between;align-items:center;margin-bottom:8px;">
          <span style="font-size:14px;color:#c9d1d9;">🏠 <b>${h.region_name}</b> 的宅子</span>
          <span style="font-size:12px;color:#d29922;">Lv.${h.house_level}/${h.max_level}</span>
        </div>
        <div style="font-size:12px;color:#8b949e;line-height:1.8;">
          📦 储物箱 ${h.storage.items.length}/${h.storage_capacity} · 🌾 粮仓 ${h.food} 份 · 🥬 菜地 ${h.plots.filter(p=>p.status!=='empty').length}/${h.plot_capacity} · 🏪 店铺每小时 ${h.shop_rate} 金 · 🚜 农工 ${(h.farm||{}).peasants ?? 0}/5
        </div>
      </div>`;
  },

  // ── 菜地 Tab ──────────────────────────────────────
  _renderFarm(main) {
    const h = this._home();
    if (!h) { main.innerHTML = '<div style="color:#484f58;text-align:center;padding:40px 0;">还没有房产，先去买房吧。</div>'; return; }
    let html = '';
    this._renderHomeChips(main);
    html += `<div style="font-size:12px;color:#8b949e;margin-bottom:8px;">🏠 ${h.region_name} 的菜地（${h.plots.length}/${h.plot_capacity}）· 收获的粮食存入粮仓，可在店铺卖出。</div>`;

    // 菜地格子
    const now = Math.floor(Date.now() / 1000);
    html += `<div style="display:grid;grid-template-columns:repeat(auto-fill,minmax(120px,1fr));gap:8px;margin-bottom:14px;">`;
    h.plots.forEach((p, i) => {
      if (p.status === 'growing') {
        const total = (p.ready_at || now) - (p.planted_at || now);
        const remain = Math.max(0, (p.ready_at || now) - now);
        const pct = total > 0 ? Math.min(100, Math.round((1 - remain / total) * 100)) : 0;
        const mm = Math.ceil(remain / 60);
        html += `
          <div style="background:#0d1117;border:1px solid #d29922;border-radius:8px;padding:8px;text-align:center;">
            <div style="font-size:20px;">${p.crop_name === '小麦' ? '🌾' : p.crop_name === '玉米' ? '🌽' : p.crop_name === '胡萝卜' ? '🥕' : p.crop_name === '土豆' ? '🥔' : p.crop_name === '南瓜' ? '🎃' : '🌿'}</div>
            <div style="font-size:12px;color:#d29922;margin:4px 0;">${p.crop_name}</div>
            <div style="height:5px;background:#0d1117;border-radius:3px;overflow:hidden;margin-bottom:3px;"><div style="height:100%;width:${pct}%;background:#d29922;"></div></div>
            <div style="font-size:10px;color:#8b949e;">${mm}分钟后熟</div>
          </div>`;
      } else if (p.status === 'ready') {
        html += `
          <div style="background:#1a3a1a;border:1px solid #3fb950;border-radius:8px;padding:8px;text-align:center;">
            <div style="font-size:20px;">${p.crop_name === '小麦' ? '🌾' : p.crop_name === '玉米' ? '🌽' : p.crop_name === '胡萝卜' ? '🥕' : p.crop_name === '土豆' ? '🥔' : p.crop_name === '南瓜' ? '🎃' : '🌿'}</div>
            <div style="font-size:12px;color:#3fb950;margin:4px 0;">${p.crop_name} 已成熟</div>
            <button onclick="HomeUI._act('harvest')" style="width:100%;padding:4px;background:#1a3a1a;border:1px solid #3fb950;border-radius:5px;color:#3fb950;cursor:pointer;font-size:11px;">🌾 收获</button>
          </div>`;
      } else {
        html += `
          <div style="background:#0d1117;border:1px dashed #30363d;border-radius:8px;padding:8px;text-align:center;color:#484f58;">
            <div style="font-size:18px;">🟫</div>
            <div style="font-size:11px;margin-top:4px;">空地</div>
          </div>`;
      }
    });
    html += `</div>`;

    // 作物图鉴 + 种植
    html += `<div style="font-size:12px;color:#8b949e;margin-bottom:8px;">— 作物图鉴（种下后按现实时间成熟，人不在也长）—</div>`;
    html += `<div style="display:grid;grid-template-columns:repeat(auto-fill,minmax(150px,1fr));gap:8px;">`;
    (this._data.crops || []).forEach(c => {
      const busy = h.plots.every(p => p.status !== 'empty');
      html += `
        <div style="background:#161b22;border:1px solid #30363d;border-radius:8px;padding:8px;">
          <div style="font-size:12px;color:#c9d1d9;">${c.icon} <b>${c.name}</b></div>
          <div style="font-size:10px;color:#8b949e;margin:3px 0;">${c.desc} · 收获${c.yield}粮</div>
          <button onclick="HomeUI._act('plant',{crop:'${c.name}'})" ${busy?'disabled':''} style="width:100%;padding:4px;background:#1a3a1a;border:1px solid #3fb950;border-radius:5px;color:#3fb950;cursor:pointer;font-size:11px;">🌱 种植</button>
        </div>`;
    });
    html += `</div>`;
    main.innerHTML = html;
  },

  // ── 农场 Tab（雇农工 + 管家，挂机自动运作） ────────────
  _renderRanch(main) {
    const h = this._home();
    if (!h) { main.innerHTML = '<div style="color:#484f58;text-align:center;padding:40px 0;">还没有房产，先去买房吧。</div>'; return; }
    const f = h.farm || {};
    let html = '';
    this._renderHomeChips(main);
    html += `<div style="font-size:12px;color:#8b949e;margin-bottom:10px;">🚜 ${h.region_name} 的农场 · 农工 ${f.peasants}/${f.peasant_max} · 每小时产粮 <b style="color:#3fb950;">${f.rate ?? 0} 份</b>（人不在也自动长，进粮仓）</div>`;

    // 农工
    html += `
      <div style="background:#161b22;border:1px solid #30363d;border-radius:10px;padding:14px;margin-bottom:14px;">
        <div style="font-size:13px;color:#c9d1d9;margin-bottom:6px;">🧑‍🌾 农工（${f.peasants}/${f.peasant_max}）</div>
        <div style="font-size:12px;color:#8b949e;line-height:1.8;">
          农工自动下田种地，产出的粮食直接入粮仓；房屋等级越高，每人产得越多。<br>
          累计产出 <b style="color:#3fb950;">${f.produced ?? 0}</b> 份 · 粮仓现有 <b style="color:#3fb950;">${h.food}</b> 份
        </div>
        <button onclick="HomeUI._act('hire_farmer')" ${f.peasants >= f.peasant_max ? 'disabled' : ''}
          style="margin-top:10px;padding:7px 18px;background:#1a3a1a;border:1px solid #3fb950;border-radius:6px;color:#3fb950;cursor:pointer;font-size:12px;${f.peasants >= f.peasant_max ? 'opacity:0.4;cursor:not-allowed;' : ''}">
          🧑‍🌾 雇农工（${f.peasant_cost}金）${f.peasants >= f.peasant_max ? '· 已满' : ''}
        </button>
      </div>`;

    // 管家
    html += `
      <div style="background:#161b22;border:1px solid #30363d;border-radius:10px;padding:14px;">
        <div style="font-size:13px;color:#c9d1d9;margin-bottom:6px;">🤵 管家</div>
        <div style="font-size:12px;color:#8b949e;line-height:1.8;">
          ${f.steward
            ? '管家在岗：农场自动收获，超过底线的粮食自动卖掉换成金币，全自动运作，啥都不用管。'
            : '还没请管家：农场只自动产粮进粮仓，卖粮要你自己动手。请管家后可全自动（粮仓保留底线，多的自动卖）。'}
        </div>
        ${f.steward ? '' : `
        <button onclick="HomeUI._act('hire_steward')" ${f.peasants < 1 ? 'disabled' : ''}
          style="margin-top:10px;padding:7px 18px;background:#3d2a1a;border:1px solid #f0883e;border-radius:6px;color:#f0883e;cursor:pointer;font-size:12px;${f.peasants < 1 ? 'opacity:0.4;cursor:not-allowed;' : ''}">
          🤵 请管家（${f.steward_cost}金）${f.peasants < 1 ? '· 需先雇农工' : ''}
        </button>`}
      </div>`;
    main.innerHTML = html;
  },

  // ── 储物箱 Tab ────────────────────────────────────
  _renderStorage(main) {
    const h = this._home();
    if (!h) { main.innerHTML = '<div style="color:#484f58;text-align:center;padding:40px 0;">还没有房产，先去买房吧。</div>'; return; }
    let html = '';
    this._renderHomeChips(main);
    html += `<div style="font-size:12px;color:#8b949e;margin-bottom:10px;">🏠 ${h.region_name} 的储物箱（${h.storage.items.length}/${h.storage_capacity}）· 存放暂时用不上的东西。</div>`;

    html += `<div style="font-size:12px;color:#58a6ff;margin-bottom:6px;">📦 储物箱</div>`;
    if (!h.storage.items.length) {
      html += `<div style="background:#0d1117;border:1px dashed #30363d;border-radius:8px;padding:12px;color:#484f58;font-size:12px;margin-bottom:14px;">箱子空空如也。</div>`;
    } else {
      html += `<div style="display:flex;flex-wrap:wrap;gap:8px;margin-bottom:14px;">`;
      h.storage.items.forEach(it => {
        html += `
          <div style="background:#161b22;border:1px solid #30363d;border-radius:8px;padding:8px;font-size:12px;color:#c9d1d9;min-width:120px;">
            🎒 ${it.name} ×${it.qty}
            <button onclick="HomeUI._act('storage_take',{item:'${it.name}',qty:1})" style="width:100%;margin-top:6px;padding:4px;background:#1a2a3a;border:1px solid #58a6ff;border-radius:5px;color:#58a6ff;cursor:pointer;font-size:11px;">取出</button>
          </div>`;
      });
      html += `</div>`;
    }

    html += `<div style="font-size:12px;color:#58a6ff;margin-bottom:6px;">🎒 共享背包（可存入）</div>`;
    const inv = this._data.shared_inventory || [];
    if (!inv.length) {
      html += `<div style="background:#0d1117;border:1px dashed #30363d;border-radius:8px;padding:12px;color:#484f58;font-size:12px;">背包里没有可存放的物品。</div>`;
    } else {
      html += `<div style="display:flex;flex-wrap:wrap;gap:8px;">`;
      inv.forEach(it => {
        html += `
          <div style="background:#161b22;border:1px solid #30363d;border-radius:8px;padding:8px;font-size:12px;color:#c9d1d9;min-width:120px;">
            🎒 ${it.name} ×${it.qty || 1}
            <button onclick="HomeUI._act('storage_put',{item:'${it.name}',qty:1})" style="width:100%;margin-top:6px;padding:4px;background:#3d2a1a;border:1px solid #f0883e;border-radius:5px;color:#f0883e;cursor:pointer;font-size:11px;">存入</button>
          </div>`;
      });
      html += `</div>`;
    }
    main.innerHTML = html;
  },

  // ── 店铺 Tab ──────────────────────────────────────
  _renderShop(main) {
    const h = this._home();
    if (!h) { main.innerHTML = '<div style="color:#484f58;text-align:center;padding:40px 0;">还没有房产，先去买房吧。</div>'; return; }
    let html = '';
    this._renderHomeChips(main);
    html += `
      <div style="background:#161b22;border:1px solid #30363d;border-radius:10px;padding:14px;margin-bottom:14px;">
        <div style="font-size:13px;color:#c9d1d9;margin-bottom:6px;">🏪 ${h.region_name} 的店铺</div>
        <div style="font-size:12px;color:#8b949e;line-height:1.8;">
          时薪：<b style="color:#d29922;">${h.shop_rate} 金币/小时</b>（随房屋等级提升）<br>
          累计营业：<b style="color:#d29922;">${h.shop.collected ?? 0} 金币</b>
        </div>
        <button onclick="HomeUI._act('shop')" style="margin-top:10px;padding:7px 18px;background:#3d2a1a;border:1px solid #f0883e;border-radius:6px;color:#f0883e;cursor:pointer;font-size:12px;">💰 收取店铺进账</button>
      </div>
      <div style="background:#161b22;border:1px solid #30363d;border-radius:10px;padding:14px;">
        <div style="font-size:13px;color:#c9d1d9;margin-bottom:6px;">🌾 粮仓 · 卖出换钱</div>
        <div style="font-size:12px;color:#8b949e;margin-bottom:10px;">现有粮食 <b style="color:#3fb950;">${h.food}</b> 份，每份可卖 ${this._data.food_sell_price ?? 2} 金币。</div>
        <div style="display:flex;gap:8px;flex-wrap:wrap;">
          <button onclick="HomeUI._act('sell_food',{qty:5})" ${h.food<5?'disabled':''} style="padding:6px 14px;background:#1a3a1a;border:1px solid #3fb950;border-radius:6px;color:#3fb950;cursor:pointer;font-size:12px;">卖5份</button>
          <button onclick="HomeUI._act('sell_food',{qty:50})" ${h.food<50?'disabled':''} style="padding:6px 14px;background:#1a3a1a;border:1px solid #3fb950;border-radius:6px;color:#3fb950;cursor:pointer;font-size:12px;">卖50份</button>
          <button onclick="HomeUI._act('sell_food',{qty:99999})" ${h.food<=0?'disabled':''} style="padding:6px 14px;background:#1a3a1a;border:1px solid #3fb950;border-radius:6px;color:#3fb950;cursor:pointer;font-size:12px;">全部卖出</button>
        </div>
      </div>`;
    main.innerHTML = html;
  },
};

window.HomeUI = HomeUI;
