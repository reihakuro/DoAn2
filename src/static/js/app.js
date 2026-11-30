/**
 * ==============================================================================
 * AMR CLIENT CONTROLLER — MINIMAL ARCHITECTURAL EDITION (LIGHT & DARK)
 * ==============================================================================
 */

let jogTimer = null;
let isEstop = false;
let mmPerPulse = 10.21;

// -----------------------------------------------------------------------------
// 1. CHUYỂN ĐỔI SÁNG / TỐI (LIGHT / DARK THEME)
// -----------------------------------------------------------------------------
function syncThemeButton() {
  const theme = document.documentElement.getAttribute("data-theme") || "light";
  const moon = document.getElementById("icon-moon");
  const sun = document.getElementById("icon-sun");
  if (!moon || !sun) return;
  moon.classList.toggle("hidden", theme === "dark");
  sun.classList.toggle("hidden", theme !== "dark");
}

function toggleTheme() {
  const current = document.documentElement.getAttribute("data-theme") || "light";
  const next = current === "dark" ? "light" : "dark";
  document.documentElement.setAttribute("data-theme", next);
  try {
    localStorage.setItem("amr_theme", next);
  } catch (_) {}
  syncThemeButton();
}

// -----------------------------------------------------------------------------
// 2. GIAO TIẾP API FLASK
// -----------------------------------------------------------------------------
async function postJson(url, body = {}) {
  try {
    const res = await fetch(url, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(body),
    });
    const data = await res.json();
    if (data.message) {
      appendLog(data.message, data.ok ? "info" : "warn");
    }
    return data;
  } catch (err) {
    appendLog("Mất kết nối máy chủ: " + err.message, "error");
  }
}

function dispatchStation(st) {
  postJson("/api/dispatch", { station: st });
}

function toggleEstop() {
  triggerEstop(!isEstop);
}

function triggerEstop(active) {
  postJson("/api/estop", { active: active });
}

function clearFaults() {
  postJson("/api/clear_faults", {});
}

function confirmDock() {
  postJson("/api/confirm_dock", {});
}

function safeShutdown() {
  if (confirm("Tắt Raspberry Pi 4 an toàn ngay bây giờ?")) {
    postJson("/api/shutdown", {});
  }
}

// -----------------------------------------------------------------------------
// 3. ĐIỀU KHIỂN THỦ CÔNG (CHUỘT / CẢM ỨNG / PHÍM W A S D + SPACE)
// -----------------------------------------------------------------------------
function startJog(left, right) {
  stopJog();
  const send = () => {
    fetch("/api/manual", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ left: left, right: right, duration: 0.45 }),
    })
      .then((res) => res.json())
      .then((data) => {
        if (data && !data.ok && data.message) appendLog(data.message, "warn");
      })
      .catch(() => {});
  };
  send();
  jogTimer = setInterval(send, 220);
}

function stopJog() {
  if (jogTimer) {
    clearInterval(jogTimer);
    jogTimer = null;
  }
  fetch("/api/manual", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ left: 0, right: 0, duration: 0.1 }),
  }).catch(() => {});
}

window.addEventListener("keydown", (e) => {
  if (e.repeat) return;
  const key = e.key.toLowerCase();
  if (key === "w" || key === "arrowup") {
    startJog(48, 48);
    document.getElementById("jog-fwd")?.classList.add("pressed");
  } else if (key === "s" || key === "arrowdown") {
    startJog(-45, -45);
    document.getElementById("jog-rev")?.classList.add("pressed");
  } else if (key === "a" || key === "arrowleft") {
    startJog(-42, 42);
    document.getElementById("jog-left")?.classList.add("pressed");
  } else if (key === "d" || key === "arrowright") {
    startJog(42, -42);
    document.getElementById("jog-right")?.classList.add("pressed");
  } else if (key === " ") {
    e.preventDefault();
    stopJog();
  }
});

window.addEventListener("keyup", (e) => {
  const key = e.key.toLowerCase();
  if (["w", "s", "a", "d", "arrowup", "arrowdown", "arrowleft", "arrowright"].includes(key)) {
    stopJog();
    document.querySelectorAll(".dpad-btn").forEach((btn) => btn.classList.remove("pressed"));
  }
});

// -----------------------------------------------------------------------------
// 4. NHẬT KÝ HOẠT ĐỘNG
// -----------------------------------------------------------------------------
function appendLog(msg, level = "info") {
  const box = document.getElementById("log-box");
  if (!box) return;
  const timeStr = new Date().toLocaleTimeString("vi-VN", { hour12: false });
  const line = document.createElement("div");
  if (level === "error") line.className = "log-err";
  else if (level === "warn") line.className = "log-warn";
  line.textContent = `${timeStr}  ${msg}`;
  box.appendChild(line);
  while (box.children.length > 40) {
    box.removeChild(box.firstChild);
  }
  box.scrollTop = box.scrollHeight;
}

function clearLogs() {
  const box = document.getElementById("log-box");
  if (box) box.innerHTML = "";
}

// -----------------------------------------------------------------------------
// 5. CẬP NHẬT GIAO DIỆN THỜI GIAN THỰC (SSE 4 Hz)
// -----------------------------------------------------------------------------
function updateSonarItem(id, val, warnMm, stopMm) {
  const valEl = document.getElementById(`us-${id}-val`);
  const barEl = document.getElementById(`us-${id}-bar`);
  const cardEl = document.getElementById(`card-us-${id}`);
  if (!valEl || !barEl || !cardEl) return;

  const base = id === "m" ? "sonar-item is-center" : "sonar-item";

  if (!val || val <= 0) {
    valEl.textContent = "-- mm";
    barEl.style.width = "0%";
    cardEl.className = `${base} is-empty`;
    return;
  }

  const isFar = val >= 65535;
  valEl.textContent = isFar ? "> 4.0 m" : `${val} mm`;
  const pct = isFar ? 100 : Math.max(5, Math.min(100, Math.round((val / 2000.0) * 100)));
  barEl.style.width = `${pct}%`;

  if (!isFar && val <= stopMm) {
    cardEl.className = `${base} is-danger`;
  } else if (!isFar && val <= warnMm) {
    cardEl.className = `${base} is-warn`;
  } else {
    cardEl.className = base;
  }
}

function applySnapshot(s) {
  // 1. Kết nối & IP
  const connDot = document.getElementById("conn-dot");
  if (connDot) connDot.className = "dot";
  document.getElementById("badge-ip").textContent = s.ip;

  const u = s.uart;
  const uartDot = document.getElementById("badge-uart-dot");
  if (u.connected) {
    uartDot.className = "dot";
    document.getElementById("badge-uart").textContent = `STM32 · ${u.port}`;
  } else {
    uartDot.className = "dot is-off";
    document.getElementById("badge-uart").textContent = "Mất kết nối STM32";
  }

  // 2. Pin 4S
  const t = s.telemetry;
  const pillBat = document.getElementById("pill-bat");
  const batEl = document.getElementById("badge-bat");
  const batBar = document.getElementById("bat-bar");
  document.getElementById("t-source").textContent = `Nguồn ${(t.source || "none").toUpperCase()}`;

  if (t.bat_mv > 0) {
    batEl.textContent = `${t.bat_v.toFixed(2)} V · ${t.bat_pct}%`;
    batBar.style.width = `${Math.min(100, Math.max(6, t.bat_pct))}%`;
    pillBat.className =
      "status-chip bat-chip num" +
      (t.bat_pct <= 20 ? " is-danger" : t.bat_pct <= 40 ? " is-warn" : "");

    const cellV = (t.bat_v / 4.0).toFixed(2);
    document.getElementById("t-bat").textContent = `${t.bat_v.toFixed(2)} V`;
    document.getElementById("t-cell").textContent = `${cellV} V/cell · ${t.bat_pct}%`;
  } else {
    batEl.textContent = "--.- V";
    batBar.style.width = "0%";
    pillBat.className = "status-chip bat-chip num";
  }

  // 3. Siêu âm 3 hướng
  const stopMm = s.limits?.obstacle_stop_mm ?? 300;
  const clearMm = s.limits?.obstacle_clear_mm ?? 350;
  if (s.limits?.mm_per_pulse) mmPerPulse = s.limits.mm_per_pulse;

  updateSonarItem("l", t.sonar_mm[0], clearMm, stopMm);
  updateSonarItem("m", t.sonar_mm[1], clearMm, stopMm);
  updateSonarItem("r", t.sonar_mm[2], clearMm, stopMm);

  // 4. Động cơ & Encoder
  document.getElementById("t-pwm").textContent = `${u.cmd[0]} / ${u.cmd[1]}`;
  document.getElementById("t-spd").textContent = `${t.speed_pps[0]} / ${t.speed_pps[1]} pps`;
  const avgPps = 0.5 * (Math.abs(t.speed_pps[0]) + Math.abs(t.speed_pps[1]));
  document.getElementById("t-spd-mm").textContent = `~${Math.round(avgPps * mmPerPulse)} mm/s`;

  const avgTicks = 0.5 * (Math.abs(t.enc_total[0]) + Math.abs(t.enc_total[1]));
  const distM = (avgTicks * mmPerPulse / 1000.0).toFixed(2);
  document.getElementById("t-dist").textContent = `${distM} m`;
  document.getElementById("t-enc").textContent = `${t.enc_total[0]} / ${t.enc_total[1]} xung`;

  // 5. Thị giác Camera & ArUco
  const v = s.vision;
  document.getElementById("v-fps").textContent = `${v.fps.toFixed(1)} FPS · ${v.resolution[0]}×${v.resolution[1]}`;
  document.getElementById("v-visible").textContent =
    v.visible_ids.length > 0 ? v.visible_ids.map((id) => `ID ${id}`).join(", ") : "Chưa thấy";

  const targetBadge = document.getElementById("vis-target-badge");
  const devBar = document.getElementById("dev-bar");

  if (v.target) {
    targetBadge.classList.remove("hidden");
    document.getElementById("v-target").textContent = `Trạm ${v.target.marker_id + 1} (ID ${v.target.marker_id})`;
    document.getElementById("v-dist").textContent = `~${Math.round(v.target.dist_est_mm)} mm`;
    document.getElementById("v-width").textContent = `${Math.round(v.target.width_px)} px`;
    document.getElementById("v-enorm").textContent = (v.target.e_norm >= 0 ? "+" : "") + v.target.e_norm.toFixed(3);

    const normPct = Math.max(0, Math.min(100, (v.target.e_norm + 1.0) * 50));
    if (v.target.e_norm >= 0) {
      devBar.style.marginLeft = "50%";
      devBar.style.width = `${Math.min(50, normPct - 50)}%`;
    } else {
      devBar.style.marginLeft = `${normPct}%`;
      devBar.style.width = `${50 - normPct}%`;
    }
  } else {
    targetBadge.classList.add("hidden");
    document.getElementById("v-dist").textContent = "-- mm";
    document.getElementById("v-width").textContent = "-- px";
    document.getElementById("v-enorm").textContent = "0.000";
    devBar.style.marginLeft = "50%";
    devBar.style.width = "0%";
  }

  // 6. Máy trạng thái (FSM)
  const f = s.fsm;
  const fsmBadge = document.getElementById("fsm-state");
  fsmBadge.textContent = `${f.state} · ${f.state_elapsed_s.toFixed(0)}s`;
  document.getElementById("fsm-note").textContent = f.note;
  document.getElementById("t-pd-u").textContent = (f.pd_u >= 0 ? "+" : "") + f.pd_u.toFixed(3);

  isEstop = f.state === "EMERGENCY_STOP";
  const estopBtn = document.getElementById("btn-header-estop");
  const estopLabel = document.getElementById("estop-label");
  if (isEstop) {
    if (estopLabel) estopLabel.textContent = "Mở khóa E-Stop";
    estopBtn.className = "action-btn estop-btn is-active";
  } else {
    if (estopLabel) estopLabel.textContent = "Dừng khẩn cấp";
    estopBtn.className = "action-btn estop-btn";
  }

  const stateClassMap = {
    IDLE: "state-pill num",
    SEARCH: "state-pill num state-search",
    ALIGN: "state-pill num state-align",
    OBSTACLE: "state-pill num state-obstacle",
    NAVIGATE: "state-pill num state-nav",
    APPROACH_DOCKING: "state-pill num state-nav",
    DOCKING: "state-pill num state-dock",
    EMERGENCY_STOP: "state-pill num state-danger",
    ERROR: "state-pill num state-danger",
  };
  fsmBadge.className = stateClassMap[f.state] || "state-pill num";

  document.getElementById("btn-confirm-dock").classList.toggle("hidden", f.state !== "DOCKING");

  const alarmBox = document.getElementById("alarm-box");
  if (f.alarm) {
    alarmBox.classList.remove("hidden");
    document.getElementById("alarm-text").textContent = f.alarm;
  } else {
    alarmBox.classList.add("hidden");
  }

  const faultBox = document.getElementById("fault-box");
  if (t.flag_names && t.flag_names.length > 0) {
    faultBox.classList.remove("hidden");
    document.getElementById("fault-list").textContent = t.flag_names.join(", ");
  } else {
    faultBox.classList.add("hidden");
  }

  [1, 2, 3].forEach((st) => {
    const btn = document.getElementById(`btn-st-${st}`);
    if (btn) btn.classList.toggle("active", f.target_station === st);
  });

  if (s.events && s.events.length > 0) {
    s.events.forEach((ev) => appendLog("STM32: " + ev));
  }
}

// -----------------------------------------------------------------------------
// 6. LUỒNG SERVER-SENT EVENTS (SSE)
// -----------------------------------------------------------------------------
function connectSSE() {
  const connDot = document.getElementById("conn-dot");
  const es = new EventSource("/api/stream");

  es.onopen = () => {
    if (connDot) connDot.className = "dot";
  };

  es.onmessage = (e) => {
    try {
      applySnapshot(JSON.parse(e.data));
    } catch (_) {}
  };

  es.onerror = () => {
    if (connDot) connDot.className = "dot is-off";
    es.close();
    setTimeout(connectSSE, 2000);
  };
}

document.addEventListener("DOMContentLoaded", () => {
  syncThemeButton();
  appendLog("Giao diện điều hành sẵn sàng.");
  connectSSE();
});
