// Shared La Crosse card formatting (issue #68, Module 3A).
// Cloud sensors arrive in their own API list, never in the Current
// sensors list, so they cannot enter averages, health, firmware,
// or the recommendation. Each field has its own timestamp: fresh
// wind must not make an old temperature look fresh.

const isLaCrosse = (s) => s.source === "lacrosse";
const lacrossePrimaryTs = (s) =>
  s.fields.includes("temp_c") ? s.temp_c_ts : s.rain_value_ts;
const escapeHtml = (text) =>
  String(text).replace(
    /[&<>"']/g,
    (c) =>
      ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" })[
        c
      ],
  );

function lacrosseSensorText(s) {
  // The stored type keeps the full cloud model; cards use a short
  // label so the Sensor row stays on one line.
  const model = (s.sensor_type || "").replace(/^lacrosse\s+/i, "").trim();
  if (!model) return "La Crosse";
  if (model === "Weather Station Display") return "Weather display";
  if (model === "Temperature and Humidity Sensor") return "Temp/humidity";
  return model;
}

function rainText(s) {
  // Raw value and reported unit only: rain semantics are unproved,
  // so converting or renaming the unit would invent data.
  return s.rain_value === null
    ? "No reading"
    : `${s.rain_value} ${escapeHtml(s.rain_unit || "")}`.trim();
}

function lacrossePrimaryText(s) {
  if (!s.fields.includes("temp_c")) return rainText(s);
  return s.temp_c === null
    ? "No reading"
    : toDisplay(s.temp_c) + " " + unitLabel();
}

function pressureText(value) {
  if (value === null) return "—";
  return unit === "F"
    ? (value * 0.029529983071445).toFixed(2) + " inHg"
    : value.toFixed(0) + " mbar";
}

function windSpeedText(value) {
  if (value === null) return "—";
  return unit === "F"
    ? (value * 0.621371192237334).toFixed(1) + " mph"
    : value.toFixed(1) + " km/h";
}

function headingText(value) {
  if (value === null) return "—";
  const points = ["N", "NE", "E", "SE", "S", "SW", "W", "NW"];
  return `${points[Math.round(value / 45) % 8]} (${value.toFixed(0)}°)`;
}

function lacrosseFieldText(s, field) {
  if (field === "temp_c")
    return s.temp_c === null ? "—" : toDisplay(s.temp_c) + " " + unitLabel();
  if (field === "humidity")
    return s.humidity === null ? "—" : s.humidity.toFixed(0) + " %";
  if (field === "pressure_mbar") return pressureText(s.pressure_mbar);
  if (field === "wind_speed_kmh") return windSpeedText(s.wind_speed_kmh);
  if (field === "wind_heading_deg") return headingText(s.wind_heading_deg);
  return rainText(s);
}

function lacrosseRow(label, value) {
  return `<div class="row"><span class="label">${label}</span>
      <span class="val">${value}</span></div>`;
}

function lacrosseCardRows(s) {
  let rows = "";
  if (s.fields.includes("humidity")) {
    const age =
      s.humidity_ts && s.humidity_ts !== s.temp_c_ts
        ? " · " + fmtAge(s.humidity_ts)
        : "";
    rows += lacrosseRow("Humidity", lacrosseFieldText(s, "humidity") + age);
  }
  if (s.fields.includes("pressure_mbar"))
    rows += lacrosseRow("Pressure", pressureText(s.pressure_mbar));
  if (s.fields.includes("wind_speed_kmh")) {
    // Direction joins the speed only when both came from the same
    // timestamp; the modal still shows each field separately.
    const direction =
      s.wind_heading_deg_ts && s.wind_heading_deg_ts === s.wind_speed_kmh_ts
        ? " " + headingText(s.wind_heading_deg)
        : "";
    rows += lacrosseRow("Wind", windSpeedText(s.wind_speed_kmh) + direction);
  }
  return rows;
}

function lacrosseDewPointC(tc, rh) {
  if (tc === null || rh === null || rh <= 0) return null;
  const a = 17.271,
    b = 237.7;
  const gamma = (a * tc) / (b + tc) + Math.log(rh / 100);
  return (b * gamma) / (a - gamma);
}

function lacrosseDetailRows(s) {
  const labels = {
    temp_c: "Temperature",
    humidity: "Humidity",
    pressure_mbar: "Pressure",
    wind_speed_kmh: "Wind speed",
    wind_heading_deg: "Wind direction",
    rain_value: "Rain",
  };
  if (!s.ts) return `<p class="phase-note">No reading yet.</p>`;
  let rows = s.fields
    .map((field) =>
      lacrosseRow(
        labels[field],
        lacrosseFieldText(s, field) +
          (s[field + "_ts"] ? " · " + fmtAge(s[field + "_ts"]) : ""),
      ),
    )
    .join("");
  // A card-local dew point only when temperature and humidity were
  // measured together. It never feeds the Current recommendation.
  if (s.temp_c_ts && s.temp_c_ts === s.humidity_ts) {
    const dew = lacrosseDewPointC(s.temp_c, s.humidity);
    if (dew !== null)
      rows += lacrosseRow("Dew point", toDisplay(dew) + " " + unitLabel());
  }
  return (
    rows +
    `<p class="phase-note">La Crosse comparison input. Not included
      in the current averages or recommendation.</p>`
  );
}

// --- History charts (issue #68, Module 3B-3C) ---
// One metric at a time: temperature, pressure, wind, heading, and
// rain do not share a scale, and a metric selector keeps the modal
// readable on a phone. The °F/°C toggle keeps switching pressure
// and wind units with it, matching the cards. Individual sensors
// get 1/7/30-day ranges while averages keep 8/24 hours
const SENSOR_METRICS = {
  temp_c: { label: "Temperature", short: "Temp" },
  humidity: { label: "Humidity", short: "Humidity" },
  pressure_mbar: { label: "Pressure", short: "Pressure" },
  wind_speed_kmh: { label: "Wind speed", short: "Wind" },
  wind_heading_deg: { label: "Wind direction", short: "Direction" },
  rain_value: { label: "Rain", short: "Rain" },
  batt_v: { label: "Battery voltage", short: "Battery V" },
  battery_percent: { label: "Battery", short: "Battery %" },
};

const COMPASS_POINTS = ["N", "NE", "E", "SE", "S", "SW", "W", "NW", "N"];

const HISTORY_RANGES = [
  { hours: 24, label: "1 DAY", title: "last 1 day", bucket: "10-min" },
  { hours: 168, label: "7 DAY", title: "last 7 days", bucket: "1h" },
  { hours: 720, label: "30 DAY", title: "last 30 days", bucket: "6h" },
];

function historyRange(hours) {
  return (
    HISTORY_RANGES.find((range) => range.hours === hours) || HISTORY_RANGES[0]
  );
}

function sensorRangeButtons(hours) {
  return HISTORY_RANGES.map(
    (range) =>
      `<button data-hours="${range.hours}" class="${
        range.hours === hours ? "active" : ""
      }">${range.label}</button>`,
  ).join("");
}

function sensorHistoryMetrics(sensor, hours) {
  const byRange = sensor.history_metrics_by_range;
  if (byRange) return byRange[String(hours)] || [];
  return hours === 24 ? sensor.history_metrics || [] : [];
}

function sensorInitialHistoryHours(sensor, includeBattery) {
  // Open on the shortest range that actually has graph data.
  // A sensor with only older readings therefore opens on 7 or
  // 30 days instead of an empty 1-day chart; no data at all
  // still opens on 1 day with the range buttons usable.
  for (const range of HISTORY_RANGES) {
    if (sensorMetricFields(sensor, null, includeBattery, range.hours).length)
      return range.hours;
  }
  return 24;
}

// --- Graph preload/cache (#68, Module 3E) ---
// Cards render before any graph work. After the visible page is
// ready, each page queues its visible sensors here: availability
// first, then the default-range history, one sensor at a time so
// preloads do not compete with each other on the Pi. Opening a
// card removes that sensor from the queue and fetches it now;
// an identical in-flight request is shared instead of duplicated.
// Cache keys use stable source + slug identity, never card
// position, so future sorting/manual order cannot invalidate
// loaded graphs. Entries are reused for five minutes, matching
// the public averages refresh cadence; 7/30-day histories are
// cached only after someone asks for them.
const GRAPH_CACHE_TTL_MS = 5 * 60 * 1000;
const graphAvailabilityCache = new Map();
const graphHistoryCache = new Map();
let graphPreloadQueue = [];
let graphPreloadRunning = false;

function graphSensorKey(sensor) {
  return `${isLaCrosse(sensor) ? "lacrosse" : "current"}:${sensor.slug}`;
}

function sameGraphSensor(a, b) {
  return Boolean(a && b && graphSensorKey(a) === graphSensorKey(b));
}

function graphCacheValue(cache, key) {
  const entry = cache.get(key);
  if (!entry || entry.value === undefined) return null;
  if (entry.expiresAt <= Date.now()) {
    cache.delete(key);
    return null;
  }
  return entry.value;
}

async function fetchGraphJson(url) {
  const response = await fetch(url);
  if (!response.ok) throw new Error(`Graph request failed: ${response.status}`);
  const data = await response.json();
  if (data && data.ok === false)
    throw new Error(data.error || "Graph request failed");
  return data;
}

function removeFromGraphPreloadQueue(sensor) {
  const key = graphSensorKey(sensor);
  graphPreloadQueue = graphPreloadQueue.filter(
    (item) => graphSensorKey(item.sensor) !== key,
  );
}

function applyGraphAvailability(sensor, data) {
  sensor.history_metrics = data.history_metrics || [];
  sensor.history_metrics_by_range = data.history_metrics_by_range || {};
  return data;
}

function cachedGraphAvailability(sensor) {
  const data = graphCacheValue(graphAvailabilityCache, graphSensorKey(sensor));
  return data ? applyGraphAvailability(sensor, data) : null;
}

function cachedGraphHistory(sensor, hours) {
  return graphCacheValue(
    graphHistoryCache,
    `${graphSensorKey(sensor)}:${hours}`,
  );
}

async function loadGraphAvailability(sensor, options, priority = false) {
  if (priority) removeFromGraphPreloadQueue(sensor);
  const cached = cachedGraphAvailability(sensor);
  if (cached) return cached;
  const key = graphSensorKey(sensor);
  const existing = graphAvailabilityCache.get(key);
  if (existing && existing.promise) {
    return applyGraphAvailability(sensor, await existing.promise);
  }
  const promise = fetchGraphJson(options.availabilityUrl(sensor))
    .then((data) => {
      graphAvailabilityCache.set(key, {
        value: data,
        expiresAt: Date.now() + GRAPH_CACHE_TTL_MS,
      });
      return data;
    })
    .catch((error) => {
      graphAvailabilityCache.delete(key);
      throw error;
    });
  graphAvailabilityCache.set(key, { promise });
  return applyGraphAvailability(sensor, await promise);
}

async function loadGraphHistory(sensor, hours, options, priority = false) {
  if (priority) removeFromGraphPreloadQueue(sensor);
  const cached = cachedGraphHistory(sensor, hours);
  if (cached) return cached;
  const key = `${graphSensorKey(sensor)}:${hours}`;
  const existing = graphHistoryCache.get(key);
  if (existing && existing.promise) return existing.promise;
  const promise = fetchGraphJson(options.historyUrl(sensor, hours))
    .then((rows) => {
      graphHistoryCache.set(key, {
        value: rows,
        expiresAt: Date.now() + GRAPH_CACHE_TTL_MS,
      });
      return rows;
    })
    .catch((error) => {
      graphHistoryCache.delete(key);
      throw error;
    });
  graphHistoryCache.set(key, { promise });
  return promise;
}

async function preloadSensorGraphRanges(sensor, options, currentHours) {
  // Opening one modal earns that sensor's other ranges in the
  // background, after its visible graph renders. This is much
  // cheaper than preloading every range for every sensor, and
  // range clicks share these in-flight requests through cache.
  for (const hours of [24, 168, 720]) {
    if (hours === currentHours) continue;
    if (!sensorMetricFields(sensor, null, options.includeBattery, hours).length)
      continue;
    try {
      await loadGraphHistory(sensor, hours, options);
    } catch (error) {
      console.error(error);
    }
  }
}

function queueGraphPreload(sensors, options) {
  const queued = new Set(
    graphPreloadQueue.map((item) => graphSensorKey(item.sensor)),
  );
  for (const sensor of sensors) {
    const key = graphSensorKey(sensor);
    if (!queued.has(key)) {
      graphPreloadQueue.push({ sensor, options });
      queued.add(key);
    }
  }
  if (!graphPreloadRunning) {
    graphPreloadRunning = true;
    // Yield once so the browser can paint cards/health before
    // background graph requests begin.
    setTimeout(() => runGraphPreload().catch(console.error), 0);
  }
}

async function runGraphPreload() {
  graphPreloadRunning = true;
  try {
    while (graphPreloadQueue.length) {
      const { sensor, options } = graphPreloadQueue.shift();
      try {
        await loadGraphAvailability(sensor, options);
        const hours = sensorInitialHistoryHours(sensor, options.includeBattery);
        if (
          sensorMetricFields(sensor, null, options.includeBattery, hours).length
        ) {
          await loadGraphHistory(sensor, hours, options);
        }
      } catch (error) {
        // One sensor failing must not stop the rest of the queue;
        // opening that card retries and shows the error state.
        console.error(error);
      }
    }
  } finally {
    graphPreloadRunning = false;
  }
}

function sensorMetricUnit(sensor, rows, metric) {
  if (metric === "temp_c") return unitLabel();
  if (metric === "humidity") return "% RH";
  if (metric === "pressure_mbar") return unit === "F" ? "inHg" : "mbar";
  if (metric === "wind_speed_kmh") return unit === "F" ? "mph" : "km/h";
  if (metric === "wind_heading_deg") return "°";
  if (metric === "batt_v") return "V";
  if (metric === "battery_percent") return "%";
  const row = rows.find((r) => r.rain_unit);
  // Raw reported unit only; rain semantics are still unproved.
  return (row && row.rain_unit) || sensor.rain_unit || "raw";
}

function sensorMetricValue(metric, value) {
  if (value === null || value === undefined) return null;
  if (metric === "temp_c") return convertTemp(value);
  if (metric === "pressure_mbar" && unit === "F")
    return value * 0.029529983071445;
  if (
    (metric === "wind_speed_kmh" ||
      metric === "wind_speed_avg_kmh" ||
      metric === "wind_gust_kmh") &&
    unit === "F"
  )
    return value * 0.621371192237334;
  return value;
}

function sensorHistoryHasMetric(rows, metric) {
  if (metric === "wind_speed_kmh") {
    // The chart plots the bucket average and gust maximum, so
    // either derived value makes Wind available even if a
    // partial payload has no raw last-sample value.
    return rows.some((r) =>
      [r.wind_speed_avg_kmh, r.wind_gust_kmh, r.wind_speed_kmh].some(
        (value) => value !== null && value !== undefined,
      ),
    );
  }
  return rows.some((r) => r[metric] !== null && r[metric] !== undefined);
}

// Only metrics with points in the selected range get a selector
// button. history_metrics_by_range comes from the backend availability
// check; rows are checked again so a metric that aged out since
// the status load is not offered either. Battery is admin-only.
function sensorMetricFields(sensor, rows, includeBattery, hours = 24) {
  const candidates = isLaCrosse(sensor)
    ? sensor.fields
    : [
        "temp_c",
        "humidity",
        ...(includeBattery ? ["batt_v", "battery_percent"] : []),
      ];
  const available = sensorHistoryMetrics(sensor, hours);
  return candidates.filter(
    (field) =>
      available.includes(field) &&
      (!rows || sensorHistoryHasMetric(rows, field)),
  );
}

function sensorDefaultMetric(
  sensor,
  rows,
  includeBattery,
  preferred,
  hours = 24,
) {
  const fields = sensorMetricFields(sensor, rows, includeBattery, hours);
  if (preferred && fields.includes(preferred)) return preferred;
  return fields.includes("temp_c") ? "temp_c" : fields[0] || null;
}

function sensorMetricButtons(fields, selected) {
  return fields
    .map(
      (field) =>
        `<button data-metric="${field}" class="${
          field === selected ? "active" : ""
        }">${SENSOR_METRICS[field].short}</button>`,
    )
    .join("");
}

function renderSensorChart(canvasId, sensor, rows, metric, hours = 24) {
  const meta = SENSOR_METRICS[metric];
  const range = historyRange(hours);
  const metricLabel =
    metric === "wind_speed_kmh"
      ? `Wind speed (${range.bucket} avg)`
      : metric === "wind_heading_deg"
        ? `Wind direction (${range.bucket} avg)`
        : meta.label;
  const unitText = sensorMetricUnit(sensor, rows, metric);
  const indoor = sensor.type === "indoor";
  const direction = metric === "wind_heading_deg";
  const wind = metric === "wind_speed_kmh";
  const batteryVoltage = metric === "batt_v";
  // A future USB-voltage divider reports ~5V instead of cell
  // voltage. Only then widen the axis; unwired/noisy readings
  // below cutoff must not stretch the usable battery range.
  const usbVoltage = batteryVoltage && rows.some((r) => r.batt_v > 4.5);
  // The backend returns one row per bucket, including all-null
  // empty buckets. Plotting those rows directly breaks every
  // line across a gap and keeps the selected range's time scale.
  const chartRows = rows;
  const datasets = [
    {
      label: `${sensor.display_name} ${metricLabel} ${unitText}`,
      data: chartRows.map((r) =>
        sensorMetricValue(
          wind ? "wind_speed_avg_kmh" : metric,
          wind
            ? (r.wind_speed_avg_kmh ?? r.wind_speed_kmh ?? r.wind_gust_kmh)
            : r[metric],
        ),
      ),
      borderColor: indoor ? "#38bdf8" : "#f59e0b",
      backgroundColor: indoor
        ? "rgba(56,189,248,0.12)"
        : "rgba(245,158,11,0.10)",
      fill: !wind,
      // Heading wraps at 360 and rain is raw, so neither gets
      // a smoothed curve. Nulls break every line: partial rows
      // and server gap markers must not invent values.
      tension: direction || metric === "rain_value" ? 0 : 0.35,
      // Wind buckets can be isolated by gaps; visible points keep
      // a real bucket from disappearing when no line segment can
      // be drawn to its neighbours.
      pointRadius: wind ? 2 : 0,
      borderWidth: 2,
      spanGaps: false,
    },
  ];

  if (
    wind &&
    chartRows.some((r) =>
      [r.wind_gust_kmh, r.wind_speed_kmh, r.wind_speed_avg_kmh].some(
        (value) => value !== null && value !== undefined,
      ),
    )
  ) {
    // Gust is the maximum raw wind-speed sample in the same
    // 10-minute bucket as the average line point; it is not a
    // separate La Crosse measurement. Draw every marker as an
    // unconnected pink dot, including zero and equal-to-average
    // markers: suppressing those hid the dots before. Radius 3
    // matches the app's sparse dots without a heavy zero row.
    datasets.push({
      label: `Gust (${range.bucket} max) ${unitText}`,
      data: chartRows.map((r) => {
        const gust =
          r.wind_gust_kmh ?? r.wind_speed_kmh ?? r.wind_speed_avg_kmh;
        return gust !== null && gust !== undefined
          ? sensorMetricValue("wind_gust_kmh", gust)
          : null;
      }),
      borderColor: "#fb7185",
      backgroundColor: "#fb7185",
      fill: false,
      showLine: false,
      pointRadius: 3,
      pointHoverRadius: 5,
      spanGaps: false,
    });
  }

  Chart.defaults.color = "#94a3b8";
  Chart.defaults.borderColor = "#334155";
  return new Chart(document.getElementById(canvasId), {
    type: "line",
    data: {
      labels: chartRows.map((r) =>
        hours > 24
          ? new Date(r.ts).toLocaleString([], {
              month: "short",
              day: "numeric",
            })
          : new Date(r.ts).toLocaleString([], { hour: "numeric" }),
      ),
      datasets,
    },
    options: {
      responsive: true,
      interaction: { mode: "index", intersect: false },
      plugins: {
        legend: { labels: { boxWidth: 10, boxHeight: 10 } },
        tooltip: {
          callbacks: {
            label: (ctx) => {
              if (ctx.parsed.y === null)
                return `${ctx.dataset.label}: ${ctx.formattedValue}`;
              if (direction) {
                const point = COMPASS_POINTS[Math.round(ctx.parsed.y / 45) % 8];
                return (
                  `${ctx.dataset.label}: ` +
                  `${ctx.parsed.y.toFixed(1)}° ${point}`
                );
              }
              if (metric === "rain_value")
                return `${ctx.dataset.label}: ${ctx.formattedValue}`;
              const decimals =
                metric === "batt_v" ||
                (metric === "pressure_mbar" && unit === "F")
                  ? 2
                  : 1;
              return `${ctx.dataset.label}: ` + ctx.parsed.y.toFixed(decimals);
            },
          },
        },
      },
      scales: {
        x: {
          ticks: {
            autoSkip: false,
            maxRotation: 0,
            minRotation: 0,
            callback(value, index) {
              const step = hours <= 24 ? 24 : hours <= 168 ? 24 : 20;
              return index % step === 0 ? this.getLabelForValue(value) : "";
            },
          },
          grid: {
            color(context) {
              const step = hours <= 24 ? 24 : hours <= 168 ? 24 : 20;
              if (context.index % step === 0)
                return "rgba(148, 163, 184, 0.35)";
              if (context.index % (step / 4) === 0)
                return "rgba(148, 163, 184, 0.12)";
              return "rgba(0, 0, 0, 0)";
            },
          },
        },
        y: {
          title: { display: true, text: unitText },
          // Hard caps where the physical range is fixed:
          // direction 0-360, humidity/battery percent 0-100,
          // battery voltage 3.0V cutoff to 4.2V full. The one
          // exception is a ~5V USB-voltage reading, above.
          min:
            direction ||
            wind ||
            metric === "humidity" ||
            metric === "battery_percent" ||
            usbVoltage
              ? 0
              : batteryVoltage
                ? 3.0
                : undefined,
          max: direction
            ? 360
            : metric === "humidity" || metric === "battery_percent"
              ? 100
              : usbVoltage
                ? 5.5
                : batteryVoltage
                  ? 4.2
                  : undefined,
          ticks: direction
            ? {
                stepSize: 45,
                callback: (value) => COMPASS_POINTS[value / 45] || "",
              }
            : {},
        },
      },
    },
  });
}
