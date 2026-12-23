// Jetson 协议层性能测试台前端逻辑 + 原生 SVG 折线图与延迟直方图引擎
const THEME_STORAGE_KEY = "mscape_theme";

function getCurrentTheme() {
  return document.documentElement.dataset.theme === "dark" ? "dark" : "light";
}

function updateThemeToggleButton() {
  const isDark = getCurrentTheme() === "dark";
  const btn = document.getElementById("btnThemeToggle");
  if (btn) {
    btn.title = isDark ? "当前：暗色模式（点击切换浅色）" : "当前：浅色模式（点击切换暗色）";
    btn.setAttribute("aria-pressed", isDark ? "true" : "false");
  }
}

function applyTheme(theme, persist = true) {
  const next = theme === "dark" ? "dark" : "light";
  document.documentElement.dataset.theme = next;
  if (persist) {
    try { localStorage.setItem(THEME_STORAGE_KEY, next); } catch (_e) {}
  }
  updateThemeToggleButton();
}

function toggleTheme() {
  applyTheme(getCurrentTheme() === "dark" ? "light" : "dark", true);
}

let currentProfile = null;
let currentProfileId = "";
let allProfiles = [];
let allProfileSeries = [];
let cfgFilterSeries = "ALL";
let currentPreset = "standard";
let activeTab = "overview";
let lastBenchStatus = null;
let logAfterSeq = 0;
let logTotalLines = 0;

const MODULE_ORDER = ["gpio", "serial", "can", "usb", "ethernet", "spi", "i2c", "modem5g", "pcie_wifi", "interference"];
const MODULE_LABELS = {
  gpio: "(1) GPIO 时序与扫频",
  serial: "(2) COM 485/232 误码",
  can: "(3) CAN / CANFD 负载",
  usb: "(4) USB 3.2 吞吐稳态",
  ethernet: "(5) Ethernet 深度打流",
  spi: "(6) SPI 频率与误码",
  i2c: "(7) I2C 事务与 NACK",
  modem5g: "(8) 5G 模组协议射频",
  pcie_wifi: "(9) PCIe/NVMe & WiFi",
  interference: "(10) 多接口并发干扰",
};

function esc(s) {
  return String(s == null ? "" : s)
    .replace(/&/g, "&amp;")
    .replace(/</g, "&lt;")
    .replace(/>/g, "&gt;")
    .replace(/"/g, "&quot;");
}

async function api(url, opts = {}) {
  const res = await fetch(url, {
    headers: { "Content-Type": "application/json" },
    ...opts,
  });
  const text = await res.text();
  let data = {};
  try {
    data = text ? JSON.parse(text) : {};
  } catch (e) {
    if (!res.ok) throw new Error(`HTTP ${res.status}: ${text.slice(0, 120)}`);
    throw new Error("JSON 解析失败: " + e.message);
  }
  if (!res.ok && !data.error) throw new Error(`HTTP ${res.status}`);
  return data;
}

// ==================== 导航与模态框 ====================
function switchTab(tab) {
  activeTab = tab;
  document.querySelectorAll("#sidebarNav .nav-item").forEach(el => {
    el.classList.toggle("active", el.dataset.tab === tab);
  });
  document.querySelectorAll(".section").forEach(sec => {
    sec.classList.toggle("active", sec.id === "tab-" + tab);
  });
  if (tab === "reports") refreshBaselinesAndReports();
  if (tab === "diag") refreshDiagTab();
  if (tab === "config") renderProfileManagerList();
}

function _setModalWide(isWide) {
  const m = document.querySelector("#modalBackdrop .modal");
  if (m) m.classList.toggle("modal-wide", Boolean(isWide));
}

function closeModal() {
  document.getElementById("modalBackdrop").classList.remove("open");
  _setModalWide(false);
}

function toggleLogDrawer() {
  document.getElementById("logDrawer").classList.toggle("collapsed");
}

function setBenchPreset(preset) {
  currentPreset = preset || "standard";
  document.querySelectorAll("#presetSeg .seg-btn").forEach(b => {
    b.classList.toggle("active", b.dataset.preset === currentPreset);
  });
}

function toggleAllSuiteChecks(checked) {
  document.querySelectorAll(".suite-chk").forEach(el => { el.checked = Boolean(checked); });
}

// ==================== 共享多型号 / 多硬件版本配置文件管理 ====================
async function loadProfileList(selectId = "") {
  const data = await api("/api/profiles");
  allProfiles = data.profiles || [];
  allProfileSeries = data.series_list || [];
  if (cfgFilterSeries !== "ALL" && !allProfileSeries.includes(cfgFilterSeries)) cfgFilterSeries = "ALL";

  const navBadge = document.getElementById("nav-badge-config");
  if (navBadge) navBadge.textContent = `${allProfiles.length}份`;

  const sel = document.getElementById("profileSelect");
  const groups = new Map();
  allProfiles.forEach(p => {
    const key = `${p.series || "自定义系列"} · ${p.product || p.model}`;
    if (!groups.has(key)) groups.set(key, []);
    groups.get(key).push(p);
  });
  let html = `<option value="">-- 请选择机型配置 (未选) --</option>`;
  groups.forEach((items, label) => {
    html += `<optgroup label="${esc(label)}">` +
      items.map(p => `<option value="${esc(p.id)}">${esc(p.model)}</option>`).join("") +
      `</optgroup>`;
  });
  sel.innerHTML = html;
  sel.onchange = () => loadProfile(sel.value);

  if (selectId && allProfiles.some(p => p.id === selectId)) {
    sel.value = selectId;
    await loadProfile(selectId);
  } else {
    sel.value = "";
    currentProfile = null;
    currentProfileId = "";
    _renderProfileEditorPreview();
  }
  renderProfileManagerList();
}

async function loadProfile(pid) {
  if (!pid) {
    currentProfile = null;
    currentProfileId = "";
    _renderProfileEditorPreview();
    renderProfileManagerList();
    return;
  }
  try {
    currentProfile = await api("/api/profiles/" + encodeURIComponent(pid));
    currentProfileId = currentProfile._id || pid;
    const sel = document.getElementById("profileSelect");
    if (sel) sel.value = currentProfileId;

    // 同步型号配置中的关键默认参数到协议测试输入框
    if (currentProfile.ethernet?.iperf_server_ip) {
      document.getElementById("p_eth_ip").value = currentProfile.ethernet.iperf_server_ip;
    }
    if (currentProfile.peripherals?.modem_5g_keyword) {
      document.getElementById("p_5g_kw").value = currentProfile.peripherals.modem_5g_keyword;
    }
    if (currentProfile.wifi?.ping_target) {
      document.getElementById("p_pw_wping").value = currentProfile.wifi.ping_target;
    }
    document.getElementById("overviewSubText").textContent =
      `当前已加载型号 [${currentProfile.model}] (${currentProfile.series || "-"} / ${currentProfile.hw_rev || "-"}) — ${currentProfile.description || "可执行全套协议深度压测"}`;
    _renderProfileEditorPreview();
    renderProfileManagerList();
  } catch (e) {
    alert("加载型号配置失败: " + e.message);
  }
}

function _renderProfileEditorPreview() {
  const card = document.getElementById("cfgPreviewCard");
  if (!card) return;
  if (!currentProfile) {
    card.style.display = "none";
    return;
  }
  card.style.display = "block";
  document.getElementById("cfgPreviewTitle").textContent =
    `当前选中配置：${currentProfile.model || currentProfileId} (${currentProfileId}.json)`;
  const copy = JSON.parse(JSON.stringify(currentProfile));
  delete copy._id;
  document.getElementById("cfgJsonEditor").value = JSON.stringify(copy, null, 2);
}

function setCfgSeriesFilter(series) {
  cfgFilterSeries = series || "ALL";
  renderProfileManagerList();
}

function renderProfileManagerList() {
  const tabsEl = document.getElementById("cfgSeriesTabs");
  const bodyEl = document.getElementById("cfgProfileLibBody");
  const cntBadge = document.getElementById("cfgLibCountBadge");
  if (!bodyEl) return;
  if (cntBadge) cntBadge.textContent = `${allProfiles.length} 份`;

  if (tabsEl) {
    const counts = {};
    allProfiles.forEach(p => {
      const s = p.series || "自定义系列";
      counts[s] = (counts[s] || 0) + 1;
    });
    const pills = [
      { key: "ALL", label: `全部 (${allProfiles.length})` },
      ...allProfileSeries.map(s => ({ key: s, label: `${s} (${counts[s] || 0})` })),
    ];
    tabsEl.innerHTML = pills.map(it =>
      `<button type="button" class="cfg-series-pill ${cfgFilterSeries === it.key ? "active" : ""}" data-series="${esc(it.key)}" onclick="setCfgSeriesFilter(this.dataset.series)">${esc(it.label)}</button>`
    ).join("");
  }

  const kw = (document.getElementById("cfgSearchInput")?.value || "").trim().toLowerCase();
  const filtered = allProfiles.filter(p => {
    if (cfgFilterSeries !== "ALL" && (p.series || "自定义系列") !== cfgFilterSeries) return false;
    if (!kw) return true;
    return `${p.model} ${p.product} ${p.hw_rev} ${p.series} ${p.description}`.toLowerCase().includes(kw);
  });

  if (!filtered.length) {
    bodyEl.innerHTML = `<div class="text-muted" style="padding:12px;">未找到匹配的配置文件</div>`;
    return;
  }

  const grouped = new Map();
  filtered.forEach(p => {
    const k = `${p.series || "自定义系列"}||${p.product || p.model}`;
    if (!grouped.has(k)) grouped.set(k, { series: p.series || "自定义系列", product: p.product || p.model, revs: [] });
    grouped.get(k).revs.push(p);
  });

  const html = [];
  grouped.forEach(grp => {
    const rowsHtml = grp.revs.map(p => {
      const isAct = p.id === currentProfileId;
      const s = p.summary || {};
      const chips = [
        `GPIO ${s.gpio_count ?? 0}组`,
        `485 ${s.rs485_count ?? 0}组`,
        `CAN ${s.can_count ?? 0}组`,
        s.spi_enabled === false ? "SPI关" : "SPI开",
      ];
      return `
        <div class="cfg-rev-row ${isAct ? "is-active" : ""}">
          <div class="cfg-rev-top">
            <div class="row" style="gap:6px;">
              <span class="badge ${isAct ? "badge-pass" : ""}">${esc(p.hw_rev || "默认")}</span>
              <b>${esc(p.model)}</b>
              <span class="mono text-muted" style="font-size:11px;">${esc(p.filename)}</span>
            </div>
            <div class="row" style="gap:4px;">
              <button class="${isAct ? "btn-success" : "btn-primary"} btn-sm" data-pid="${esc(p.id)}" onclick="selectProfileFromLib(this.dataset.pid)">${isAct ? "✓ 已选用" : "📌 选用"}</button>
              <button class="btn-sm" data-pid="${esc(p.id)}" onclick="openDeriveProfileModal(this.dataset.pid)">📋 复制新版</button>
              <button class="btn-sm" data-pid="${esc(p.id)}" onclick="openProfileDiffModal(this.dataset.pid)">⚖️ 对比</button>
              <button class="btn-sm" data-pid="${esc(p.id)}" onclick="exportProfileById(this.dataset.pid)">⬇</button>
              <button class="btn-danger btn-sm" data-pid="${esc(p.id)}" onclick="deleteProfileById(this.dataset.pid)">🗑</button>
            </div>
          </div>
          <div class="row" style="gap:4px;">${chips.map(c => `<span class="cfg-chip">${esc(c)}</span>`).join("")}</div>
        </div>
      `;
    }).join("");
    html.push(`
      <div class="cfg-product-card">
        <div class="cfg-product-head">
          <span><span class="badge badge-run">${esc(grp.series)}</span> ${esc(grp.product)}</span>
          <span class="badge">${grp.revs.length} 个版本</span>
        </div>
        <div>${rowsHtml}</div>
      </div>
    `);
  });
  bodyEl.innerHTML = html.join("");
}

async function selectProfileFromLib(pid) {
  await loadProfile(pid);
}

async function saveRawProfileJson() {
  if (!currentProfile || !currentProfileId) return alert("请先选择一个配置文件！");
  try {
    const parsed = JSON.parse(document.getElementById("cfgJsonEditor").value);
    const res = await api("/api/profiles/save", {
      method: "POST",
      body: JSON.stringify({ id: currentProfileId, profile: parsed }),
    });
    if (res.ok) {
      await loadProfileList(res.profile._id);
      alert("✅ 配置文件已保存！");
    } else alert("保存失败: " + (res.error || ""));
  } catch (e) {
    alert("JSON 语法错误: " + e.message);
  }
}

async function handleImportProfileFile(input) {
  const files = Array.from(input.files || []);
  if (!files.length) return;
  input.value = "";
  const okList = [];
  const errList = [];
  let lastId = "";
  for (const file of files) {
    try {
      const content = await file.text();
      const res = await api("/api/profiles/import", {
        method: "POST",
        body: JSON.stringify({ content, filename: file.name }),
      });
      if (res.ok) {
        lastId = res.profile._id;
        okList.push(res.summary.model);
      } else {
        errList.push(`${file.name}: ${res.error}`);
      }
    } catch (e) {
      errList.push(`${file.name}: ${e.message}`);
    }
  }
  if (okList.length) await loadProfileList(lastId);
  alert(`导入完成：成功 ${okList.length} 份 (${okList.join(", ")})` + (errList.length ? `\n失败 ${errList.length} 份:\n${errList.join("\n")}` : ""));
}

function downloadJsonTemplate() {
  const a = document.createElement("a");
  a.href = "/api/profiles/template";
  a.download = "jetson_model_template.json";
  a.click();
}

async function exportProfileById(pid) {
  try {
    const prof = await api("/api/profiles/" + encodeURIComponent(pid));
    delete prof._id;
    const blob = new Blob([JSON.stringify(prof, null, 2)], { type: "application/json;charset=utf-8" });
    const url = URL.createObjectURL(blob);
    const a = document.createElement("a");
    a.href = url;
    a.download = `${prof.model || pid}.json`;
    a.click();
    setTimeout(() => URL.revokeObjectURL(url), 3000);
  } catch (e) {
    alert("导出失败: " + e.message);
  }
}

async function deleteProfileById(pid) {
  if (!confirm(`确定删除配置文件 ${pid}.json 吗？`)) return;
  const res = await api("/api/profiles/delete", { method: "POST", body: JSON.stringify({ id: pid }) });
  if (res.ok) await loadProfileList(currentProfileId === pid ? "" : currentProfileId);
}

function openDeriveProfileModal(baseId = "") {
  const chosenId = baseId || currentProfileId || (allProfiles[0] ? allProfiles[0].id : "");
  if (!chosenId) return alert("暂无可复制的基准配置文件！");
  const base = allProfiles.find(p => p.id === chosenId) || { id: chosenId, model: chosenId, series: "N系列", product: chosenId, hw_rev: "A1.0" };
  _setModalWide(false);
  document.getElementById("modalTitle").textContent = `📋 复制派生新硬件版本（基准：${base.model}）`;
  document.getElementById("modalBody").innerHTML = `
    <div style="display:flex;flex-direction:column;gap:10px;">
      <input type="hidden" id="deriveBaseId" value="${esc(base.id)}" />
      <div class="row">
        <label style="flex:1;">系列:<br><input type="text" id="deriveSeries" value="${esc(base.series || "")}" style="width:100%;margin-top:4px;"></label>
        <label style="flex:1;">机型:<br><input type="text" id="deriveProduct" value="${esc(base.product || base.model)}" style="width:100%;margin-top:4px;"></label>
        <label style="flex:1;">新版本:<br><input type="text" id="deriveHwRev" value="${esc((base.hw_rev || "A1.0") + ".1")}" style="width:100%;margin-top:4px;"></label>
      </div>
      <label>备注说明:<br><input type="text" id="deriveDesc" placeholder="如：改了 GPIO/CAN 引脚" style="width:100%;margin-top:4px;"></label>
      <div class="row" style="justify-content:flex-end;">
        <button class="btn-sm" onclick="closeModal()">取消</button>
        <button class="btn-success btn-sm" onclick="submitDeriveProfile()">✔ 生成新配置文件</button>
      </div>
    </div>
  `;
  document.getElementById("modalBackdrop").classList.add("open");
}

async function submitDeriveProfile() {
  const res = await api("/api/profiles/derive", {
    method: "POST",
    body: JSON.stringify({
      base_id: document.getElementById("deriveBaseId").value,
      series: document.getElementById("deriveSeries").value.trim(),
      product: document.getElementById("deriveProduct").value.trim(),
      hw_rev: document.getElementById("deriveHwRev").value.trim(),
      description: document.getElementById("deriveDesc").value.trim(),
    }),
  });
  if (!res.ok) return alert("复制失败: " + (res.error || ""));
  closeModal();
  await loadProfileList(res.profile._id);
  alert(`✅ 已生成新配置文件 [${res.profile.model}]！`);
}

function openProfileDiffModal(idA = "") {
  if (allProfiles.length < 2) return alert("至少需要 2 份配置文件才能对比！");
  const firstId = idA || currentProfileId || allProfiles[0].id;
  const second = allProfiles.find(p => p.id !== firstId) || allProfiles[0];
  const opts = (sel) => allProfiles.map(p => `<option value="${esc(p.id)}" ${p.id === sel ? "selected" : ""}>[${esc(p.series)}] ${esc(p.model)}</option>`).join("");
  _setModalWide(true);
  document.getElementById("modalTitle").textContent = "⚖️ 配置文件硬件差异对比";
  document.getElementById("modalBody").innerHTML = `
    <div class="row" style="margin-bottom:10px;">
      <select id="diffSelectA" style="flex:1" onchange="runProfileDiffNow()">${opts(firstId)}</select>
      <select id="diffSelectB" style="flex:1" onchange="runProfileDiffNow()">${opts(second.id)}</select>
      <button class="btn-primary btn-sm" onclick="runProfileDiffNow()">刷新对比</button>
    </div>
    <div id="diffResultBox"></div>
  `;
  document.getElementById("modalBackdrop").classList.add("open");
  runProfileDiffNow();
}

async function runProfileDiffNow() {
  const idA = document.getElementById("diffSelectA").value;
  const idB = document.getElementById("diffSelectB").value;
  const box = document.getElementById("diffResultBox");
  if (idA === idB) { box.innerHTML = `<div class="text-muted">请选择两份不同的配置</div>`; return; }
  const res = await api("/api/profiles/diff", { method: "POST", body: JSON.stringify({ id_a: idA, id_b: idB }) });
  if (!res.ok) { box.innerHTML = `<div class="text-fail">${esc(res.error)}</div>`; return; }
  if (res.identical) { box.innerHTML = `<div class="text-pass">两份配置硬件参数完全一致！</div>`; return; }
  box.innerHTML = `<table><thead><tr><th>模块</th><th>项</th><th>${esc(res.model_a.model)}</th><th>${esc(res.model_b.model)}</th></tr></thead><tbody>` +
    (res.diffs || []).map(d => `<tr><td><b>${esc(d.module)}</b></td><td>${esc(d.field)}</td><td class="mono text-fail">${esc(d.val_a)}</td><td class="mono text-pass">${esc(d.val_b)}</td></tr>`).join("") +
    `</tbody></table>`;
}

// ==================== 硬件自动探测 ====================
async function refreshHardwareDiscover() {
  try {
    const kw = document.getElementById("p_5g_kw")?.value || "RM500U-CNV";
    const d = await api("/api/discover?modem_kw=" + encodeURIComponent(kw));

    // Ethernet 网口下拉
    const eths = d.eth_ifaces || [];
    const ethOpts = `<option value="">自动选择</option>` + eths.map(e =>
      `<option value="${esc(e.name)}">${esc(e.name)} (${e.speed_mbps || "-"}M ${e.ip || "无IP"})</option>`
    ).join("");
    document.getElementById("p_eth_iface").innerHTML = ethOpts;
    document.getElementById("p_eth_peer").innerHTML = ethOpts;

    // USB 探测摘要
    const usbs = d.usb_storage || [];
    document.getElementById("discUsbSummary").textContent = usbs.length
      ? "已探测 USB 存储：" + usbs.map(u => `${u.product} (${u.speed_mbps}M ${u.protocol} -> ${u.mountpoint || "未挂载"})`).join(" | ")
      : "当前未检测到外接 USB 存储盘（请插上 USB3 SSD/U 盘并挂载）";

    // 5G 模组探测摘要
    const m5 = d.modem5g || {};
    document.getElementById("disc5gSummary").innerHTML = m5.found
      ? `<span class="text-pass">✓ 已探测 5G 模组：<b>${esc(m5.product)}</b> (${esc(m5.bus)} ${m5.link_speed_mbps || "-"}Mbps) | 网卡: ${esc(m5.primary_net || "无")} (${esc(m5.ip || "未获IP")}) | AT口: ${esc((m5.at_ports || []).join(", ") || "无")}</span>`
      : `<span class="text-warn">⚠ 暂未探测到 5G 模组（关键词 ${esc(kw)}），请确认 M.2 模组已安装供电</span>`;

    // 工具体检徽章
    const tools = d.tools || {};
    const tBox = document.getElementById("diagToolsBadges");
    if (tBox) {
      tBox.innerHTML = Object.entries(tools).map(([k, ok]) =>
        `<span class="badge ${ok ? "badge-pass" : "badge-warn"}">${ok ? "✓" : "✕"} ${esc(k)}</span>`
      ).join("");
    }
  } catch (e) {
    console.error("discover 失败:", e);
  }
}

// ==================== 参数收集与压测启动/中止 ====================
function _parseNumList(str, isFloat = false) {
  return String(str || "").split(/[,;\s]+/).map(x => (isFloat ? parseFloat(x) : parseInt(x, 10))).filter(x => !isNaN(x) && x > 0);
}

function collectModuleParams(mod) {
  if (mod === "gpio") {
    return {
      mode: document.getElementById("p_gpio_mode").value,
      samples: Number(document.getElementById("p_gpio_samples").value || 200),
      freqs_hz: _parseNumList(document.getElementById("p_gpio_freqs").value, false),
      glitch_hold_s: Number(document.getElementById("p_gpio_glitch").value || 1.0),
      wave_hz: Number(document.getElementById("p_gpio_wave_hz").value || 500),
      wave_duration_s: Number(document.getElementById("p_gpio_wave_dur").value || 5),
    };
  }
  if (mod === "serial") {
    return {
      com_mode: document.getElementById("p_serial_mode").value,
      baudrates: _parseNumList(document.getElementById("p_serial_bauds").value, false),
      frame_size: Number(document.getElementById("p_serial_fsize").value || 128),
      frame_count: Number(document.getElementById("p_serial_fcnt").value || 30),
      test_turnaround: document.getElementById("p_serial_turnaround").checked,
    };
  }
  if (mod === "can") {
    const spTxt = document.getElementById("p_can_sp").value.trim();
    return {
      load_steps: _parseNumList(document.getElementById("p_can_loads").value, false),
      step_duration_s: Number(document.getElementById("p_can_dur").value || 1.5),
      fd_dlc: Number(document.getElementById("p_can_dlc").value || 64),
      sample_point: spTxt ? parseFloat(spTxt) : null,
    };
  }
  if (mod === "usb") {
    return {
      seq_mb: Number(document.getElementById("p_usb_seqmb").value || 128),
      rand_ios: Number(document.getElementById("p_usb_rand").value || 400),
      concurrent_ports: document.getElementById("p_usb_concurrent").checked,
      mountpoint: document.getElementById("p_usb_mp").value.trim(),
    };
  }
  if (mod === "ethernet") {
    return {
      iface: document.getElementById("p_eth_iface").value,
      server_ip: document.getElementById("p_eth_ip").value.trim(),
      port: Number(document.getElementById("p_eth_port").value || 5201),
      duration_s: Number(document.getElementById("p_eth_dur").value || 8),
      parallel: Number(document.getElementById("p_eth_par").value || 4),
      udp_matrix: document.getElementById("p_eth_udp").checked,
      udp_bw_mbps: Number(document.getElementById("p_eth_udpbw").value || 500),
      dual_netns: document.getElementById("p_eth_netns").checked,
      peer_iface: document.getElementById("p_eth_peer").value,
    };
  }
  if (mod === "spi") {
    return {
      test_type: document.getElementById("p_spi_type").value,
      spi_mode: Number(document.getElementById("p_spi_mode").value || 0),
      freqs_mhz: _parseNumList(document.getElementById("p_spi_freqs").value, true),
      block_size: Number(document.getElementById("p_spi_bsize").value || 2048),
      rounds: Number(document.getElementById("p_spi_rounds").value || 25),
    };
  }
  if (mod === "i2c") {
    return {
      transactions: Number(document.getElementById("p_i2c_tx").value || 500),
      bus: document.getElementById("p_i2c_bus").value.trim(),
      addr: document.getElementById("p_i2c_addr").value.trim(),
    };
  }
  if (mod === "modem5g") {
    return {
      keyword: document.getElementById("p_5g_kw").value.trim() || "RM500U-CNV",
      at_port: document.getElementById("p_5g_at").value.trim(),
      ping_target: document.getElementById("p_5g_ping").value.trim() || "223.5.5.5",
      ping_count: Number(document.getElementById("p_5g_pcnt").value || 40),
      iperf_server_ip: document.getElementById("p_5g_iperf").value.trim(),
      http_speed_url: document.getElementById("p_5g_http").value.trim(),
      test_reconnect: document.getElementById("p_5g_reconn").checked,
    };
  }
  if (mod === "pcie_wifi") {
    return {
      sub_mode: document.getElementById("p_pw_mode").value,
      nvme_dir: document.getElementById("p_pw_dir").value.trim() || "/tmp",
      nvme_mb: Number(document.getElementById("p_pw_mb").value || 256),
      wifi_ping_target: document.getElementById("p_pw_wping").value.trim() || "223.5.5.5",
      wifi_iperf_ip: document.getElementById("p_pw_wiperf").value.trim(),
    };
  }
  if (mod === "interference") {
    const items = Array.from(document.querySelectorAll(".intf-chk:checked")).map(c => c.value);
    return {
      items,
      enable_cpu_stress: document.getElementById("p_intf_cpu").checked,
      enable_gpu_stress: document.getElementById("p_intf_gpu").checked,
    };
  }
  return {};
}

async function runSingleBench(mod) {
  const needsProfile = ["gpio", "serial", "can"].includes(mod);
  if (needsProfile && !currentProfile) {
    return alert("GPIO / 串口 / CAN 协议压测依赖主板引脚与端口配置，请先在顶部选择一个机型配置（或导入 .json）！");
  }
  const params = {};
  params[mod] = collectModuleParams(mod);
  try {
    const res = await api("/api/bench/start", {
      method: "POST",
      body: JSON.stringify({
        modules: [mod],
        profile: currentProfile || { model: "Generic-Jetson" },
        preset: currentPreset,
        params,
      }),
    });
    if (!res.ok) alert("启动失败: " + (res.error || ""));
    pollBenchStatus();
  } catch (e) {
    alert("启动失败: " + e.message);
  }
}

async function startSelectedSuite() {
  const mods = Array.from(document.querySelectorAll(".suite-chk:checked")).map(c => c.value);
  if (!mods.length) return alert("请至少勾选一个接口模块！");
  if (mods.some(m => ["gpio", "serial", "can"].includes(m)) && !currentProfile) {
    return alert("勾选了 GPIO/串口/CAN，请先在顶部选择一个型号配置！");
  }
  const params = {};
  mods.forEach(m => { params[m] = collectModuleParams(m); });
  try {
    const res = await api("/api/bench/start", {
      method: "POST",
      body: JSON.stringify({
        modules: mods,
        profile: currentProfile || { model: "Generic-Jetson" },
        preset: currentPreset,
        params,
      }),
    });
    if (!res.ok) alert("启动全套压测失败: " + (res.error || ""));
    pollBenchStatus();
  } catch (e) {
    alert("启动全套压测失败: " + e.message);
  }
}

async function stopBench() {
  try {
    await api("/api/bench/stop", { method: "POST", body: "{}" });
  } catch (e) {
    alert("停止失败: " + e.message);
  }
}

async function clearBenchResults() {
  const res = await api("/api/bench/clear", { method: "POST", body: "{}" });
  if (!res.ok) return alert(res.error || "清空失败");
  await pollBenchStatus();
}

// ==================== 零外部依赖原生 SVG 可视化图表 ====================
function buildSvgLineChart(series) {
  const pts = series?.points || [];
  if (!pts.length) return `<div class="text-muted" style="padding:28px;text-align:center;">暂无曲线采样点</div>`;

  const W = 540, H = 185, pl = 48, pr = 16, pt = 18, pb = 30;
  const cw = W - pl - pr, ch = H - pt - pb;
  const ys = pts.map(p => Number(p.y ?? 0));
  const yMin = Math.min(0, ...ys);
  const yMax = Math.max(...ys, yMin + 1);

  const toCoords = (vals, lo, hi) => vals.map((v, i) => {
    const x = pts.length > 1 ? pl + (cw * i / (pts.length - 1)) : pl + cw / 2;
    const y = pt + ch - ((v - lo) / (hi - lo) * ch);
    return [x.toFixed(1), y.toFixed(1), v];
  });

  const c1 = toCoords(ys, yMin, yMax);
  const poly1 = c1.map(c => `${c[0]},${c[1]}`).join(" ");

  // 可选第二条曲线（y2）
  let poly2Html = "";
  const hasY2 = pts.some(p => p.y2 !== undefined && p.y2 !== null);
  if (hasY2) {
    const y2s = pts.map(p => Number(p.y2 ?? 0));
    const y2Min = Math.min(0, ...y2s);
    const y2Max = Math.max(...y2s, y2Min + 1);
    const c2 = toCoords(y2s, y2Min, y2Max);
    poly2Html = `<polyline fill="none" stroke="#f59e0b" stroke-width="1.8" stroke-dasharray="4 3" points="${c2.map(c => `${c[0]},${c[1]}`).join(" ")}"/>`;
  }

  const gridLines = [0, 0.25, 0.5, 0.75, 1].map(r => {
    const y = (pt + ch * r).toFixed(1);
    const val = (yMax - (yMax - yMin) * r).toFixed(1);
    return `<line x1="${pl}" y1="${y}" x2="${pl + cw}" y2="${y}" stroke="var(--chart-grid)" stroke-dasharray="2 2"/><text x="${pl - 5}" y="${Number(y) + 3}" fill="var(--chart-label)" font-size="9.5" text-anchor="end">${val}</text>`;
  }).join("");

  const dots = c1.map((c, i) =>
    `<circle cx="${c[0]}" cy="${c[1]}" r="3" fill="var(--accent)"><title>${esc(pts[i].x)}: ${c[2]} ${esc(series.y_label || "")}</title></circle>`
  ).join("");

  const xFirst = esc(pts[0].x);
  const xMid = pts.length > 2 ? esc(pts[Math.floor(pts.length / 2)].x) : "";
  const xLast = esc(pts[pts.length - 1].x);

  return `
    <svg viewBox="0 0 ${W} ${H}" style="width:100%;height:auto;display:block;">
      ${gridLines}
      <line x1="${pl}" y1="${pt}" x2="${pl}" y2="${pt + ch}" stroke="var(--chart-axis)"/>
      <line x1="${pl}" y1="${pt + ch}" x2="${pl + cw}" y2="${pt + ch}" stroke="var(--chart-axis)"/>
      <polyline fill="none" stroke="var(--accent)" stroke-width="2.2" points="${poly1}"/>
      ${poly2Html}
      ${dots}
      <text x="${pl}" y="${H - 8}" fill="var(--chart-label)" font-size="10">${xFirst}</text>
      ${xMid ? `<text x="${pl + cw / 2}" y="${H - 8}" fill="var(--chart-label)" font-size="10" text-anchor="middle">${xMid}</text>` : ""}
      <text x="${pl + cw}" y="${H - 8}" fill="var(--chart-label)" font-size="10" text-anchor="end">${xLast}</text>
    </svg>
  `;
}

function buildSvgHistogram(lat) {
  const hist = lat?.histogram || [];
  if (!hist.length) return `<div class="text-muted" style="padding:20px;text-align:center;">该项无延迟分布直方图</div>`;
  const W = 460, H = 128, pl = 10, pr = 10, pt = 14, pb = 22;
  const maxCnt = Math.max(...hist.map(h => h.count), 1);
  const bw = (W - pl - pr) / hist.length;
  const bars = hist.map((b, i) => {
    const bh = Math.max(2, (b.count / maxCnt) * (H - pt - pb));
    const x = (pl + i * bw + 2).toFixed(1);
    const y = (H - pb - bh).toFixed(1);
    return `<rect x="${x}" y="${y}" width="${Math.max(4, bw - 4).toFixed(1)}" height="${bh.toFixed(1)}" rx="2" fill="var(--accent2)"><title>${esc(b.label)} ${esc(lat.unit || "")}: ${b.count} 次</title></rect>`;
  }).join("");
  return `
    <svg viewBox="0 0 ${W} ${H}" style="width:100%;height:auto;display:block;">
      ${bars}
      <text x="${pl}" y="${H - 5}" fill="var(--chart-label)" font-size="9.5">${esc(hist[0].low)} ${esc(lat.unit || "")}</text>
      <text x="${W - pr}" y="${H - 5}" fill="var(--chart-label)" font-size="9.5" text-anchor="end">${esc(hist[hist.length - 1].high)} ${esc(lat.unit || "")}</text>
    </svg>
  `;
}

function renderBenchResult(containerId, res) {
  const el = document.getElementById(containerId);
  if (!el) return;
  if (!res) {
    el.innerHTML = `<div class="card text-muted" style="text-align:center;padding:24px;">点击上方「▶ 运行」按钮启动该接口的协议层深度性能测试</div>`;
    return;
  }

  const grade = res.grade || (res.passed ? "A" : "FAIL");
  const kpiHtml = (res.kpis || []).map(k => `
    <div class="kpi">
      <div class="kpi-label">${esc(k.label)}</div>
      <div class="kpi-val">${esc(k.value)}<span class="kpi-unit">${esc(k.unit || "")}</span></div>
    </div>
  `).join("");

  const errs = res.errors || {};
  const errLamps = Object.entries(errs).map(([k, v]) => {
    const isBad = (typeof v === "number" && v > 0 && k !== "sinr_db");
    return `<span class="err-lamp ${isBad ? "bad" : "ok"}">${isBad ? "🔴" : "🟢"} ${esc(k)}: ${esc(v)}</span>`;
  }).join("");

  const lat = res.latency || {};
  const u = lat.unit || "ms";
  const latHtml = lat.count > 0 ? `
    <div class="lat-pills">
      <div class="lat-pill"><span>Min</span><b>${lat.min} ${esc(u)}</b></div>
      <div class="lat-pill"><span>P50 中位</span><b>${lat.p50} ${esc(u)}</b></div>
      <div class="lat-pill"><span>P99 尾延迟</span><b>${lat.p99} ${esc(u)}</b></div>
      <div class="lat-pill"><span>Jitter 抖动</span><b>${lat.jitter} ${esc(u)}</b></div>
    </div>
    ${buildSvgHistogram(lat)}
  ` : `<div class="text-muted" style="padding:26px;text-align:center;">本次测试未产出延迟样本</div>`;

  const cols = res.matrix?.columns || [];
  const rows = res.matrix?.rows || [];
  const tblHtml = cols.length ? `
    <div class="card">
      <div class="card-title"><span>📋 协议阶梯与分组实测明细表</span></div>
      <div style="overflow-x:auto;">
        <table>
          <thead><tr>${cols.map(c => `<th>${esc(c)}</th>`).join("")}</tr></thead>
          <tbody>${rows.map(r => `<tr>${r.map(cell => {
            const txt = String(cell ?? "");
            const cls = txt === "PASS" ? "text-pass" : (txt === "FAIL" ? "text-fail" : (txt === "WARN" ? "text-warn" : ""));
            return `<td class="mono ${cls}">${esc(txt)}</td>`;
          }).join("")}</tr>`).join("")}</tbody>
        </table>
      </div>
    </div>
  ` : "";

  const diags = (res.diagnostics || []).map(d => `<li>${esc(d)}</li>`).join("");

  el.innerHTML = `
    <div class="card">
      <div class="card-title">
        <div class="row">
          <span class="grade-pill grade-${esc(grade)}">等级 ${esc(grade)}</span>
          <b>${esc(res.summary || "")}</b>
        </div>
        <span class="text-muted" style="font-size:11.5px;">耗时 ${esc(res.duration_s || 0)}s · ${esc(res.finished_at || "")}</span>
      </div>
      <div class="grid-4" style="margin-bottom:10px;">${kpiHtml}</div>
      <div class="err-strip">
        <b style="font-size:12px;color:var(--text-secondary);margin-right:4px;">协议层错误红灯监控：</b>
        ${errLamps || `<span class="err-lamp ok">🟢 无异常计数</span>`}
      </div>
      <div class="grid-2">
        <div class="chart-box">
          <div class="chart-head">
            <span>📈 ${esc(res.series?.title || "性能趋势曲线")}</span>
            <span class="text-muted" style="font-size:11px;">蓝线: ${esc(res.series?.y_label || "")}${res.series?.y2_label ? " · 橙虚线: " + esc(res.series.y2_label) : ""}</span>
          </div>
          ${buildSvgLineChart(res.series)}
        </div>
        <div class="chart-box">
          <div class="chart-head">
            <span>⏱️ 延迟分布直方图 (样本=${lat.count || 0})</span>
            <span class="text-muted" style="font-size:11px;">Avg=${lat.avg ?? "-"} / Max=${lat.max ?? "-"} ${esc(u)}</span>
          </div>
          ${latHtml}
        </div>
      </div>
      ${diags ? `<div class="mt-12"><b style="color:var(--accent);font-size:12.5px;">🩺 硬件与协议层诊断结论：</b><ul class="diag-list">${diags}</ul></div>` : ""}
    </div>
    ${tblHtml}
  `;
}

// ==================== 轮询状态、总览矩阵与 jtop 遥测 ====================
async function pollBenchStatus() {
  try {
    const st = await api("/api/bench/status");
    lastBenchStatus = st;
    const badge = document.getElementById("runnerStatusBadge");
    const pbar = document.getElementById("globalProgressBar");
    const ptxt = document.getElementById("ovProgressText");
    if (st.running) {
      badge.className = "badge badge-run";
      badge.textContent = `压测中 ${st.progress_pct}%`;
    } else {
      badge.className = "badge";
      badge.textContent = st.progress_text || "待机";
    }
    if (pbar) pbar.style.width = `${st.progress_pct || 0}%`;
    if (ptxt) ptxt.textContent = st.progress_text || "待机";
    document.getElementById("btnStartSuite").disabled = Boolean(st.running);

    const results = st.results || {};
    let passCnt = 0, totalDone = 0;
    const ovRows = [];
    MODULE_ORDER.forEach(mod => {
      const r = results[mod];
      const navB = document.getElementById("nav-badge-" + mod);
      if (r) {
        totalDone++;
        if (r.passed) passCnt++;
        if (navB) {
          navB.className = "badge " + (r.passed ? "badge-pass" : "badge-fail");
          navB.textContent = r.grade || (r.passed ? "A" : "FAIL");
        }
      } else if (st.running && st.active_module === mod) {
        if (navB) { navB.className = "badge badge-run"; navB.textContent = "测中"; }
      } else if (navB) {
        navB.className = "badge";
        navB.textContent = "-";
      }
      renderBenchResult("result-" + mod, r);
      ovRows.push(`
        <tr>
          <td><b>${esc(MODULE_LABELS[mod])}</b></td>
          <td>${r ? `<span class="grade-pill grade-${esc(r.grade || "B")}" style="font-size:11px;padding:1px 7px;">${esc(r.grade || "-")}</span>` : `<span class="text-muted">未测</span>`}</td>
          <td class="mono" style="font-size:11.5px;">${r ? esc(r.summary) : "-"}</td>
          <td>${r ? `${r.duration_s}s` : "-"}</td>
          <td><button class="btn-sm" data-mod="${esc(mod)}" onclick="switchTab(this.dataset.mod)">查看/单测</button></td>
        </tr>
      `);
    });
    document.getElementById("overviewResultsBody").innerHTML = ovRows.join("");
    const ovB = document.getElementById("nav-badge-overview");
    if (ovB) ovB.textContent = totalDone ? `${passCnt}/${totalDone}` : "-";

    // 渲染 jtop 叠加曲线
    const jtrace = st.jtop_trace || [];
    if (jtrace.length >= 2) {
      const jSeries = {
        title: "压测期间温度 & 功耗曲线",
        y_label: "温度(°C)",
        y2_label: "功耗(W)",
        points: jtrace.map(p => ({ x: `${p.t}s`, y: p.temp || 0, y2: p.power || 0 })),
      };
      document.getElementById("ovJtopChartBox").innerHTML = buildSvgLineChart(jSeries);
    }
  } catch (e) {
    console.error("pollBenchStatus:", e);
  }
}

async function pollJtopLive() {
  try {
    const m = await api("/api/jtop");
    document.getElementById("ovCpuGpu").textContent = `CPU ${m.cpu_avg_pct ?? "-"}% / GPU ${m.gpu_pct ?? "-"}%`;
    document.getElementById("ovTempPower").textContent = `${m.max_temp_c ?? "-"}°C / ${m.total_power_w ?? "-"}W`;
  } catch (e) {}
}

async function pollLogs() {
  try {
    const data = await api("/api/logs?after=" + logAfterSeq);
    const items = data.items || [];
    if (!items.length) return;
    logAfterSeq = data.last_seq || logAfterSeq;
    const body = document.getElementById("logBody");
    const frag = document.createDocumentFragment();
    items.forEach(it => {
      const div = document.createElement("div");
      const cls = it.level === "PASS" ? "text-pass" : (it.level === "FAIL" ? "text-fail" : (it.level === "WARN" ? "text-warn" : ""));
      div.className = "log-line " + cls;
      div.textContent = `[${it.ts}] [${it.level}] [${it.module}] ${it.message}`;
      frag.appendChild(div);
      logTotalLines++;
    });
    body.appendChild(frag);
    document.getElementById("logCount").textContent = `(${logTotalLines} 条)`;
    if (document.getElementById("logAutoScroll").checked) {
      body.scrollTop = body.scrollHeight;
    }
  } catch (e) {}
}

async function clearLogs() {
  await api("/api/logs/clear", { method: "POST", body: "{}" });
  document.getElementById("logBody").innerHTML = "";
  logTotalLines = 0;
  document.getElementById("logCount").textContent = "(0 条)";
}

// ==================== 性能基线对比 & DVT 报告 ====================
async function promptSaveBaseline() {
  const results = lastBenchStatus?.results || {};
  if (!Object.keys(results).length) return alert("当前还没有已完成的测试结果，请先跑至少一项协议测试！");
  const defName = `${currentProfile?.model || "Jetson"}_基线_${new Date().toISOString().slice(0, 10)}`;
  const name = prompt("请输入该性能基线名称（如 N210-A1.0_黄金样机）：", defName);
  if (!name || !name.trim()) return;
  const note = prompt("备注说明（可选）：", "") || "";
  try {
    const res = await api("/api/baselines/save", {
      method: "POST",
      body: JSON.stringify({ name: name.trim(), model: currentProfile?.model || "Unknown", note }),
    });
    if (res.ok) {
      alert(`✅ 已保存性能基线 [${res.baseline.name}]！`);
      refreshBaselinesAndReports();
    } else alert("保存失败: " + (res.error || ""));
  } catch (e) {
    alert("保存基线失败: " + e.message);
  }
}

async function refreshBaselinesAndReports() {
  try {
    const [bRes, rRes] = await Promise.all([api("/api/baselines"), api("/api/reports")]);
    const blist = bRes.baselines || [];
    const bsel = document.getElementById("baselineSelect");
    bsel.innerHTML = blist.length
      ? blist.map(b => `<option value="${esc(b.id)}">${esc(b.name)} [${esc(b.model)} · ${esc(b.created_at)}]</option>`).join("")
      : `<option value="">-- 暂无已保存基线 --</option>`;

    const rlist = rRes.files || [];
    document.getElementById("reportsTableBody").innerHTML = rlist.length ? rlist.map(f => `
      <tr>
        <td class="mono">${esc(f.name)}</td>
        <td>${(f.size / 1024).toFixed(1)} KB</td>
        <td class="row">
          <button class="btn-sm" data-fn="${esc(f.name)}" onclick="previewReportFile(this.dataset.fn)">👁 预览</button>
          <a href="/api/reports/file/${encodeURIComponent(f.name)}?download=1" style="text-decoration:none;"><button class="btn-primary btn-sm" type="button">⬇ 下载</button></a>
          <button class="btn-danger btn-sm" data-fn="${esc(f.name)}" onclick="deleteReportFile(this.dataset.fn)">🗑</button>
        </td>
      </tr>
    `).join("") : `<tr><td colspan="3" class="text-muted">暂无 DVT 报告，完成测试后点击「📄 生成 DVT 报告」</td></tr>`;
  } catch (e) {
    console.error("refreshBaselinesAndReports:", e);
  }
}

async function runBaselineCompare() {
  const bid = document.getElementById("baselineSelect").value;
  if (!bid) return alert("请先选择一份已保存的基线！");
  const box = document.getElementById("baselineCompareBox");
  try {
    const res = await api("/api/baselines/compare", {
      method: "POST",
      body: JSON.stringify({ baseline_id: bid }),
    });
    if (!res.ok) return alert(res.error || "对比失败");
    const rows = res.rows || [];
    if (!rows.length) {
      box.innerHTML = `<div class="text-warn">当前已测模块与所选基线没有重合模块，请先运行对应模块的测试。</div>`;
      return;
    }
    const sm = res.summary || {};
    const statusMap = { improved: ["text-pass", "▲ 提升"], same: ["text-muted", "≈ 持平"], degraded: ["text-warn", "▼ 轻微劣化"], degraded_severe: ["text-fail", "🚨 明显劣化"] };
    box.innerHTML = `
      <div class="row" style="margin-bottom:8px;">
        <span class="badge badge-pass">提升: ${sm.improved}</span>
        <span class="badge">持平: ${sm.same}</span>
        <span class="badge badge-fail">劣化: ${sm.degraded}</span>
      </div>
      <table>
        <thead><tr><th>模块</th><th>核心指标</th><th>基线值</th><th>本次实测</th><th>变化幅度</th><th>评估</th></tr></thead>
        <tbody>${rows.map(r => {
          const [cls, lbl] = statusMap[r.status] || ["", r.status];
          return `<tr><td>${esc(r.module_title)}</td><td>${esc(r.metric)}</td><td class="mono">${r.base_val} ${esc(r.unit)}</td><td class="mono"><b>${r.curr_val} ${esc(r.unit)}</b></td><td class="mono ${cls}">${r.pct > 0 ? "+" : ""}${r.pct}%</td><td class="${cls}"><b>${lbl}</b></td></tr>`;
        }).join("")}</tbody>
      </table>
    `;
  } catch (e) {
    alert("对比失败: " + e.message);
  }
}

async function deleteSelectedBaseline() {
  const bid = document.getElementById("baselineSelect").value;
  if (!bid) return alert("请先选择要删除的基线！");
  if (!confirm(`确定删除性能基线 ${bid} 吗？`)) return;
  await api("/api/baselines/delete", { method: "POST", body: JSON.stringify({ id: bid }) });
  refreshBaselinesAndReports();
}

async function generateDvtReportNow() {
  const results = lastBenchStatus?.results || {};
  if (!Object.keys(results).length) return alert("当前暂无测试结果，请先运行至少一项协议测试！");
  const bid = document.getElementById("baselineSelect")?.value || "";
  try {
    const res = await api("/api/reports/generate", {
      method: "POST",
      body: JSON.stringify({ model: currentProfile?.model || "Generic-Jetson", baseline_id: bid }),
    });
    if (res.ok) {
      alert(`✅ DVT 研发性能报告已生成！\n• 可视化网页报告: ${res.html}\n• Excel 数据表: ${res.csv}\n• 结构化数据: ${res.json}`);
      switchTab("reports");
      refreshBaselinesAndReports();
    } else alert("生成报告失败: " + (res.error || ""));
  } catch (e) {
    alert("生成报告失败: " + e.message);
  }
}

function previewReportFile(fname) {
  _setModalWide(true);
  document.getElementById("modalTitle").textContent = `👁 报告预览: ${fname}`;
  const url = "/api/reports/file/" + encodeURIComponent(fname);
  if (fname.endsWith(".html")) {
    document.getElementById("modalBody").innerHTML = `<iframe src="${url}" style="width:100%;height:70vh;border:1px solid var(--border-strong);border-radius:6px;background:var(--panel);"></iframe>`;
  } else {
    document.getElementById("modalBody").innerHTML = `<div class="text-muted">加载中...</div>`;
    fetch(url).then(r => r.text()).then(txt => {
      document.getElementById("modalBody").innerHTML = `<pre class="mono" style="white-space:pre-wrap;font-size:11.5px;">${esc(txt.slice(0, 60000))}</pre>`;
    });
  }
  document.getElementById("modalBackdrop").classList.add("open");
}

async function deleteReportFile(fname) {
  if (!confirm(`确定删除报告 ${fname} 吗？`)) return;
  await api("/api/reports/delete", { method: "POST", body: JSON.stringify({ name: fname }) });
  refreshBaselinesAndReports();
}

// ==================== 拓扑、dmesg 与离线工具链 ====================
async function refreshDiagTab() {
  refreshHardwareDiscover();
  try {
    const topo = await api("/api/topology");
    const pci = topo.pci || [];
    document.getElementById("diagPciBody").innerHTML = pci.length ? pci.map(d => `
      <tr>
        <td class="mono">${esc(d.bdf)}</td>
        <td><b>${esc(d.category || "")}</b> ${esc(d.name || "")}</td>
        <td class="mono">${esc(d.driver || "-")}</td>
        <td class="mono">${esc(d.link_status || "-")}</td>
      </tr>
    `).join("") : `<tr><td colspan="4" class="text-muted">未采集到 PCIe 设备</td></tr>`;

    const usb = topo.usb || [];
    document.getElementById("diagUsbBody").innerHTML = usb.length ? usb.map(u => `
      <tr>
        <td class="mono">${esc(u.port || "-")}</td>
        <td><span class="mono">${esc(u.vid_pid || "")}</span> ${esc(u.product || "")}</td>
        <td class="mono">${esc(u.speed_label || u.speed || "-")}</td>
        <td class="mono">${esc(u.driver || "-")}</td>
      </tr>
    `).join("") : `<tr><td colspan="4" class="text-muted">未采集到外接 USB 设备</td></tr>`;
  } catch (e) {}
  refreshDmesgOnly();
}

async function refreshDmesgOnly() {
  try {
    const kw = document.getElementById("dmesgFilterKw")?.value || "";
    const d = await api(`/api/dmesg?level=important&q=${encodeURIComponent(kw)}&limit=150`);
    const lines = (d.items || []).map(x => `[${x.severity || x.level || "INFO"}] ${x.raw || x.message || ""}`);
    document.getElementById("diagDmesgBox").textContent = lines.length ? lines.join("\n") : "暂无关键内核错误日志";
  } catch (e) {}
}

async function clearDmesgOnly() {
  await api("/api/dmesg/clear", { method: "POST", body: "{}" });
  refreshDmesgOnly();
}

async function installOfflinePackagesNow() {
  if (!confirm("将离线安装内置 offline_packages/ 中的协议压测依赖包（iperf3/can-utils/ethtool/gpiod/i2c-tools/spidev 等），是否继续？")) return;
  try {
    const res = await api("/api/offline/install", { method: "POST", body: "{}" });
    alert(res.ok ? `✅ 离线安装完成（${res.bundle} 共 ${res.count} 包）` : `安装存在提示: ${res.error || res.output}`);
    refreshHardwareDiscover();
  } catch (e) {
    alert("安装失败: " + e.message);
  }
}

async function compileNativeProbeNow() {
  try {
    const res = await api("/api/bench/compile_probe", { method: "POST", body: "{}" });
    alert(res.ok ? `✅ 高精度原生 C 探针已编译就绪：\n${res.path}` : `提示: ${res.error}`);
  } catch (e) {
    alert("编译失败: " + e.message);
  }
}

// ==================== 初始化启动 ====================
async function init() {
  updateThemeToggleButton();
  document.querySelectorAll("#sidebarNav .nav-item").forEach(el => {
    el.addEventListener("click", () => switchTab(el.dataset.tab));
  });

  await Promise.allSettled([
    api("/api/health").then(h => {
      document.getElementById("verBadge").textContent = "v" + (h.version || "1.0.0");
      document.getElementById("footerAppVer").textContent = "v" + (h.version || "1.0.0");
      const rb = document.getElementById("rootBadge");
      rb.className = "badge " + (h.is_root ? "badge-pass" : "badge-warn");
      rb.textContent = h.is_root ? "Root 就绪" : "非 Root (部分硬件受限)";
      if (h.deb) {
        document.getElementById("footerDebVer").textContent = h.deb.installed ? `${h.deb.version} (${h.deb.status})` : `${h.deb.version} (${h.deb.status})`;
      }
    }),
    api("/api/sysinfo").then(s => {
      document.getElementById("ovBoardInfo").textContent = `${s.board_model || s.hostname || "Linux"} · ${s.l4t_version || s.os_pretty || ""}`;
    }),
    loadProfileList(""),
    refreshHardwareDiscover(),
    pollBenchStatus(),
    pollJtopLive(),
    pollLogs(),
  ]);

  setInterval(pollBenchStatus, 1000);
  setInterval(pollJtopLive, 2000);
  setInterval(pollLogs, 900);
}

window.addEventListener("DOMContentLoaded", init);
