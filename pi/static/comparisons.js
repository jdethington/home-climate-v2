"use strict";

// Admin Comparisons page (#68, Module 5). Current is official;
// the candidate is observational only. The API summarizes the
// full five-minute snapshot range and downsamples chart points,
// so this file only renders bounded data.
let comparisonData = null;
let comparisonId = "";
let comparisonHours = 24;
let comparisonMetric = "temperature";
let comparisonUnit = localStorage.getItem("homeclimate-unit") || "F";
let timelineChart = null;
let metricChart = null;
let comparisonRequest = 0;

function escapeHtml(value) {
  return String(value ?? "")
    .replaceAll("&", "&amp;")
    .replaceAll("<", "&lt;")
    .replaceAll(">", "&gt;")
    .replaceAll('"', "&quot;")
    .replaceAll("'", "&#39;");
}

function applyComparisonUnit() {
  document.getElementById("unitSwitch").checked = comparisonUnit === "F";
  document
    .getElementById("labelC")
    .classList.toggle("active", comparisonUnit === "C");
  document
    .getElementById("labelF")
    .classList.toggle("active", comparisonUnit === "F");
}

function displayTemp(celsius) {
  if (celsius === null || celsius === undefined) return null;
  return comparisonUnit === "F" ? celsius * 1.8 + 32 : celsius;
}

function displayDifference(celsius) {
  if (celsius === null || celsius === undefined) return null;
  return comparisonUnit === "F" ? celsius * 1.8 : celsius;
}

function formatTemp(celsius) {
  const value = displayTemp(celsius);
  return value === null ? "—" : `${value.toFixed(1)}°${comparisonUnit}`;
}

function formatDifference(celsius) {
  const value = displayDifference(celsius);
  if (value === null) return "—";
  const sign = value > 0 ? "+" : "";
  return `${sign}${value.toFixed(1)}°${comparisonUnit}`;
}

function formatPercent(value) {
  return value === null || value === undefined ? "—" : `${value.toFixed(1)}%`;
}

function formatDuration(minutes) {
  if (!minutes) return "0 min";
  const days = Math.floor(minutes / 1440);
  const hours = Math.floor((minutes % 1440) / 60);
  const mins = minutes % 60;
  const parts = [];
  if (days) parts.push(`${days}d`);
  if (hours) parts.push(`${hours}h`);
  if (mins || !parts.length) parts.push(`${mins}m`);
  return parts.join(" ");
}

function formatTime(value, withDate = false) {
  const date = new Date(value);
  if (Number.isNaN(date.getTime())) return "—";
  const options = { hour: "numeric", minute: "2-digit" };
  if (withDate) {
    options.month = "short";
    options.day = "numeric";
  }
  return date.toLocaleString([], options);
}

function directionLabel(direction) {
  if (!direction) return "No direction";
  return direction.replaceAll("_", " ");
}

function sideCard(label, side, latest) {
  if (!side) {
    return `<article class="card comparison-side">
      <h2>${escapeHtml(label)}</h2>
      <p class="phase-note">No snapshot yet.</p>
    </article>`;
  }
  const state = side.state || "CLOSED";
  const reasons = (side.reasons || [])
    .map((reason) => `<li>${escapeHtml(reason)}</li>`)
    .join("");
  const zoneRow = (name, zone) => `
    <div class="row"><span class="label">${name} temp</span>
      <span class="val">${formatTemp(zone.temp_c)}</span></div>
    <div class="row"><span class="label">${name} dew point</span>
      <span class="val">${formatTemp(zone.dewpoint_c)}</span></div>
    <div class="row"><span class="label">${name} humidity</span>
      <span class="val">${
        zone.humidity === null || zone.humidity === undefined
          ? "—"
          : `${Math.round(zone.humidity)}%`
      }</span></div>
    <div class="row"><span class="label">${name} sensors</span>
      <span class="val">${zone.sensor_count}</span></div>`;
  return `<article class="card comparison-side ${state.toLowerCase()}">
    <h2>${escapeHtml(label)}</h2>
    <p class="comparison-verdict">${escapeHtml(state)}</p>
    <div class="row"><span class="label">Direction</span>
      <span class="val">${escapeHtml(directionLabel(side.direction))}</span></div>
    <div class="row"><span class="label">Season</span>
      <span class="val">${escapeHtml(latest.season || "—")}</span></div>
    ${zoneRow("Indoor", side.indoor)}
    ${zoneRow("Outdoor", side.outdoor)}
    ${
      reasons
        ? `<ul class="reasons-list">${reasons}</ul>`
        : '<p class="phase-note">No reasons stored.</p>'
    }
  </article>`;
}

function renderLatest(data) {
  const definition = data.definition || {};
  const latest = data.latest;
  if (latest && data.live) {
    for (const [side, live] of [
      ["baseline", data.live.a],
      ["candidate", data.live.b],
    ]) {
      latest[side].indoor = live?.indoor || null;
      latest[side].outdoor = live?.outdoor || null;
    }
  }
  const a = latest?.baseline || {};
  const b = latest?.candidate || {};
  const row = (label, va, vb) =>
    `<div class="row"><span class="label">${label}</span>
      <span class="val">${va}</span><span class="val">${vb}</span></div>`;
  const zone = (name, za, zb) =>
    row(`${name} temp`, formatTemp(za?.temp_c), formatTemp(zb?.temp_c)) +
    row(
      `${name} dew point`,
      formatTemp(za?.dewpoint_c),
      formatTemp(zb?.dewpoint_c),
    ) +
    row(
      `${name} humidity`,
      za?.humidity == null ? "—" : `${Math.round(za.humidity)}%`,
      zb?.humidity == null ? "—" : `${Math.round(zb.humidity)}%`,
    ) +
    row(`${name} sensors`, za?.sensor_count ?? "—", zb?.sensor_count ?? "—");
  document.getElementById("comparisonLatest").innerHTML =
    `<article class="card comparison-snapshot">
      ${row(
        "",
        `<strong class="comparison-side-label">Side A</strong>`,
        `<strong class="comparison-side-label">Side B</strong>`,
      )}
      ${row(
        "Verdict",
        `<strong class="comparison-verdict-${(a.state || "").toLowerCase()}">${escapeHtml(a.state || "—")}</strong>`,
        `<strong class="comparison-verdict-${(b.state || "").toLowerCase()}">${escapeHtml(b.state || "—")}</strong>`,
      )}
      ${row(
        "Direction",
        escapeHtml(directionLabel(a.direction)),
        escapeHtml(directionLabel(b.direction)),
      )}
      ${row(
        "Season",
        escapeHtml(latest?.season || "—"),
        escapeHtml(latest?.season || "—"),
      )}
      ${zone("Indoor", a.indoor, b.indoor)}
      ${zone("Outdoor", a.outdoor, b.outdoor)}
    </article>`;
}

function renderSummary(data) {
  if (true) {
    const diffs = (data.points || [])
      .map((p) => p.indoor_temp_diff_c ?? p.outdoor_temp_diff_c)
      .filter((v) => v !== null && v !== undefined);
    const avg = diffs.length
      ? diffs.reduce((a, b) => a + b, 0) / diffs.length
      : null;
    const cards = [
      ["Average difference", formatDifference(avg), "Side A − Side B"],
      [
        "High difference",
        formatDifference(diffs.length ? Math.max(...diffs) : null),
        "",
      ],
      [
        "Low difference",
        formatDifference(diffs.length ? Math.min(...diffs) : null),
        "",
      ],
      [
        "Coverage",
        formatPercent(data.summary.coverage_percent),
        `${data.summary.observed_buckets} snapshots`,
      ],
      ["Missing", formatDuration(data.summary.unknown_minutes), "unknown"],
    ];
    document.getElementById("comparisonSummary").innerHTML = cards
      .map(
        ([label, value, note]) => `<article class="card stat">
      <h3>${label}</h3><p class="stat-value">${value}</p>
      <p class="phase-note">${note}</p></article>`,
      )
      .join("");
    return;
  }
  const summary = data.summary;
  const definition = data.definition || {};
  const cards = [
    [
      "Agreement",
      formatPercent(summary.agreement_percent),
      `${formatDuration(summary.agreement_minutes)} observed`,
    ],
    [
      "Disagreement",
      formatDuration(summary.disagreement_minutes),
      formatPercent(summary.disagreement_percent),
    ],
    [
      "Coverage",
      formatPercent(summary.coverage_percent),
      `${summary.observed_buckets} of ${summary.expected_buckets} snapshots`,
    ],
    ["Unknown", formatDuration(summary.unknown_minutes), "missing snapshots"],
    [
      `${definition.baseline_label || "Baseline"} OPEN`,
      formatPercent(summary.baseline_open_percent),
      formatDuration(summary.baseline_open_minutes),
    ],
    [
      `${definition.candidate_label || "Candidate"} OPEN`,
      formatPercent(summary.candidate_open_percent),
      formatDuration(summary.candidate_open_minutes),
    ],
    [
      "Indoor temp difference",
      formatDifference(summary.average_indoor_temp_diff_c),
      "candidate − baseline average",
    ],
    [
      "Outdoor temp difference",
      formatDifference(summary.average_outdoor_temp_diff_c),
      "candidate − baseline average",
    ],
  ];
  document.getElementById("comparisonSummary").innerHTML = cards
    .map(
      ([label, value, note]) => `<div class="stat">
        <div class="num">${escapeHtml(value)}</div>
        <div class="lbl">${escapeHtml(label)} · ${escapeHtml(note)}</div>
        </div>`,
    )
    .join("");
}

function chartLabels(points) {
  return points.map((point) => {
    const date = new Date(point.ts);
    if (comparisonHours > 24)
      return date.toLocaleString([], { month: "short", day: "numeric" });
    return date.toLocaleString([], { hour: "numeric" });
  });
}

function chartOptions(yTitle, min, max) {
  return {
    responsive: true,
    interaction: { mode: "index", intersect: false },
    plugins: {
      legend: { labels: { color: "#e2e8f0", boxWidth: 10, boxHeight: 10 } },
    },
    scales: {
      x: {
        ticks: {
          color: "#94a3b8",
          autoSkip: false,
          maxRotation: 0,
          minRotation: 0,
          callback(value, index) {
            const step =
              { 4: 12, 8: 24, 24: 48, 168: 48, 720: 40 }[comparisonHours] || 48;
            return index % step === 0 ? this.getLabelForValue(value) : "";
          },
        },
        grid: {
          color(context) {
            const step =
              { 4: 12, 8: 24, 24: 48, 168: 48, 720: 40 }[comparisonHours] || 48;
            if (context.index % step === 0) return "rgba(148, 163, 184, 0.35)";
            if (context.index % (step / 4) === 0)
              return "rgba(148, 163, 184, 0.12)";
            return "rgba(0, 0, 0, 0)";
          },
        },
      },
      y: {
        min,
        max,
        title: { display: true, text: yTitle, color: "#94a3b8" },
        ticks: { color: "#94a3b8" },
        grid: { color: "rgba(148, 163, 184, 0.15)" },
      },
    },
  };
}

function renderTimeline(data) {
  const definition = data.definition || {};
  const bucket = data.chart_bucket_minutes;
  document.getElementById("comparisonTimelineNote").textContent =
    bucket === 5
      ? "Each point is one five-minute snapshot: 1 = OPEN, 0 = CLOSED. Gaps are unknown."
      : `Each point is the OPEN share of observed snapshots in a ${bucket}-minute bucket. Gaps are unknown.`;
  if (timelineChart) timelineChart.destroy();
  timelineChart = new Chart(
    document.getElementById("comparisonTimelineChart"),
    {
      type: "line",
      data: {
        labels: chartLabels(data.points),
        datasets: [
          {
            label:
              comparisonMode === "individual"
                ? "Side A"
                : definition.baseline_label || "Baseline",
            data: data.points.map((point) => point.baseline_open_fraction),
            borderColor: "#38bdf8",
            backgroundColor: "#38bdf8",
            stepped: bucket === 5,
            spanGaps: false,
            pointRadius: 0,
            borderWidth: 2,
          },
          {
            label:
              comparisonMode === "individual"
                ? "Side B"
                : definition.candidate_label || "Candidate",
            data: data.points.map((point) => point.candidate_open_fraction),
            borderColor: "#f59e0b",
            backgroundColor: "#f59e0b",
            stepped: bucket === 5,
            spanGaps: false,
            pointRadius: 0,
            borderWidth: 2,
          },
        ],
      },
      options: chartOptions("OPEN share", 0, 1),
    },
  );
}

function metricDatasets(data) {
  const definition = data.definition || {};
  const baseline =
    comparisonMode === "individual"
      ? "A"
      : definition.baseline_label || "Baseline";
  const candidate =
    comparisonMode === "individual"
      ? "B"
      : definition.candidate_label || "Candidate";
  if (comparisonMetric === "difference") {
    return {
      note: "Candidate minus baseline temperature. Positive means the candidate average is warmer.",
      title: `Difference °${comparisonUnit}`,
      datasets: [
        ["Indoor", "indoor_temp_diff_c", "#38bdf8"],
        ["Outdoor", "outdoor_temp_diff_c", "#f59e0b"],
      ]
        .map(([label, field, color]) => ({
          label,
          data: data.points.map((point) => displayDifference(point[field])),
          borderColor: color,
          backgroundColor: color,
          spanGaps: false,
          pointRadius: 0,
          borderWidth: 2,
        }))
        .filter((d) => d.data.some((v) => v !== null)),
    };
  }
  const field = comparisonMetric === "dewpoint" ? "dewpoint_c" : "temp_c";
  return {
    note:
      comparisonMetric === "dewpoint"
        ? "Indoor and outdoor dew-point averages for both verdicts."
        : "Indoor and outdoor temperature averages for both verdicts.",
    title: `°${comparisonUnit}`,
    datasets: [
      [`${baseline} indoor`, `baseline_indoor_${field}`, "#38bdf8"],
      [`${candidate} indoor`, `candidate_indoor_${field}`, "#4ade80"],
      [`${baseline} outdoor`, `baseline_outdoor_${field}`, "#f59e0b"],
      [`${candidate} outdoor`, `candidate_outdoor_${field}`, "#f87171"],
    ]
      .map(([label, key, color]) => ({
        label,
        data: data.points.map((point) => displayTemp(point[key])),
        borderColor: color,
        backgroundColor: color,
        spanGaps: false,
        pointRadius: 0,
        borderWidth: 2,
      }))
      .filter((d) => d.data.some((v) => v !== null)),
  };
}

function renderMetricChart(data) {
  const chart = metricDatasets(data);
  document.getElementById("comparisonMetricNote").textContent = chart.note;
  if (metricChart) metricChart.destroy();
  metricChart = new Chart(document.getElementById("comparisonMetricChart"), {
    type: "line",
    data: { labels: chartLabels(data.points), datasets: chart.datasets },
    options: chartOptions(chart.title),
  });
}

function renderDisagreements(data) {
  const result = data.disagreements;
  const definition = data.definition || {};
  const note = document.getElementById("comparisonDisagreementNote");
  if (!result.total) {
    note.textContent = "No disagreement periods in this range.";
    document.getElementById("comparisonDisagreements").innerHTML = "";
    return;
  }
  note.textContent = result.truncated
    ? `Showing the ${result.returned} most recent of ${result.total} disagreement periods.`
    : `${result.total} disagreement period${result.total === 1 ? "" : "s"} in this range, most recent first.`;
  document.getElementById("comparisonDisagreements").innerHTML = result.periods
    .map((period) => {
      const end = new Date(period.end_ts);
      end.setMinutes(end.getMinutes() + 5);
      const reasons = (label, values) =>
        values.length
          ? `<p><strong>${escapeHtml(label)}:</strong> ${values.map(escapeHtml).join(" ")}</p>`
          : "";
      return `<article class="card comparison-disagreement">
        <h3>${formatTime(period.start_ts, true)} – ${formatTime(end.toISOString(), true)}
          · ${formatDuration(period.minutes)}</h3>
        <p>${escapeHtml(definition.baseline_label || "Baseline")}
          ${escapeHtml(period.baseline_state)}
          (${escapeHtml(directionLabel(period.baseline_direction))}) ·
          ${escapeHtml(definition.candidate_label || "Candidate")}
          ${escapeHtml(period.candidate_state)}
          (${escapeHtml(directionLabel(period.candidate_direction))})</p>
        ${reasons(definition.baseline_label || "Baseline", period.baseline_reasons)}
        ${reasons(definition.candidate_label || "Candidate", period.candidate_reasons)}
      </article>`;
    })
    .join("");
}

function renderComparison(data) {
  comparisonData = data;
  renderComparisonGroups(data.groups);
  renderComparisonSensors(data);
  const individual = comparisonMode === "individual";
  document.getElementById("comparisonSummaryTitle").textContent = "Differences";
  document.getElementById("comparisonMetricTitle").textContent =
    "Sensor averages";
  document.getElementById("comparisonTimelineSection").hidden = true;
  document.getElementById("comparisonDisagreementSection").hidden = true;
  if (data.definition) {
    comparisonId = data.definition.id;
    const names = {
      nodes: "Sensor nodes",
      ecobee: "Ecobee",
      lacrosse: "La Crosse",
    };
    const sideLabel = (side) => side.toUpperCase();
    data.definition.baseline_label = sideLabel("a");
    data.definition.candidate_label = sideLabel("b");
    document.getElementById("comparisonDescription").textContent =
      data.definition.description || "";
  }
  document
    .querySelectorAll("#comparisonRangeToggle button")
    .forEach((button) => {
      button.classList.toggle(
        "active",
        Number(button.dataset.hours) === comparisonHours,
      );
    });
  renderLatest(data);
  renderSummary(data);
  renderTimeline(data);
  renderMetricChart(data);
  renderDisagreements(data);
  const latestText = data.latest
    ? `Latest snapshot ${formatTime(data.latest.ts, true)}.`
    : "No snapshots yet; the first five-minute bucket will appear here.";
  document.getElementById("comparisonStatus").textContent =
    `${latestText} Official recommendation is Settings source groups; comparisons never send alerts.`;
}

async function loadComparison() {
  const request = ++comparisonRequest;
  const status = document.getElementById("comparisonStatus");
  status.textContent = "Loading comparison…";
  const params = new URLSearchParams({ hours: String(comparisonHours) });
  if (comparisonId) params.set("comparison", comparisonId);
  try {
    const response = await fetch(`/api/comparisons?${params}`);
    const data = await response.json();
    if (!response.ok || !data.ok) {
      throw new Error(data.error || "comparison unavailable");
    }
    if (request !== comparisonRequest) return;
    renderComparison(data);
  } catch (error) {
    if (request !== comparisonRequest) return;
    console.error(error);
    status.textContent = "Could not load comparison. Try Refresh.";
  }
}

document.getElementById("hamburger").addEventListener("click", () => {
  document.getElementById("mainNav").classList.toggle("open");
});

document.getElementById("unitSwitch").addEventListener("change", (event) => {
  comparisonUnit = event.target.checked ? "F" : "C";
  localStorage.setItem("homeclimate-unit", comparisonUnit);
  applyComparisonUnit();
  if (comparisonData) renderComparison(comparisonData);
});

document.querySelectorAll("#comparisonRangeToggle button").forEach((button) => {
  button.addEventListener("click", () => {
    comparisonHours = Number(button.dataset.hours);
    loadComparison();
  });
});

document
  .querySelectorAll("#comparisonMetricToggle button")
  .forEach((button) => {
    button.addEventListener("click", () => {
      comparisonMetric = button.dataset.metric;
      document
        .querySelectorAll("#comparisonMetricToggle button")
        .forEach((item) => item.classList.toggle("active", item === button));
      if (comparisonData) renderMetricChart(comparisonData);
    });
  });

document
  .getElementById("comparisonRefresh")
  .addEventListener("click", loadComparison);

applyComparisonUnit();
loadComparison();
setInterval(loadComparison, 5 * 60 * 1000);

function renderComparisonGroups(groups) {
  if (!groups) return;
  document.querySelectorAll("[data-group]").forEach((box) => {
    box.checked = groups[box.dataset.group] === true;
  });
}

async function saveComparisonGroups() {
  const groups = {};
  document.querySelectorAll("[data-group]").forEach((box) => {
    groups[box.dataset.group] = box.checked;
  });
  const response = await fetch("/api/comparisons/groups", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(groups),
  });
  const data = await response.json();
  document.getElementById("comparisonStatus").textContent = response.ok
    ? "Groups saved."
    : data.error;
  if (response.ok) {
    renderComparisonGroups(data.groups);
    loadComparison();
  }
}

document
  .getElementById("comparisonGroupsSave")
  ?.addEventListener("click", saveComparisonGroups);

let comparisonMode = "group";

function renderComparisonSensors(data) {
  comparisonMode = data?.mode || "group";
  const groupsEl = document.getElementById("comparisonGroups");
  if (groupsEl) groupsEl.hidden = comparisonMode !== "group";
  const individualEl = document.getElementById("comparisonIndividual");
  if (individualEl) individualEl.hidden = comparisonMode !== "individual";
  document
    .querySelectorAll("[data-mode]")
    .forEach((b) =>
      b.classList.toggle("active", b.dataset.mode === comparisonMode),
    );
  for (const side of ["a", "b"]) {
    for (const zone of ["indoor", "outdoor"]) {
      const box = document.getElementById(
        `sensors${side.toUpperCase()}${zone[0].toUpperCase()}${zone.slice(1)}`,
      );
      if (!box) continue;
      box.innerHTML = (data.sensors || [])
        .filter((s) => s.type === zone)
        .map(
          (s) => `<label><input type="checkbox" data-side="${side}"
          value="${escapeHtml(s.node_id)}"
          ${
            s[`selected_${side}`] ||
            localStorage.getItem(`comparison-check-${side}-${s.node_id}`) ===
              "1"
              ? "checked"
              : ""
          }> ${escapeHtml(s.name)}</label>`,
        )
        .join("");
    }
  }
  for (const side of ["a", "b"]) {
    const zone = localStorage.getItem(`comparison-zone-${side}`) || "indoor";
    document
      .querySelector(`[data-side-zone="${side}"] button[data-zone="${zone}"]`)
      ?.click();
  }
  document
    .querySelectorAll("#comparisonIndividual input[type=checkbox]")
    .forEach((input) =>
      input.addEventListener("change", () =>
        localStorage.setItem(
          `comparison-check-${input.dataset.side}-${input.value}`,
          input.checked ? "1" : "0",
        ),
      ),
    );
}

async function saveComparisonSensors(mode, validate = false) {
  const chosen = (side) => {
    const zone =
      document.querySelector(`[data-side-zone="${side}"] button.active`)
        ?.dataset.zone || "indoor";
    const box = document.getElementById(
      `side${side.toUpperCase()}${zone[0].toUpperCase()}${zone.slice(1)}`,
    );
    return [...box.querySelectorAll("input:checked")].map(
      (input) => input.value,
    );
  };
  const response = await fetch("/api/comparisons/individual", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({
      mode,
      a_sensors: chosen("a"),
      b_sensors: chosen("b"),
    }),
  });
  const data = await response.json();
  document.getElementById("comparisonStatus").textContent = response.ok
    ? "Sensors saved."
    : data.error || "Save failed.";
  if (response.ok) loadComparison();
}

document.querySelectorAll("[data-mode]").forEach((button) =>
  button.addEventListener("click", () => {
    comparisonMode = button.dataset.mode;
    document.getElementById("comparisonGroups").hidden =
      comparisonMode !== "group";
    document.getElementById("comparisonIndividual").hidden =
      comparisonMode !== "individual";
    document
      .querySelectorAll("[data-mode]")
      .forEach((b) =>
        b.classList.toggle("active", b.dataset.mode === comparisonMode),
      );
    saveComparisonSensors(comparisonMode);
  }),
);
document
  .getElementById("comparisonSensorsSave")
  ?.addEventListener("click", () => saveComparisonSensors("individual", true));

document.querySelectorAll("[data-side-zone]").forEach((toggle) => {
  toggle.querySelectorAll("button").forEach((button) =>
    button.addEventListener("click", () => {
      const side = toggle.dataset.sideZone.toUpperCase();
      const zone = button.dataset.zone;
      toggle
        .querySelectorAll("button")
        .forEach((b) => b.classList.toggle("active", b === button));
      localStorage.setItem(`comparison-zone-${toggle.dataset.sideZone}`, zone);
      for (const z of ["Indoor", "Outdoor"]) {
        const box = document.getElementById(`side${side}${z}`);
        box.hidden = z.toLowerCase() !== zone;
      }
    }),
  );
});
