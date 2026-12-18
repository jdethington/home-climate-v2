// Public view page logic (issue #60, Phase 1).
// Data: /api/view (verdict, reasons, sensors) and
// /api/averages (indoor vs outdoor series). No admin data.

let unit = localStorage.getItem("homeclimate-unit") || "F";
let chartMode = "temp";
let showCards = localStorage.getItem("homeclimate-cards") !== "off";
let lastView = null;
let lastAverages = {};
let visibleGraphSensors = [];
let graphPreloadReady = false;
const charts = {};

// Public graph endpoints (#68, Module 3E). Availability and
// history are separate from /api/view so cards render first.
const graphOptions = {
  includeBattery: false,
  availabilityUrl: (sensor) =>
    `/api/view/history/metrics?location=${encodeURIComponent(sensor.slug)}`,
  historyUrl: (sensor, hours) =>
    `/api/view/history?location=${encodeURIComponent(sensor.slug)}&hours=${hours}`,
};

const STALE_MS = 15 * 60 * 1000;

const unitLabel = () => (unit === "F" ? "°F" : "°C");
const convertTemp = (c) =>
  c === null ? null : unit === "F" ? (c * 9) / 5 + 32 : c;
const toDisplay = (c) => (c === null ? "—" : convertTemp(c).toFixed(1));
const fmtTime = (ts) =>
  new Date(ts).toLocaleTimeString([], {
    hour: "numeric",
    minute: "2-digit",
  });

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

const isStale = (s) => {
  // La Crosse staleness follows its primary value, not any field.
  const ts = isLaCrosse(s) ? lacrossePrimaryTs(s) : s.ts;
  return !ts || Date.now() - new Date(ts).getTime() > STALE_MS;
};

// Reasons arrive in Celsius. In °F mode, convert the numbers —
// absolute temperatures (13.4C -> 56.1F) and differences (10.8C
// cooler -> 19.4F cooler) use different math, so tell them apart
// by what follows/precedes the number. (Same logic as admin.)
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

function applyUnitUI() {
  document.getElementById("unitSwitch").checked = unit === "F";
  document.getElementById("labelC").classList.toggle("active", unit === "C");
  document.getElementById("labelF").classList.toggle("active", unit === "F");
}

function averageOf(sensors, key) {
  const values = sensors.map((s) => s[key]).filter((v) => v !== null);
  if (!values.length) return null;
  return values.reduce((a, b) => a + b, 0) / values.length;
}

function renderAverages(sensors) {
  const indoor = sensors.filter((s) => s.type === "indoor");
  const outdoor = sensors.filter((s) => s.type === "outdoor");
  const reporting = (list) =>
    list.filter((s) => s.temp_c !== null && !isStale(s)).length;
  const fmtHumidity = (v) => (v === null ? "—" : v.toFixed(0) + " %");
  document.getElementById("averages").innerHTML = `
        <h2>Averages</h2>
        <table class="avg-table">
            <tr><th></th><th>Indoor</th><th>Outdoor</th></tr>
            <tr><td>Temperature</td>
                <td>${toDisplay(averageOf(indoor, "temp_c"))} ${unitLabel()}</td>
                <td>${toDisplay(averageOf(outdoor, "temp_c"))} ${unitLabel()}</td></tr>
            <tr><td>Humidity</td>
                <td>${fmtHumidity(averageOf(indoor, "humidity"))}</td>
                <td>${fmtHumidity(averageOf(outdoor, "humidity"))}</td></tr>
            <tr><td>Nodes reporting</td>
                <td>${reporting(indoor)} in</td>
                <td>${reporting(outdoor)} out</td></tr>
        </table>`;
}

function sensorCard(s) {
  const card = document.createElement("div");
  card.className = "card" + (isStale(s) ? " stale" : "");
  if (isLaCrosse(s)) {
    card.innerHTML = `
          <h2></h2>
          <div class="node-meta">La Crosse</div>
          <div class="big-temp">${lacrossePrimaryText(s)}</div>
          ${lacrosseCardRows(s)}
          <div class="row"><span class="label">Last seen</span>
              <span class="val">${fmtAge(lacrossePrimaryTs(s))}</span></div>`;
  } else {
    card.innerHTML = `
        <h2></h2>
        <div class="big-temp">${
          s.temp_c === null
            ? "No reading"
            : toDisplay(s.temp_c) + " " + unitLabel()
        }</div>
        <div class="row"><span class="label">Humidity</span>
            <span class="val">${
              s.humidity === null ? "—" : s.humidity.toFixed(0) + " %"
            }</span></div>
        <div class="row"><span class="label">Last seen</span>
            <span class="val">${fmtAge(s.ts)}</span></div>`;
  }
  card.querySelector("h2").textContent = s.display_name;
  card.addEventListener("click", () => openSensorModal(s));
  return card;
}

function renderCards(sensors) {
  visibleGraphSensors = [];
  for (const type of ["indoor", "outdoor"]) {
    const el = document.getElementById("cards-" + type);
    el.innerHTML = "";
    const ordered = sensors
      .filter((s) => s.type === type)
      // Fresh first, stale last; name order within each group.
      .sort(
        (a, b) =>
          isStale(a) - isStale(b) ||
          a.display_name.localeCompare(b.display_name),
      );
    ordered.forEach((s) => el.appendChild(sensorCard(s)));
    // Preload in displayed order; cache identity is source+slug,
    // so a future sort/manual order only changes queue order.
    visibleGraphSensors.push(...ordered);
  }
}

function renderView(data) {
  const rec = document.getElementById("rec");
  rec.className = "rec " + (data.recommendation === "OPEN" ? "open" : "closed");
  document.getElementById("recommendation").textContent = data.recommendation;
  document.getElementById("seasonLine").textContent = seasonText(data);
  document.getElementById("predictionLine").textContent = predictionText(data);
  const reasonsEl = document.getElementById("reasons");
  reasonsEl.innerHTML = "";
  (data.reasons || []).forEach((r) => {
    const li = document.createElement("li");
    li.textContent = convertReason(r);
    reasonsEl.appendChild(li);
  });
  renderAverages(data.sensors || []);
  // Display together by place; averages above stay Current-only.
  renderCards([...(data.sensors || []), ...(data.lacrosse_sensors || [])]);
  if (graphPreloadReady) queueGraphPreload(visibleGraphSensors, graphOptions);
  if (modalSensor) {
    const fresh = [
      ...(data.sensors || []),
      ...(data.lacrosse_sensors || []),
    ].find(
      (s) =>
        s.slug === modalSensor.slug &&
        isLaCrosse(s) === isLaCrosse(modalSensor),
    );
    if (fresh) {
      // A status refresh must not disturb an open/loading graph.
      if (modalSensor.history_metrics_by_range)
        applyGraphAvailability(fresh, {
          history_metrics: modalSensor.history_metrics,
          history_metrics_by_range: modalSensor.history_metrics_by_range,
        });
      cachedGraphAvailability(fresh);
      modalSensor = fresh;
      document.getElementById("modalTitle").textContent =
        fresh.display_name + " — " + historyRange(modalHours).title;
      document.getElementById("modalInfo").innerHTML = isLaCrosse(fresh)
        ? lacrosseDetailRows(fresh)
        : "";
      if (modalRows) renderModalChart();
    }
  }
}

async function loadView() {
  const data = await (await fetch("/api/view")).json();
  lastView = data;
  renderView(data);
}

Chart.defaults.color = "#94a3b8";
Chart.defaults.borderColor = "#334155";

function renderChart(canvasId, rows) {
  if (charts[canvasId]) charts[canvasId].destroy();
  const temp = chartMode === "temp";
  const indoor = rows.map((r) =>
    temp ? convertTemp(r.indoor_temp_c) : r.indoor_humidity,
  );
  const outdoor = rows.map((r) =>
    temp ? convertTemp(r.outdoor_temp_c) : r.outdoor_humidity,
  );
  charts[canvasId] = new Chart(document.getElementById(canvasId), {
    type: "line",
    data: {
      labels: rows.map((r) => fmtTime(r.ts)),
      datasets: [
        {
          label: "Indoor",
          data: indoor,
          borderColor: "#38bdf8",
          backgroundColor: "rgba(56,189,248,0.12)",
          fill: true,
          tension: 0.35,
          pointRadius: 0,
          borderWidth: 2,
          spanGaps: true,
        },
        {
          label: "Outdoor",
          data: outdoor,
          borderColor: "#f59e0b",
          backgroundColor: "rgba(245,158,11,0.10)",
          fill: true,
          tension: 0.35,
          pointRadius: 0,
          borderWidth: 2,
          spanGaps: true,
        },
      ],
    },
    options: {
      responsive: true,
      interaction: { mode: "index", intersect: false },
      scales: {
        x: { ticks: { maxTicksLimit: 6 } },
        y: {
          title: { display: true, text: temp ? unitLabel() : "% RH" },
          min: temp ? undefined : 0,
          max: temp ? undefined : 100,
        },
      },
    },
  });
}

async function loadCharts() {
  for (const hours of [8, 24]) {
    const status = document.getElementById(`chart-${hours}h-status`);
    const canvas = document.getElementById(`chart-${hours}h`);
    if (!lastAverages[hours]) {
      status.textContent = "Loading graph…";
      status.hidden = false;
      canvas.hidden = true;
    }
    try {
      const rows = await fetchGraphJson(`/api/averages?hours=${hours}`);
      lastAverages[hours] = rows;
      status.hidden = true;
      canvas.hidden = false;
      renderChart(`chart-${hours}h`, rows);
    } catch (error) {
      console.error(error);
      if (!lastAverages[hours]) {
        status.textContent = "Could not load graph.";
        status.hidden = false;
        canvas.hidden = true;
      }
    }
  }
}

function rerenderCharts() {
  for (const hours of [8, 24]) {
    if (lastAverages[hours])
      renderChart(`chart-${hours}h`, lastAverages[hours]);
  }
}

document.getElementById("unitSwitch").addEventListener("change", (e) => {
  unit = e.target.checked ? "F" : "C";
  localStorage.setItem("homeclimate-unit", unit);
  applyUnitUI();
  if (lastView) renderView(lastView);
  rerenderCharts();
  renderModalChart();
});

document.getElementById("chartToggle").addEventListener("click", (e) => {
  const btn = e.target.closest("button");
  if (!btn) return;
  chartMode = btn.dataset.mode;
  document
    .querySelectorAll("#chartToggle button")
    .forEach((b) => b.classList.toggle("active", b === btn));
  rerenderCharts();

  if (modalSensor && !isLaCrosse(modalSensor))
    modalMetric = sensorDefaultMetric(
      modalSensor,
      modalRows,
      false,
      chartMode === "temp" ? "temp_c" : "humidity",
      modalHours,
    );
  renderModalChart();
});

// --- Chart modal (issue #60) ---
// Card tap: that sensor's last 24 hours. Graph card tap (mobile
// only): the averages chart, bigger. Both open a full-width
// modal; on mobile the user rotates to landscape and the chart
// grows with the screen. No forced fullscreen/orientation lock.
let modalSensor = null;
let modalHours = null;
let modalRows = null;
let modalChart = null;
let modalMetric = null;
let modalGraphRequest = 0;

const isMobile = () => window.matchMedia("(max-width: 640px)").matches;

function modalDatasets(temp) {
  if (modalSensor) {
    const indoor = modalSensor.type === "indoor";
    return [
      {
        label: modalSensor.display_name + (temp ? " " + unitLabel() : " % RH"),
        data: modalRows.map((r) => (temp ? convertTemp(r.temp_c) : r.humidity)),
        borderColor: indoor ? "#38bdf8" : "#f59e0b",
        backgroundColor: indoor
          ? "rgba(56,189,248,0.12)"
          : "rgba(245,158,11,0.10)",
        fill: true,
        tension: 0.35,
        pointRadius: 0,
        borderWidth: 2,
        spanGaps: true,
      },
    ];
  }
  return [
    {
      label: "Indoor",
      data: modalRows.map((r) =>
        temp ? convertTemp(r.indoor_temp_c) : r.indoor_humidity,
      ),
      borderColor: "#38bdf8",
      backgroundColor: "rgba(56,189,248,0.12)",
      fill: true,
      tension: 0.35,
      pointRadius: 0,
      borderWidth: 2,
      spanGaps: true,
    },
    {
      label: "Outdoor",
      data: modalRows.map((r) =>
        temp ? convertTemp(r.outdoor_temp_c) : r.outdoor_humidity,
      ),
      borderColor: "#f59e0b",
      backgroundColor: "rgba(245,158,11,0.10)",
      fill: true,
      tension: 0.35,
      pointRadius: 0,
      borderWidth: 2,
      spanGaps: true,
    },
  ];
}

function renderModalChart() {
  if (!modalRows) return;
  if (modalChart) modalChart.destroy();
  modalChart = null;
  const toggle = document.getElementById("modalMetricToggle");
  const rangeToggle = document.getElementById("modalRangeToggle");
  const empty = document.getElementById("modalGraphEmpty");
  const canvas = document.getElementById("modalChart");
  if (modalSensor) {
    // Every individual sensor gets the selector, with only the
    // metrics that have points. Battery stays admin-only, so it
    // is never a candidate here. No points at all shows the
    // empty note instead of a blank chart.
    const fields = sensorMetricFields(
      modalSensor,
      modalRows,
      false,
      modalHours,
    );
    if (!fields.includes(modalMetric))
      modalMetric = sensorDefaultMetric(
        modalSensor,
        modalRows,
        false,
        modalMetric || (chartMode === "temp" ? "temp_c" : "humidity"),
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
    return;
  }
  toggle.hidden = true;
  rangeToggle.hidden = true;
  empty.hidden = true;
  canvas.hidden = false;
  const temp = chartMode === "temp";
  modalChart = new Chart(document.getElementById("modalChart"), {
    type: "line",
    data: {
      labels: modalRows.map((r) => fmtTime(r.ts)),
      datasets: modalDatasets(temp),
    },
    options: {
      responsive: true,
      interaction: { mode: "index", intersect: false },
      scales: {
        x: { ticks: { maxTicksLimit: 8 } },
        y: {
          title: { display: true, text: temp ? unitLabel() : "% RH" },
          min: temp ? undefined : 0,
          max: temp ? undefined : 100,
        },
      },
    },
  });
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
  rangeToggle.innerHTML = sensorRangeButtons(modalHours || 24);
  rangeToggle.hidden = false;
}

async function loadSensorModalChart(sensor, chooseInitial = false) {
  const request = ++modalGraphRequest;
  modalRows = null;
  showModalGraphStatus("Loading graph…", !chooseInitial);
  try {
    // Clicking jumps the preload queue; an identical in-flight
    // preload request is shared through the cache promise.
    await loadGraphAvailability(sensor, graphOptions, true);
    if (request !== modalGraphRequest || !sameGraphSensor(modalSensor, sensor))
      return;
    applyGraphAvailability(modalSensor, {
      history_metrics: sensor.history_metrics,
      history_metrics_by_range: sensor.history_metrics_by_range,
    });
    if (chooseInitial)
      modalHours = sensorInitialHistoryHours(modalSensor, false);
    modalMetric = sensorDefaultMetric(
      modalSensor,
      null,
      false,
      modalMetric || (chartMode === "temp" ? "temp_c" : "humidity"),
      modalHours,
    );
    document.getElementById("modalTitle").textContent =
      modalSensor.display_name + " — " + historyRange(modalHours).title;
    showModalGraphStatus("Loading graph…", !chooseInitial);
    const rows = await loadGraphHistory(
      modalSensor,
      modalHours,
      graphOptions,
      true,
    );
    if (request !== modalGraphRequest || !sameGraphSensor(modalSensor, sensor))
      return;
    modalRows = rows;
    renderModalChart();
    if (chooseInitial)
      preloadSensorGraphRanges(modalSensor, graphOptions, modalHours).catch(
        console.error,
      );
  } catch (error) {
    console.error(error);
    if (request === modalGraphRequest && sameGraphSensor(modalSensor, sensor))
      showModalGraphStatus("Could not load graph.", !chooseInitial);
  }
}

async function openSensorModal(sensor) {
  modalSensor = sensor;
  cachedGraphAvailability(sensor);
  modalHours = sensor.history_metrics_by_range
    ? sensorInitialHistoryHours(sensor, false)
    : 24;
  modalRows = null;
  modalMetric = isLaCrosse(sensor)
    ? null
    : chartMode === "temp"
      ? "temp_c"
      : "humidity";
  document.getElementById("modalInfo").innerHTML = isLaCrosse(sensor)
    ? lacrosseDetailRows(sensor)
    : "";
  document.getElementById("modalTitle").textContent =
    sensor.display_name + " — " + historyRange(modalHours).title;
  document.getElementById("sensorModal").hidden = false;
  await loadSensorModalChart(sensor, true);
}

async function openAveragesModal(hours) {
  modalSensor = null;
  modalMetric = null;
  modalHours = hours;
  modalRows = lastAverages[hours] || null;
  document.getElementById("modalInfo").innerHTML = "";
  document.getElementById("modalTitle").textContent =
    `Average indoor vs outdoor — last ${hours} hours`;
  document.getElementById("sensorModal").hidden = false;
  if (modalRows) {
    renderModalChart();
    return;
  }
  const request = ++modalGraphRequest;
  showModalGraphStatus("Loading graph…");
  document.getElementById("modalRangeToggle").hidden = true;
  await loadCharts();
  if (request !== modalGraphRequest || modalSensor) return;
  modalRows = lastAverages[hours] || null;
  if (modalRows) renderModalChart();
  else showModalGraphStatus("Could not load graph.");
}

function closeSensorModal() {
  document.getElementById("sensorModal").hidden = true;
  modalGraphRequest++;
  modalSensor = null;
  modalHours = null;
  modalRows = null;
  modalMetric = null;
}

document
  .getElementById("modalRangeToggle")
  .addEventListener("click", async (e) => {
    const btn = e.target.closest("button");
    if (!btn || !modalSensor) return;
    modalHours = Number(btn.dataset.hours);
    document.getElementById("modalTitle").textContent =
      modalSensor.display_name + " — " + historyRange(modalHours).title;
    await loadSensorModalChart(modalSensor);
  });

document.getElementById("modalMetricToggle").addEventListener("click", (e) => {
  const btn = e.target.closest("button");
  if (!btn || !modalSensor) return;
  modalMetric = btn.dataset.metric;
  renderModalChart();
});

document
  .getElementById("modalClose")
  .addEventListener("click", closeSensorModal);

document.getElementById("sensorModal").addEventListener("click", (e) => {
  if (e.target.id === "sensorModal") closeSensorModal();
});

// Graph cards: tap for the bigger chart, mobile only.
for (const hours of [8, 24]) {
  document
    .getElementById(`chart-${hours}h`)
    .closest(".chart-card")
    .addEventListener("click", () => {
      if (isMobile()) openAveragesModal(hours);
    });
}

function applyCardsUI() {
  document.getElementById("cardsSwitch").checked = showCards;
  document.getElementById("labelCards").classList.toggle("active", showCards);
  document.getElementById("nodeColumns").hidden = !showCards;
}

document.getElementById("cardsSwitch").addEventListener("change", (e) => {
  showCards = e.target.checked;
  localStorage.setItem("homeclimate-cards", showCards ? "on" : "off");
  applyCardsUI();
});

applyUnitUI();
applyCardsUI();
// Cards/recommendation first, visible averages graphs second,
// individual graph preload only after both have had their turn.
loadView()
  .then(() => loadCharts())
  .catch(console.error)
  .finally(() => {
    graphPreloadReady = true;
    queueGraphPreload(visibleGraphSensors, graphOptions);
  });
setInterval(() => loadView().catch(console.error), 60 * 1000);
setInterval(() => loadCharts().catch(console.error), 5 * 60 * 1000);
