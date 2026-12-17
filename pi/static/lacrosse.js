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
