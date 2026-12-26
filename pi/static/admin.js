const READ_ONLY = document.body.dataset.readOnly === "true";
// Admin console logic (issue #60, Phase 2).
// Health/settings surface: status polling, node rows/cards,
// settings modal, assign modal, export modal. No graph cards.

let unit = localStorage.getItem("homeclimate-unit") || "F";
let nodeView = localStorage.getItem("homeclimate-nodeview") || "rows";
let lastStatus = null;
let lastPlants = null;
let modalSensor = null;
let modalChart = null;
let modalRows = null;
let modalMetric = null;
let modalHours = 24;
let modalGraphRequest = 0;
let assignMac = null;
const pendingUpdates = new Set();
const otaPollers = {};
const OTA_FRESH_MS = 10 * 60 * 1000;
const STALE_MS = 15 * 60 * 1000;
const STATUS_INTERVAL_MS = 5.1 * 60 * 1000;
let statusTimer = null;
let visibleGraphSensors = [];

// Admin graph endpoints (#68, Module 3E). Availability is keyed
// by stable slug; history keeps its existing node_id route.
const graphOptions = {
  includeBattery: true,
  availabilityUrl: (sensor) =>
    `/api/history/metrics?location=${encodeURIComponent(sensor.slug)}`,
  historyUrl: (sensor, hours) =>
    `/api/history?node_id=${encodeURIComponent(sensor.node_id)}&hours=${hours}`,
};

const unitLabel = () => (unit === "F" ? "°F" : "°C");
const convertTemp = (c) =>
  c === null ? null : unit === "F" ? (c * 9) / 5 + 32 : c;
const toDisplay = (c) => (c === null ? "—" : convertTemp(c).toFixed(1));
const fmtTime = (ts) =>
  new Date(ts).toLocaleTimeString([], { hour: "numeric", minute: "2-digit" });
const isStale = (s) => {
  const ts = isLaCrosse(s) ? lacrossePrimaryTs(s) : s.ts;
  return !ts || Date.now() - new Date(ts).getTime() > STALE_MS;
};

function fmtAge(ts) {
  if (!ts) return "never";
  const sec = (Date.now() - new Date(ts).getTime()) / 1000;
  if (sec < 90) return "just now";
  const m = Math.round(sec / 60);
  if (m < 60) return m + (m === 1 ? " min ago" : " mins ago");
  const h = Math.floor(m / 60);
  if (h < 24) return h + (h === 1 ? " hr ago" : " hrs ago");
  return "> 1 day ago";
}

function dewPointC(tc, rh) {
  if (tc === null || rh === null || rh <= 0) return null;
  const a = 17.271,
    b = 237.7;
  const gamma = (a * tc) / (b + tc) + Math.log(rh / 100);
  return (b * gamma) / (a - gamma);
}

// Reasons arrive in Celsius; convert absolutes and differences
// differently in °F mode (same logic as the view page).
function convertReason(reason) {
  if (unit === "C") return reason;
  return reason.replace(/(-?\d+(?:\.\d+)?)C/g, (match, num, offset, str) => {
    const value = parseFloat(num);
    const after = str.slice(offset + match.length);
    const before = str.slice(0, offset);
    const isDiff =
      /^( cooler| warmer)/.test(after) || /(margin|hold|open) $/.test(before);
    const f = isDiff ? (value * 9) / 5 : (value * 9) / 5 + 32;
    return f.toFixed(1) + "F";
  });
}

function compareVersions(a, b) {
  const pa = (a || "").split(".").map(Number);
  const pb = (b || "").split(".").map(Number);
  const n = Math.max(pa.length, pb.length);
  for (let i = 0; i < n; i++) {
    const x = pa[i] || 0;
    const y = pb[i] || 0;
    if (x !== y) return x > y ? 1 : -1;
  }
  return 0;
}

function freshStatus(nodeId, statuses) {
  const st = (statuses || []).find((x) => x.node_id === nodeId);
  if (!st) return null;
  if (Date.now() - new Date(st.ts).getTime() > OTA_FRESH_MS) return null;
  return st;
}

function freshOtaStatus(nodeId, statuses) {
  const st = freshStatus(nodeId, statuses);
  return st && st.status === "ota_ready" && st.ip ? st : null;
}

const isEcobee = (s) =>
  (s.sensor_type || "").startsWith("ecobee") ||
  (s.node_id || "").startsWith("ecobee-");
const isEcobeeRemote = (s) => s.sensor_type === "ecobee remote";
const batteryText = (s) =>
  s.battery_percent == null ? null : `Battery ${s.battery_percent.toFixed(0)}%`;

function batteryRow(s) {
  return s.battery_percent == null
    ? ""
    : `<div class="row"><span class="label">Battery</span>
          <span class="val">${s.battery_percent.toFixed(0)} %</span></div>`;
}

function humidityRow(s) {
  // Ecobee remotes have no humidity sensor; a permanent dash is
  // clutter. Thermostats and ESP32 nodes keep the row.
  return isEcobeeRemote(s)
    ? ""
    : `<div class="row"><span class="label">Humidity</span>
          <span class="val">${s.humidity === null ? "—" : s.humidity.toFixed(0) + " %"}</span></div>`;
}

// Published version this device can install, or null. Nodes only move
// forward; the gateway can install any different version, including a
// downgrade to a known-good binary (issue #57).
function updateTarget(s, data) {
  if (isEcobee(s) || isLaCrosse(s) || !s.fw_version) return null;
  const latest =
    s.node_id === "indoor0"
      ? data.latest_gateway_fw_version
      : data.latest_fw_version;
  if (!latest) return null;
  const cmp = compareVersions(s.fw_version, latest);
  return (s.node_id === "indoor0" ? cmp !== 0 : cmp < 0) ? latest : null;
}

function applyUnitUI() {
  document.getElementById("unitSwitch").checked = unit === "F";
  document.getElementById("labelC").classList.toggle("active", unit === "C");
  document.getElementById("labelF").classList.toggle("active", unit === "F");
}

function applyNodeView() {
  document
    .querySelectorAll("#nodeViewToggle button")
    .forEach((b) => b.classList.toggle("active", b.dataset.view === nodeView));
  for (const type of ["indoor", "outdoor", "other"]) {
    document.getElementById("rows-" + type).hidden = nodeView !== "rows";
    document.getElementById("cards-" + type).hidden = nodeView !== "cards";
  }
}

function sensorState(s, data) {
  if ((data.stuck_sensors || {})[s.node_id]) return "bad";
  if (isStale(s)) return "bad";
  if ((data.suspects || {})[s.node_id]) return "warn";
  return "ok";
}

function metaLine(s, data) {
  const parts = [s.node_id];
  if (s.node_id === "indoor0") parts.push("gateway");
  if (isLaCrosse(s)) {
    parts.push(lacrosseSensorText(s));
  } else if (isEcobee(s)) {
    parts.push(s.sensor_type || "ecobee");
    if (batteryText(s)) parts.push(batteryText(s));
  } else {
    if (s.display_number != null) parts.push("LED " + s.display_number);
    if (s.fw_version) parts.push("FW " + s.fw_version);
    if (s.batt_v !== null) parts.push(s.batt_v.toFixed(2) + " V");
  }
  if (updateTarget(s, data)) parts.push("update available");
  if ((data.suspects || {})[s.node_id]) parts.push("suspect");
  const stuck = (data.stuck_sensors || {})[s.node_id];
  if (stuck) parts.push("stuck " + stuck);
  return parts.join(" · ");
}

function nodeRow(s, data) {
  const row = document.createElement("div");
  row.className = "node-row";
  row.innerHTML = `
        <span class="dot ${sensorState(s, data)}"></span>
        <div class="node-main">
            <div class="node-name"></div>
            <div class="node-meta"></div>
        </div>
        <div class="node-temp">${isLaCrosse(s) ? lacrossePrimaryText(s) : toDisplay(s.temp_c) + " " + unitLabel()}</div>
        <div class="node-seen">${fmtAge(isLaCrosse(s) ? lacrossePrimaryTs(s) : s.ts)}</div>
        <button class="btn-ghost">⚙ Settings</button>`;
  row.querySelector(".node-name").textContent = s.display_name;
  row.querySelector(".node-meta").textContent = metaLine(s, data);
  row.addEventListener("click", () => openNodeModal(s));
  return row;
}

function nodeCard(s, data) {
  const card = document.createElement("div");
  card.className = "card" + (isStale(s) ? " stale" : "");
  const suspect = (data.suspects || {})[s.node_id];
  const stuck = (data.stuck_sensors || {})[s.node_id];
  const dew = dewPointC(s.temp_c, s.humidity);
  const target = updateTarget(s, data);
  const offsetC = s.temp_offset_c || 0;
  const offset = unit === "F" ? (offsetC * 9) / 5 : offsetC;
  const zone =
    s.zone_role === "zone1"
      ? "Zone 1"
      : s.zone_role === "zone2"
        ? "Zone 2"
        : "—";
  const identity = s.node_id + (s.node_id === "indoor0" ? " · gateway" : "");
  const hardwareRows = isLaCrosse(s)
    ? `${lacrosseCardRows(s)}
      <div class="row"><span class="label">Sensor</span>
          <span class="val">${escapeHtml(lacrosseSensorText(s))}</span></div>
      <div class="row"><span class="label">Zone</span>
          <span class="val">${zone}</span></div>`
    : isEcobee(s)
      ? `<div class="row"><span class="label">Sensor</span>
                <span class="val">${s.sensor_type || "ecobee"}</span></div>
      ${batteryRow(s)}
      <div class="row"><span class="label">Zone</span>
          <span class="val">${zone}</span></div>`
      : `<div class="row"><span class="label">Dew point</span>
          <span class="val">${dew === null ? "—" : toDisplay(dew) + " " + unitLabel()}</span></div>
      <div class="row"><span class="label">Battery</span>
          <span class="val">${s.batt_v === null ? "—" : s.batt_v.toFixed(2) + " V"}</span></div>
      <div class="row"><span class="label">Firmware</span>
          <span class="val">${s.fw_version || "—"}${target ? " → " + target : ""}</span></div>
      <div class="row"><span class="label">LED / zone</span>
          <span class="val">${s.display_number == null ? "—" : s.display_number} / ${zone}</span></div>`;
  card.innerHTML = `
      <div class="node-card-head">
          <span class="dot ${sensorState(s, data)}"></span>
          <h2></h2>
      </div>
      <div class="node-meta">${identity}</div>
      <div class="big-temp">${isLaCrosse(s) ? lacrossePrimaryText(s) : toDisplay(s.temp_c) + " " + unitLabel()}</div>
      ${suspect ? `<div class="suspect"><strong>Suspect sensor:</strong> ${convertReason(suspect)}</div>` : ""}
      ${stuck ? `<div class="suspect"><strong>Sensor stuck:</strong> no reading for ${stuck}</div>` : ""}
      ${isLaCrosse(s) ? "" : humidityRow(s)}
      ${hardwareRows}
      ${
        isLaCrosse(s) && !s.fields.includes("temp_c")
          ? ""
          : `<div class="row"><span class="label">Temp offset</span>
          <span class="val">${offset.toFixed(1)} ${unitLabel()}</span></div>`
      }
      <div class="row"><span class="label">Last seen</span>
          <span class="val">${fmtAge(isLaCrosse(s) ? lacrossePrimaryTs(s) : s.ts)}</span></div>`;
  card.querySelector("h2").textContent = s.display_name;
  card.addEventListener("click", () => openNodeModal(s));
  return card;
}

let currentHealthKind = null;
let pendingUpdateAll = null;

function updateButtonLabel(s, data) {
  const queued = (data.pending_node_updates || []).some(
    (x) => x.node_id === s.node_id,
  );
  if (queued) return "Queued";
  const status = freshStatus(s.node_id, data.node_status);
  if (status && status.status === "ota_waiting") return "Waiting";
  if (status && status.status === "ota_started") return "Updating";
  return pendingUpdates.has(s.node_id) ? "Requested" : "Update";
}

function healthGroups(data) {
  const sensors = data.sensors || [];
  return {
    reporting: sensors.filter((s) => isStale(s)),
    suspect: sensors.filter((s) => (data.suspects || {})[s.node_id]),
    stuck: sensors.filter((s) => (data.stuck_sensors || {})[s.node_id]),
    firmware: sensors.filter((s) => updateTarget(s, data)),
  };
}

function healthDetail(kind, s, data) {
  if (kind === "reporting") return `Last seen ${fmtAge(s.ts)}`;
  if (kind === "suspect") return convertReason(data.suspects[s.node_id]);
  if (kind === "stuck")
    return `No valid reading for ${data.stuck_sensors[s.node_id]}`;
  return `${s.fw_version} → ${updateTarget(s, data)}`;
}

function openHealthModal(kind, data = lastStatus) {
  const titles = {
    reporting: "Nodes not reporting",
    suspect: "Suspect sensors",
    stuck: "Stuck sensors",
    firmware: "Firmware updates",
  };
  const nodes = healthGroups(data)[kind];
  if (nodes.length === 0) {
    closeHealthModal();
    return;
  }
  currentHealthKind = kind;
  document.getElementById("healthTitle").textContent = titles[kind];
  const list = document.getElementById("healthList");
  const actions = document.getElementById("healthActions");
  list.innerHTML = "";
  actions.innerHTML = "";
  nodes.forEach((s) => {
    const row = document.createElement("div");
    row.className = "node-row";
    row.innerHTML = `
        <span class="dot ${sensorState(s, data)}"></span>
        <div class="node-main">
            <div class="node-name"></div>
            <div class="node-meta"></div>
        </div>`;
    row.querySelector(".node-name").textContent = s.display_name;
    row.querySelector(".node-meta").textContent =
      `${s.node_id} · ${healthDetail(kind, s, data)}`;
    if (kind === "firmware") {
      const btn = document.createElement("button");
      btn.className = "btn-accent";
      btn.textContent = updateButtonLabel(s, data);
      btn.disabled = btn.textContent !== "Update";
      btn.addEventListener("click", (e) => {
        e.stopPropagation();
        startUpdate(s, btn);
      });
      row.appendChild(btn);
    }
    row.addEventListener("click", () => {
      closeHealthModal();
      openNodeModal(s);
    });
    list.appendChild(row);
  });
  if (kind === "firmware") {
    const available = nodes.filter(
      (s) => updateButtonLabel(s, data) === "Update",
    );
    const sensorNodes = available.filter((s) => s.node_id !== "indoor0");
    const gateway = available.find((s) => s.node_id === "indoor0") || null;
    if (sensorNodes.length) {
      const btn = document.createElement("button");
      btn.className = "btn-accent";
      btn.textContent = gateway ? "Update all" : "Update all nodes";
      btn.addEventListener("click", () =>
        openUpdateAll(sensorNodes, gateway, data),
      );
      actions.appendChild(btn);
    }
  }
  document.getElementById("healthModal").hidden = false;
}

function closeHealthModal() {
  currentHealthKind = null;
  document.getElementById("healthModal").hidden = true;
}

function openUpdateAll(nodes, gateway, data) {
  pendingUpdateAll = { nodes, gateway };
  const gatewayStatus = freshStatus("indoor0", data.node_status);
  let text;
  if (gateway) {
    text =
      "Sensor nodes will receive their update commands first. " +
      "The gateway will wait until buffered readings are sent and " +
      "node commands are acknowledged or expire, then update itself. " +
      "A node that does not respond within 15 minutes will be skipped.";
  } else if (gatewayStatus && gatewayStatus.status === "ota_started") {
    text =
      "The gateway update is already in progress. Sensor node updates " +
      "will be queued on the Pi and sent when the gateway reports " +
      "its new firmware.";
  } else {
    text =
      "Sensor nodes will receive their update commands. Each " +
      "command waits until that node reports; a node that does not " +
      "respond within 15 minutes will be skipped.";
  }
  document.getElementById("updateAllText").textContent = text;
  document.getElementById("updateAllModal").hidden = false;
}

function closeUpdateAll() {
  pendingUpdateAll = null;
  document.getElementById("updateAllModal").hidden = true;
}

async function proceedUpdateAll() {
  if (!pendingUpdateAll) return;
  const { nodes, gateway } = pendingUpdateAll;
  const proceed = document.getElementById("updateAllProceed");
  const cancel = document.getElementById("updateAllCancel");
  proceed.disabled = true;
  cancel.disabled = true;
  try {
    // Sequential on purpose: if a node request fails, stop before
    // asking the gateway to update over an incomplete set.
    for (const s of nodes) await requestUpdate(s);
    if (gateway) await requestUpdate(gateway);
    closeUpdateAll();
  } catch (err) {
    closeUpdateAll();
    alert(`Update all stopped: ${err.message}`);
  } finally {
    proceed.disabled = false;
    cancel.disabled = false;
    try {
      await loadStatus();
    } catch (e) {
      console.error(e);
    }
  }
}

function renderHealth(data) {
  const sensors = data.sensors || [];
  const groups = healthGroups(data);
  const reporting = sensors.length - groups.reporting.length;
  const stats = [
    {
      kind: "reporting",
      num: `${reporting} / ${sensors.length}`,
      lbl: "Nodes reporting",
      help: "Nodes reporting: Nodes with a reading in the last 15 minutes. Click when a node is missing to see only the problem nodes.",
      cls: groups.reporting.length ? "bad" : "good",
    },
    {
      kind: "suspect",
      num: groups.suspect.length,
      lbl: "Suspect sensors",
      help: "Suspect sensors: Nodes that are reporting, but whose readings look wrong compared with the other sensors or the weather. Placement, such as direct sun, can cause this.",
      cls: groups.suspect.length ? "warn" : "good",
    },
    {
      kind: "stuck",
      num: groups.stuck.length,
      lbl: "Stuck sensors",
      help: "Stuck sensors: Nodes that are still reporting, but whose last six readings had no valid temperature.",
      cls: groups.stuck.length ? "bad" : "good",
    },
  ];
  if (groups.firmware.length) {
    stats.push({
      kind: "firmware",
      num: groups.firmware.length,
      lbl: "Firmware updates",
      help: "Firmware updates: Nodes or the gateway with published firmware available. Click to update them individually or all together.",
      cls: "warn",
    });
  }
  const el = document.getElementById("healthStats");
  el.innerHTML = "";
  stats.forEach((st) => {
    const card = document.createElement("div");
    const clickable = groups[st.kind].length > 0;
    card.className = `stat ${st.cls}` + (clickable ? " clickable" : "");
    card.innerHTML = `
        <div class="num">${st.num}</div>
        <div class="lbl"><span class="setting-name" tabindex="0"></span></div>`;
    const name = card.querySelector(".setting-name");
    name.textContent = st.lbl;
    name.dataset.help = st.help;
    if (clickable)
      card.addEventListener("click", () => openHealthModal(st.kind, data));
    el.appendChild(card);
  });
  if (currentHealthKind) openHealthModal(currentHealthKind, data);
}

function renderAlerts(data) {
  const alertsEl = document.getElementById("alerts");
  alertsEl.innerHTML = "";
  (data.alerts || []).forEach((a) => {
    const div = document.createElement("div");
    div.className = "alert-banner";
    const text = a.headline ? `${a.event} — ${a.headline}` : a.event;
    const until = a.expires ? ` (until ${fmtTime(a.expires)})` : "";
    div.textContent = text + until;
    alertsEl.appendChild(div);
  });

  const healthEl = document.getElementById("health");
  healthEl.innerHTML = "";
  const health = data.health || {};
  if (health.silent) {
    const div = document.createElement("div");
    div.className = "alert-banner";
    const nodes = (health.silent_nodes || []).join(", ");
    const ackHtml =
      health.acked_at && health.next_alert_at
        ? `<span>Acknowledged — next re-alert ${new Date(health.next_alert_at).toLocaleString()}</span>`
        : `<button class="btn-ghost" id="ack-health">Acknowledge</button>`;
    div.innerHTML = `<span><strong>System silent:</strong> ${nodes} not reporting.</span> ${ackHtml}`;
    healthEl.appendChild(div);
  }
}

function renderNewDevices(data) {
  const section = document.getElementById("newSection");
  const list = document.getElementById("newDevices");
  list.innerHTML = "";
  const items = [];
  (data.new_devices || []).forEach((d) =>
    items.push({
      mac: d.mac,
      name: "unknown node",
      meta: "new device",
      seen: "just now",
      assignable: true,
    }),
  );
  (data.unassigned_devices || []).forEach((d) =>
    items.push({
      mac: d.mac,
      name: d.display_name || "Unassigned",
      meta:
        d.temp_c === null
          ? "no readings yet"
          : `${toDisplay(d.temp_c)} ${unitLabel()}` +
            (batteryText(d)
              ? ` · ${batteryText(d)}`
              : isEcobeeRemote(d)
                ? ""
                : ` · ${d.humidity === null ? "—" : d.humidity.toFixed(0) + " %"}`),
      seen: fmtAge(d.ts),
      assignable: false,
      sensor_type: d.sensor_type,
      node_id: d.node_id,
    }),
  );
  section.hidden = items.length === 0;
  items.forEach((item) => {
    const row = document.createElement("div");
    row.className = "node-row";
    const identity = isEcobee(item)
      ? item.sensor_type || "ecobee"
      : "MAC …" + (item.mac ? item.mac.slice(-5) : "");
    row.innerHTML = `
            <span class="dot warn"></span>
            <div class="node-main">
                <div class="node-name"></div>
                <div class="node-meta">${identity} · ${item.meta}</div>
            </div>
            <div class="node-seen">${item.seen}</div>
            ${
              item.assignable
                ? `<button class="btn-accent">Assign</button>`
                : `<button class="btn-danger">Remove</button>`
            }`;
    row.querySelector(".node-name").textContent = item.name;
    const btn = row.querySelector("button");
    btn.addEventListener("click", () => {
      if (item.assignable) openAssignModal(item.mac);
      else removeDevice(item.mac, item.name, btn, isEcobee(item));
    });
    list.appendChild(row);
  });
}

function renderStatus(data) {
  lastStatus = data;
  const verdict = data.recommendation;
  const reasons = (data.reasons || []).map(convertReason);
  const line = document.getElementById("verdictLine");
  line.innerHTML =
    `Recommendation: <button id="verdictBtn">` +
    `<strong class="${verdict === "OPEN" ? "open" : "closed"}">${verdict}</strong></button>`;
  document.getElementById("seasonLine").textContent = seasonText(data);
  document.getElementById("predictionLine").textContent = predictionText(data);
  document.getElementById("forecastLine").textContent = forecastText(data);
  document.getElementById("verdictBtn").addEventListener("click", () => {
    const list = document.getElementById("reasonsList");
    list.innerHTML = "";
    reasons.forEach((r) => {
      const li = document.createElement("li");
      li.textContent = r;
      list.appendChild(li);
    });
    if (reasons.length === 0) {
      const li = document.createElement("li");
      li.textContent = "No reasons recorded.";
      list.appendChild(li);
    }
    document.getElementById("reasonsModal").hidden = false;
  });
  renderAlerts(data);
  renderHealth(data);
  // Health above stays Current-only; display cloud cards by place.
  const displaySensors = [
    ...(data.sensors || []),
    ...(data.lacrosse_sensors || []),
  ];
  visibleGraphSensors = [];
  for (const type of ["indoor", "outdoor", "other"]) {
    const rowsEl = document.getElementById("rows-" + type);
    const cardsEl = document.getElementById("cards-" + type);
    rowsEl.innerHTML = "";
    cardsEl.innerHTML = "";
    const ordered = displaySensors
      .filter((s) =>
        type === "other"
          ? !["indoor", "outdoor"].includes(s.type)
          : s.type === type,
      )
      .sort(
        (a, b) =>
          isStale(a) - isStale(b) ||
          a.display_name.localeCompare(b.display_name),
      );
    ordered.forEach((s) => {
      rowsEl.appendChild(nodeRow(s, data));
      cardsEl.appendChild(nodeCard(s, data));
    });
    visibleGraphSensors.push(...ordered);
  }
  document.getElementById("otherSection").hidden = !displaySensors.some(
    (s) => !["indoor", "outdoor"].includes(s.type),
  );
  renderNewDevices(data);
  if (modalSensor) {
    const fresh = displaySensors.find(
      (s) =>
        s.slug === modalSensor.slug &&
        isLaCrosse(s) === isLaCrosse(modalSensor),
    );
    if (fresh) {
      // Status refreshes update card/settings info without
      // disturbing an open or loading graph.
      if (modalSensor.history_metrics_by_range)
        applyGraphAvailability(fresh, {
          history_metrics: modalSensor.history_metrics,
          history_metrics_by_range: modalSensor.history_metrics_by_range,
        });
      fillModalInfo(fresh);
    }
  }
  // Health/cards are rendered; graph preload starts after paint.
  queueGraphPreload(visibleGraphSensors, graphOptions);
}

function renderPlants(data) {
  lastPlants = data;
  const box = document.getElementById("plantStats");
  if (!box || !data) return;
  const latest = data.latest;
  const correction =
    unit === "F" ? (data.yard_correction_c * 9) / 5 : data.yard_correction_c;
  const rows = [
    ["Sensor", data.sensor ? data.sensor.display_name : "—"],
    ["Warnings", data.enabled ? "On" : "Off"],
    [
      "Warn / urgent",
      `${toDisplay(data.warn_temp_c)} / ${toDisplay(data.urgent_temp_c)} ${unitLabel()}`,
    ],
    [
      "Yard correction",
      `${correction >= 0 ? "+" : ""}${correction.toFixed(1)} ${unitLabel()} (${data.yard_sample_count} night(s))`,
    ],
  ];
  if (latest) {
    rows.push(["Latest night", latest.night_date]);
    rows.push([
      "Forecast / predicted low",
      `${toDisplay(latest.forecast_low_c)} / ${toDisplay(latest.predicted_low_c)} ${unitLabel()}`,
    ]);
    rows.push(["Warning", latest.warning_level || "none"]);
    rows.push([
      "Actual low",
      latest.actual_low_c === null
        ? "pending"
        : `${toDisplay(latest.actual_low_c)} ${unitLabel()}`,
    ]);
  } else {
    rows.push(["Latest night", "none recorded yet"]);
  }
  box.innerHTML = rows
    .map(
      ([label, value]) =>
        `<div class="stat"><div class="lbl">${label}</div><div class="num">${value}</div></div>`,
    )
    .join("");
}

async function loadPlants() {
  try {
    renderPlants(await (await fetch("/api/plants")).json());
  } catch (e) {
    console.error(e);
  }
}

async function loadStatus() {
  const data = await (await fetch("/api/status")).json();
  renderStatus(data);
  await loadPlants();
}

function scheduleStatus() {
  clearTimeout(statusTimer);
  statusTimer = setTimeout(async () => {
    try {
      await loadStatus();
    } catch (e) {
      console.error(e);
    }
    scheduleStatus();
  }, STATUS_INTERVAL_MS);
}

// --- Node settings modal ---
function fillModalInfo(s) {
  modalSensor = s;
  const data = lastStatus || {};
  const isGateway = s.node_id === "indoor0";
  const latestFw = isGateway
    ? data.latest_gateway_fw_version
    : data.latest_fw_version;
  const target = updateTarget(s, data);
  const ota = freshOtaStatus(s.node_id, data.node_status);
  const gatewayStatus = isGateway
    ? freshStatus(s.node_id, data.node_status)
    : null;
  const pending = pendingUpdates.has(s.node_id);
  const queued = (data.pending_node_updates || []).some(
    (x) => x.node_id === s.node_id,
  );
  const updateButton = `<button class="btn-accent" id="modalUpdate">Update firmware</button>`;
  let fwHtml;

  if (gatewayStatus && gatewayStatus.status === "ota_waiting")
    fwHtml = `${s.fw_version} — waiting for buffered readings or node commands…`;
  else if (gatewayStatus && gatewayStatus.status === "ota_started")
    fwHtml = `${s.fw_version} — updating to ${latestFw}…`;
  else if (gatewayStatus && gatewayStatus.status === "ota_failed" && target)
    fwHtml = `${s.fw_version} — update failed ` + updateButton;
  else if (queued)
    fwHtml = `${s.fw_version} — Gateway update in progress. Node will update on completion.`;
  else if (ota) fwHtml = `${s.fw_version} — updating to ${latestFw}…`;
  else if (pending)
    fwHtml = isGateway
      ? `${s.fw_version} — update requested…`
      : `${s.fw_version} — waiting for node… (up to 5 min)`;
  else if (target) {
    fwHtml = `${s.fw_version} → ${target} available ` + updateButton;
  } else fwHtml = s.fw_version + (isGateway ? " (gateway)" : " — up to date");

  const dew = dewPointC(s.temp_c, s.humidity);
  const hardwareRows = isLaCrosse(s)
    ? `<div class="row"><span class="label">Sensor</span>
        <span class="val">${escapeHtml(lacrosseSensorText(s))}</span></div>
    ${lacrosseDetailRows(s)}`
    : isEcobee(s)
      ? `<div class="row"><span class="label">Sensor</span>
              <span class="val">${s.sensor_type || "ecobee"}</span></div>
      ${batteryRow(s)}`
      : `<div class="row"><span class="label">Dew point</span>
          <span class="val">${dew === null ? "—" : toDisplay(dew) + " " + unitLabel()}</span></div>
      <div class="row"><span class="label">Battery</span>
          <span class="val">${s.batt_v === null ? "—" : s.batt_v.toFixed(2) + " V"}</span></div>
      <div class="row"><span class="label">Firmware</span>
          <span class="val">${fwHtml}</span></div>`;

  document.getElementById("modalInfo").innerHTML = `
      <div class="row"><span class="label">${isEcobee(s) || isLaCrosse(s) ? "ID" : "MAC"}</span>
          <span class="val">${s.device_mac || "—"}</span></div>
      <div class="row"><span class="label">Node</span>
          <span class="val">${s.device_name || s.node_id}</span></div>
      ${isLaCrosse(s) ? "" : humidityRow(s)}
      ${hardwareRows}
      <div class="row"><span class="label">Last seen</span>
          <span class="val">${fmtAge(isLaCrosse(s) ? lacrossePrimaryTs(s) : s.ts)}</span></div>`;
  document.getElementById("fieldDisplayNumberRow").hidden =
    isEcobee(s) || isLaCrosse(s);
  document.getElementById("fieldIntervalRow").hidden =
    isEcobee(s) || isLaCrosse(s);
  document.getElementById("firmwareNote").hidden = isEcobee(s) || isLaCrosse(s);
  document.getElementById("fieldOffsetRow").hidden =
    isLaCrosse(s) && !s.fields.includes("temp_c");
  // Show Graph is normally known from background preload. If
  // this card was opened first, keep the row's reserved height
  // and fill the button in when availability arrives. No graph
  // information in the last 30 days means no button at all.
  cachedGraphAvailability(s);
  const graphBtn = document.getElementById("modalGraphBtn");
  const graphStatus = document.getElementById("modalGraphStatus");
  if (!s.history_metrics_by_range) {
    graphBtn.hidden = true;
    graphStatus.textContent = "";
  } else {
    graphBtn.hidden = !sensorHistoryMetrics(s, 720).length;
    graphStatus.textContent = "";
  }

  const updateBtn = document.getElementById("modalUpdate");

  if (updateBtn) {
    updateBtn.addEventListener("click", () => startUpdate(s, updateBtn));
  }

  document.getElementById("modalRemove").hidden = isGateway;
}

async function openNodeModal(s) {
  modalSensor = s;
  document.getElementById("modalTitle").textContent =
    s.display_name + " settings";
  document.getElementById("fieldName").value = s.display_name;
  document.getElementById("fieldLocation").value = s.type;
  document.getElementById("fieldZone").value = s.zone_role || "";
  // Offset is stored in °C; show it in the current unit
  // (a difference, so °F is x1.8 with no +32).
  const offsetC = s.temp_offset_c || 0;
  document.getElementById("fieldOffset").value = (
    unit === "F" ? (offsetC * 9) / 5 : offsetC
  ).toFixed(1);
  document.getElementById("fieldDisplayNumber").value =
    s.display_number != null ? s.display_number : "";
  cachedGraphAvailability(s);
  modalHours = s.history_metrics_by_range
    ? sensorInitialHistoryHours(s, true)
    : 24;
  fillModalInfo(s);
  modalRows = null;
  modalMetric = sensorDefaultMetric(s, null, true, null, modalHours);
  document.getElementById("nodeModal").hidden = false;
  document.getElementById("modalGraph").hidden = true;
  updateModalGraphLabels(false);
  if (modalChart) {
    modalChart.destroy();
    modalChart = null;
  }
  if (!s.history_metrics_by_range) {
    // Opening jumps the preload queue without blocking settings.
    loadGraphAvailability(s, graphOptions, true)
      .then(() => {
        if (!sameGraphSensor(modalSensor, s)) return;
        applyGraphAvailability(modalSensor, {
          history_metrics: s.history_metrics,
          history_metrics_by_range: s.history_metrics_by_range,
        });
        modalHours = sensorInitialHistoryHours(modalSensor, true);
        modalMetric = sensorDefaultMetric(
          modalSensor,
          null,
          true,
          modalMetric,
          modalHours,
        );
        fillModalInfo(modalSensor);
        updateModalGraphLabels(!document.getElementById("modalGraph").hidden);
        if (sensorHistoryMetrics(modalSensor, modalHours).length) {
          loadGraphHistory(modalSensor, modalHours, graphOptions, true)
            .then(() =>
              preloadSensorGraphRanges(modalSensor, graphOptions, modalHours),
            )
            .catch(console.error);
        }
      })
      .catch((error) => {
        console.error(error);
        if (sameGraphSensor(modalSensor, s))
          document.getElementById("modalGraphStatus").textContent =
            "Could not load graph availability.";
      });
  } else if (sensorHistoryMetrics(s, modalHours).length) {
    // Modal opened with availability already cached: default
    // history first, then the other ranges in background.
    loadGraphHistory(s, modalHours, graphOptions, true)
      .then(() => preloadSensorGraphRanges(s, graphOptions, modalHours))
      .catch(console.error);
  }
}

function updateModalGraphLabels(graphVisible) {
  const range = historyRange(modalHours);
  document.getElementById("modalGraphBtn").textContent = graphVisible
    ? "Hide Graph"
    : "Show Graph";
  if (modalSensor)
    document.getElementById("modalTitle").textContent =
      modalSensor.display_name +
      " settings" +
      (graphVisible ? ` — ${range.title}` : "");
}

function renderModalChart() {
  if (!modalSensor || !modalRows) return;
  const toggle = document.getElementById("modalMetricToggle");
  const rangeToggle = document.getElementById("modalRangeToggle");
  const empty = document.getElementById("modalGraphEmpty");
  const canvas = document.getElementById("modalChart");
  if (modalChart) {
    modalChart.destroy();
    modalChart = null;
  }
  const fields = sensorMetricFields(modalSensor, modalRows, true, modalHours);
  if (!fields.includes(modalMetric))
    modalMetric = sensorDefaultMetric(
      modalSensor,
      modalRows,
      true,
      modalMetric,
      modalHours,
    );
  toggle.innerHTML = sensorMetricButtons(fields, modalMetric);
  toggle.hidden = !fields.length;
  toggle.setAttribute("aria-busy", "false");
  rangeToggle.innerHTML = sensorRangeButtons(modalHours);
  rangeToggle.hidden = false;
  empty.textContent = `No readings in the ${historyRange(modalHours).title} yet.`;
  empty.hidden = fields.length > 0;
  canvas.hidden = !fields.length;
  if (fields.length)
    modalChart = renderSensorChart(
      "modalChart",
      modalSensor,
      modalRows,
      modalMetric,
      modalHours,
    );
}

function showModalGraphStatus(message, keepMetricToggle = false) {
  const empty = document.getElementById("modalGraphEmpty");
  empty.textContent = message;
  empty.hidden = false;
  document.getElementById("modalChart").hidden = true;
  const metricToggle = document.getElementById("modalMetricToggle");
  // Range changes keep the metric row in place (disabled while
  // loading) instead of collapsing it until the graph returns.
  metricToggle.hidden = !keepMetricToggle || !metricToggle.innerHTML;
  metricToggle.setAttribute("aria-busy", keepMetricToggle ? "true" : "false");
  const rangeToggle = document.getElementById("modalRangeToggle");
  rangeToggle.innerHTML = sensorRangeButtons(modalHours);
  rangeToggle.hidden = false;
}

async function loadModalChart(s) {
  const request = ++modalGraphRequest;
  const hours = modalHours;
  const keepMetricToggle = Boolean(modalChart || modalRows);
  modalRows = null;
  showModalGraphStatus("Loading graph…", keepMetricToggle);
  try {
    await loadGraphAvailability(s, graphOptions, true);
    if (request !== modalGraphRequest || !sameGraphSensor(modalSensor, s))
      return;
    applyGraphAvailability(modalSensor, {
      history_metrics: s.history_metrics,
      history_metrics_by_range: s.history_metrics_by_range,
    });
    modalMetric = sensorDefaultMetric(
      modalSensor,
      null,
      true,
      modalMetric,
      hours,
    );
    const rows = await loadGraphHistory(s, hours, graphOptions, true);
    if (request !== modalGraphRequest || !sameGraphSensor(modalSensor, s))
      return;
    modalRows = rows;
    renderModalChart();
    preloadSensorGraphRanges(modalSensor, graphOptions, hours).catch(
      console.error,
    );
  } catch (error) {
    console.error(error);
    if (request === modalGraphRequest && sameGraphSensor(modalSensor, s))
      showModalGraphStatus("Could not load graph.", keepMetricToggle);
  }
}

document
  .getElementById("modalGraphBtn")
  .addEventListener("click", async (e) => {
    const graphEl = document.getElementById("modalGraph");
    const hidden = graphEl.hidden;
    graphEl.hidden = !hidden;
    updateModalGraphLabels(hidden);
    if (hidden && modalSensor) {
      const cached = cachedGraphHistory(modalSensor, modalHours);
      if (cached && !modalRows) {
        modalRows = cached;
        renderModalChart();
      } else if (!modalRows) {
        await loadModalChart(modalSensor);
      }
    }
  });

document
  .getElementById("modalRangeToggle")
  .addEventListener("click", async (e) => {
    const btn = e.target.closest("button");
    if (!btn || !modalSensor) return;
    modalHours = Number(btn.dataset.hours);
    updateModalGraphLabels(true);
    await loadModalChart(modalSensor);
  });

document.getElementById("modalMetricToggle").addEventListener("click", (e) => {
  const btn = e.target.closest("button");
  if (!btn || !modalSensor) return;
  modalMetric = btn.dataset.metric;
  renderModalChart();
});

function closeNodeModal() {
  document.getElementById("nodeModal").hidden = true;
  modalSensor = null;
  modalRows = null;
  modalMetric = null;
  modalGraphRequest++;
  modalHours = 24;
}

async function requestUpdate(s) {
  const isGateway = s.node_id === "indoor0";
  const res = await fetch(
    isGateway ? "/api/gateway/update" : `/api/update/${s.node_id}`,
    { method: "POST" },
  );
  const data = await res.json();
  if (!data.ok)
    throw new Error(`${s.display_name}: ${data.error || "publish failed"}`);
  pendingUpdates.add(s.node_id);
  waitForOta(s.node_id, data.version);
  return data;
}

async function startUpdate(s, btn) {
  btn.disabled = true;
  try {
    await requestUpdate(s);
    await loadStatus();
  } catch (err) {
    alert(`Update failed: ${err.message}`);
    btn.disabled = false;
  }
}

function waitForOta(nodeId, targetVersion) {
  if (otaPollers[nodeId]) clearInterval(otaPollers[nodeId]);

  let tries = 0;

  otaPollers[nodeId] = setInterval(async () => {
    tries++;

    try {
      await loadStatus();
    } catch (e) {
      console.error(e);
    }

    const s =
      lastStatus &&
      (lastStatus.sensors || []).find((x) => x.node_id === nodeId);
    const status = lastStatus && freshStatus(nodeId, lastStatus.node_status);
    const failed = status && status.status === "ota_failed";
    const done =
      s &&
      (nodeId === "indoor0"
        ? compareVersions(s.fw_version, targetVersion) === 0
        : compareVersions(s.fw_version, targetVersion) >= 0);

    if (done || failed || tries >= 36) {
      clearInterval(otaPollers[nodeId]);
      delete otaPollers[nodeId];
      pendingUpdates.delete(nodeId);

      try {
        await loadStatus();
      } catch (e) {
        console.error(e);
      }
    }
  }, 10 * 1000);
}

async function removeDevice(mac, label, btn, ecobee = false, lacrosse = false) {
  const question = lacrosse
    ? `Remove ${label} from the dashboard? Its history stays, and polling will not recreate its card.`
    : ecobee
      ? `Remove ${label} from the dashboard? Its history stays, polling will not recreate its card, and thermostat status still updates.`
      : `Remove ${label} from the dashboard and LED tracking? Its readings stay logged, and it comes back unassigned if it reports again.`;
  if (!confirm(question)) return;
  if (btn) btn.disabled = true;
  try {
    const res = await fetch(`/api/remove/${mac}`, { method: "POST" });
    const data = await res.json();
    if (!data.ok) throw new Error(data.error || "remove failed");
    closeNodeModal();
    await loadStatus();
  } catch (err) {
    alert(`Remove failed: ${err.message}`);
    if (btn) btn.disabled = false;
  }
}

// --- Assign modal ---
function openAssignModal(mac) {
  assignMac = mac;
  document.getElementById("assignMac").textContent = "MAC " + mac;
  document.getElementById("assignModal").hidden = false;
}

function closeAssignModal() {
  document.getElementById("assignModal").hidden = true;
  assignMac = null;
}

// --- Wiring ---
document.getElementById("hamburger").addEventListener("click", () => {
  document.getElementById("mainNav").classList.toggle("open");
});

document.getElementById("unitSwitch").addEventListener("change", (e) => {
  unit = e.target.checked ? "F" : "C";
  localStorage.setItem("homeclimate-unit", unit);
  applyUnitUI();
  if (lastStatus) renderStatus(lastStatus);
  if (lastPlants) renderPlants(lastPlants);
  if (modalSensor && modalRows && !document.getElementById("modalGraph").hidden)
    renderModalChart();
});

document.getElementById("nodeViewToggle").addEventListener("click", (e) => {
  const btn = e.target.closest("button");
  if (!btn) return;
  nodeView = btn.dataset.view;
  localStorage.setItem("homeclimate-nodeview", nodeView);
  applyNodeView();
});

document.getElementById("health").addEventListener("click", async (e) => {
  if (e.target.id !== "ack-health") return;
  await fetch("/api/acknowledge", { method: "POST" });
  await loadStatus();
});

document.getElementById("modalClose").addEventListener("click", closeNodeModal);
document.getElementById("reasonsClose").addEventListener("click", () => {
  document.getElementById("reasonsModal").hidden = true;
});

document.getElementById("reasonsModal").addEventListener("click", (e) => {
  if (e.target.id === "reasonsModal") e.target.hidden = true;
});

document
  .getElementById("healthClose")
  .addEventListener("click", closeHealthModal);

document.getElementById("healthModal").addEventListener("click", (e) => {
  if (e.target.id === "healthModal") closeHealthModal();
});

document
  .getElementById("updateAllProceed")
  .addEventListener("click", proceedUpdateAll);

document
  .getElementById("updateAllCancel")
  .addEventListener("click", closeUpdateAll);

document.getElementById("updateAllModal").addEventListener("click", (e) => {
  if (e.target.id === "updateAllModal") closeUpdateAll();
});

document.getElementById("nodeModal").addEventListener("click", (e) => {
  if (e.target.id === "nodeModal") closeNodeModal();
});

document.getElementById("modalSave")?.addEventListener("click", async (e) => {
  if (!modalSensor) return;
  const name = document.getElementById("fieldName").value.trim();
  if (!name) {
    alert("Name is required.");
    return;
  }
  const offsetShown = parseFloat(document.getElementById("fieldOffset").value);
  if (Number.isNaN(offsetShown)) {
    alert("Temperature offset must be a number.");
    return;
  }
  const numberRaw = document.getElementById("fieldDisplayNumber").value.trim();
  e.target.disabled = true;
  try {
    if (name !== modalSensor.display_name) {
      const res = await fetch("/api/location/name", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ slug: modalSensor.slug, display_name: name }),
      });
      const data = await res.json();
      if (!data.ok) throw new Error(data.error || "rename failed");
    }
    const res = await fetch("/api/device/settings", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        mac: modalSensor.device_mac,
        slug: modalSensor.slug,
        location_type: document.getElementById("fieldLocation").value,
        zone_role: document.getElementById("fieldZone").value || null,
        temp_offset_c: unit === "F" ? (offsetShown * 5) / 9 : offsetShown,
        display_number:
          isEcobee(modalSensor) || isLaCrosse(modalSensor) || numberRaw === ""
            ? null
            : parseInt(numberRaw, 10),
      }),
    });
    const data = await res.json();
    if (!data.ok) throw new Error(data.error || "settings failed");
    closeNodeModal();
    await loadStatus();
  } catch (err) {
    alert(`Save failed: ${err.message}`);
  } finally {
    e.target.disabled = false;
  }
});

document.getElementById("modalForget")?.addEventListener("click", async (e) => {
  if (!modalSensor) return;
  const question =
    isEcobee(modalSensor) || isLaCrosse(modalSensor)
      ? `Forget ${modalSensor.display_name} entirely? Its history stays, and the next poll recreates it at its own location.`
      : `Forget ${modalSensor.display_name} entirely? Its identity is deleted; readings stay logged, and if it reports again it comes back as a brand-new unassigned device.`;
  if (!confirm(question)) return;
  e.target.disabled = true;
  try {
    const res = await fetch(`/api/forget/${modalSensor.device_mac}`, {
      method: "POST",
    });
    const data = await res.json();
    if (!data.ok) throw new Error(data.error || "forget failed");
    closeNodeModal();
    await loadStatus();
  } catch (err) {
    alert(`Forget failed: ${err.message}`);
  } finally {
    e.target.disabled = false;
  }
});

document.getElementById("modalRemove")?.addEventListener("click", (e) => {
  if (modalSensor) {
    removeDevice(
      modalSensor.device_mac,
      modalSensor.display_name,
      e.target,
      isEcobee(modalSensor),
      isLaCrosse(modalSensor),
    );
  }
});

document
  .getElementById("assignClose")
  .addEventListener("click", closeAssignModal);

document.getElementById("assignModal").addEventListener("click", (e) => {
  if (e.target.id === "assignModal") closeAssignModal();
});

document.getElementById("assignForm").addEventListener("submit", async (e) => {
  e.preventDefault();
  const prefix = document.getElementById("assignPrefix").value;
  const number = document.getElementById("assignNumber").value.trim();
  const name = document.getElementById("assignName").value.trim();
  if (!/^\d+$/.test(number)) {
    alert("Node number must be digits only.");
    return;
  }
  if (!name) {
    alert("Node name / room is required.");
    return;
  }
  try {
    const res = await fetch("/api/name", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        mac: assignMac,
        node_id: prefix + number,
        node_name: name,
      }),
    });
    const data = await res.json();
    if (!data.ok) throw new Error(data.error || "naming failed");
    closeAssignModal();
    await loadStatus();
  } catch (err) {
    alert(`Naming failed: ${err.message}`);
  }
});

document.getElementById("exportBtn")?.addEventListener("click", () => {
  document.getElementById("exportModal").hidden = false;
});

document.getElementById("exportClose").addEventListener("click", () => {
  document.getElementById("exportModal").hidden = true;
});

document.getElementById("exportModal").addEventListener("click", (e) => {
  if (e.target.id === "exportModal") e.target.hidden = true;
});

// Client-side mirror of the server export validation (#61).
document.getElementById("export-form").addEventListener("submit", (event) => {
  const form = event.target;
  const from = form.elements.from.valueAsDate;
  const to = form.elements.to.valueAsDate;
  if (from && to && from > to) {
    alert("From date must not be after To date.");
    event.preventDefault();
    return;
  }
  if (form.elements.resolution.value === "raw" && from && to) {
    const days = (to - from) / 86400000 + 1;
    if (days > 366) {
      alert(
        "Raw export is capped at 366 days. " +
          "Use hourly or daily for longer ranges.",
      );
      event.preventDefault();
    }
  }
});

applyUnitUI();
applyNodeView();
loadStatus().then(scheduleStatus).catch(console.error);
