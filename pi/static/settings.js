"use strict";

// System settings page (issues #60 and #65). Temperatures are
// stored in Celsius. Absolute temperatures use +32 in Fahrenheit;
// differences do not.
let defaults = {};
let loadedSettings = {};
let thermostats = {};
let unit = localStorage.getItem("homeclimate-unit") || "F";

function applyUnit() {
  document.querySelectorAll(".unit").forEach((el) => {
    el.textContent = "°" + unit;
  });
  document.getElementById("unitSwitch").checked = unit === "F";
  document.getElementById("labelC").classList.toggle("active", unit === "C");
  document.getElementById("labelF").classList.toggle("active", unit === "F");
}

function formatTemp(value) {
  return value.toFixed(2).replace(/\.?0+$/, "");
}

function fields() {
  return [...document.querySelectorAll("[data-key]")];
}

function isTemp(field) {
  return (
    field.hasAttribute("data-temp") || field.hasAttribute("data-absolute-temp")
  );
}

function displayTemp(field, celsius, displayUnit = unit) {
  if (displayUnit === "C") return celsius;
  return celsius * 1.8 + (field.hasAttribute("data-absolute-temp") ? 32 : 0);
}

function storedTemp(field, value, displayUnit = unit) {
  if (displayUnit === "C") return value;
  const difference = field.hasAttribute("data-absolute-temp")
    ? value - 32
    : value;
  return (difference * 5) / 9;
}

function exactStoredTemp(field, displayUnit = unit) {
  const value = Number(field.value);
  const stored = Number(field.dataset.celsius);
  if (
    field.dataset.celsius !== undefined &&
    !Number.isNaN(stored) &&
    field.value === formatTemp(displayTemp(field, stored, displayUnit))
  ) {
    return stored;
  }
  return storedTemp(field, value, displayUnit);
}

function showValue(field, value) {
  if (field.type === "checkbox") {
    field.checked = Boolean(value);
  } else if (isTemp(field)) {
    field.dataset.celsius = value;
    field.value = formatTemp(displayTemp(field, value));
  } else {
    field.value = value;
  }
}

function thermostatTemp(celsius) {
  // HomeKit rounds Celsius to 0.1, so 17.2 C is its report of a
  // 63 F ecobee setpoint. Show whole Fahrenheit and one-decimal
  // Celsius instead of pretending 62.96 F was the setpoint.
  const value = unit === "F" ? celsius * 1.8 + 32 : celsius;
  return unit === "F" ? Math.round(value) : Math.round(value * 10) / 10;
}

function thermostatStatusText(alias) {
  const status = thermostats[alias];
  if (!status || !status.available) return `${alias}: unavailable`;
  const modes = { heat: "Heat", cool: "Cool", off: "Off", auto: "Auto" };
  const parts = [modes[status.mode] || status.mode || "unknown mode"];
  if (status.running) parts.push(status.running);
  if (status.current_temp_c !== null && status.current_temp_c !== undefined) {
    parts.push(`${thermostatTemp(status.current_temp_c)}°${unit}`);
  }
  if (status.target_temp_c !== null && status.target_temp_c !== undefined) {
    parts.push(
      `current setpoint ${thermostatTemp(status.target_temp_c)}°${unit}`,
    );
  }
  if (status.humidity !== null && status.humidity !== undefined) {
    parts.push(`${Math.round(status.humidity)}% humidity`);
  }
  const updated = new Date(status.updated_at);
  if (!Number.isNaN(updated.getTime())) {
    parts.push(
      `updated ${updated.toLocaleTimeString([], {
        hour: "numeric",
        minute: "2-digit",
      })}`,
    );
  }
  return `${alias}: ${parts.join(", ")}`;
}

function renderThermostats() {
  document.getElementById("thermostatHomeStatus").textContent =
    thermostatStatusText("Home");
  document.getElementById("thermostatHallStatus").textContent =
    thermostatStatusText("Hall");

  // Suggestions follow the thermostat selected in the form right
  // now, not the saved one and never the other thermostat. The
  // current target may be a schedule setback such as Work, so it
  // only fills a field after a click; Save is still required.
  const alias = document.querySelector(
    '[data-key="seasonal.overriding_thermostat"]',
  ).value;
  const status = thermostats[alias];
  for (const [kind, mode] of [
    ["heating", "heat"],
    ["cooling", "cool"],
  ]) {
    const button = document.querySelector(`[data-suggestion="${kind}"]`);
    const available =
      status &&
      status.available &&
      status.mode === mode &&
      status.target_temp_c !== null &&
      status.target_temp_c !== undefined;
    button.disabled = !available;
    button.textContent = available
      ? `Use ${alias} ${thermostatTemp(status.target_temp_c)}°${unit}`
      : "Use suggestion";
    button.title = available
      ? `Fill this field with ${alias}'s current setpoint. It may be a schedule setback such as Work; Save settings to apply.`
      : `${alias} must be fresh and in ${mode === "heat" ? "Heat" : "Cool"} mode.`;
  }
}

async function loadThermostats() {
  try {
    const response = await fetch("/api/thermostats");
    if (!response.ok) throw new Error("thermostat status unavailable");
    thermostats = (await response.json()).thermostats || {};
  } catch {
    thermostats = {};
  }
  renderThermostats();
}

function renderPlantSensors(sensors) {
  for (const id of ["plantSensor", "plantWarningSensor"]) {
    const select = document.getElementById(id);
    if (!select) continue;
    select.replaceChildren();
    for (const sensor of sensors || []) {
      const option = document.createElement("option");
      option.value = sensor.slug;
      option.textContent = sensor.display_name;
      select.append(option);
    }
  }
}

let plantCorrection = null;

function renderPlantCorrection() {
  const field = document.getElementById("plantCorrectionCurrent");
  if (!field || !plantCorrection) return;
  const effective =
    unit === "F"
      ? plantCorrection.effective_c * 1.8
      : plantCorrection.effective_c;
  const auto =
    unit === "F" ? plantCorrection.auto_c * 1.8 : plantCorrection.auto_c;
  field.value = `${effective.toFixed(1)} (auto ${auto.toFixed(1)}, ${plantCorrection.sample_count} night(s))`;
}

async function loadSettings() {
  const data = await (await fetch("/api/settings")).json();
  defaults = data.defaults || {};
  loadedSettings = data.settings || {};
  renderPlantSensors(data.plant_sensors);
  plantCorrection = data.plant_correction || null;
  renderPlantCorrection();
  for (const field of fields()) {
    showValue(field, data.settings[field.dataset.key]);
  }
  await loadThermostats();
}

document
  .querySelector('[data-key="seasonal.overriding_thermostat"]')
  .addEventListener("change", renderThermostats);

document.querySelectorAll("[data-suggestion]").forEach((button) => {
  button.addEventListener("click", () => {
    const alias = document.querySelector(
      '[data-key="seasonal.overriding_thermostat"]',
    ).value;
    const status = thermostats[alias];
    if (!status || !status.available || status.target_temp_c == null) return;
    const key =
      button.dataset.suggestion === "heating"
        ? "seasonal.winter_heating_setpoint_c"
        : "seasonal.summer_cooling_setpoint_c";
    document.querySelector(`[data-key="${key}"]`).value = thermostatTemp(
      status.target_temp_c,
    );
    document.getElementById("saveStatus").textContent =
      `${alias} current setpoint inserted — check it is not a schedule setback, then Save settings to apply.`;
  });
});

document.getElementById("hamburger").addEventListener("click", () => {
  document.getElementById("mainNav").classList.toggle("open");
});

function setCardCollapsed(card, collapsed) {
  card.classList.toggle("collapsed", collapsed);
  const button = card.querySelector(".card-toggle");
  button.setAttribute("aria-expanded", String(!collapsed));
  button.querySelector("span").textContent = collapsed ? "▸" : "▾";
}

document.querySelectorAll(".card-toggle").forEach((button) => {
  button.addEventListener("click", () => {
    const card = button.closest(".settings-card");
    setCardCollapsed(card, !card.classList.contains("collapsed"));
  });
});

document.querySelectorAll(".reset-card").forEach((button) => {
  button.addEventListener("click", () => {
    const card = button.closest(".settings-card");
    card.querySelectorAll("[data-key]").forEach((field) => {
      showValue(field, defaults[field.dataset.key]);
    });
    document.getElementById("saveStatus").textContent =
      "Original values inserted — Save settings to apply.";
    renderThermostats();
  });
});

document
  .getElementById("systemSettings")
  .addEventListener("submit", async (e) => {
    e.preventDefault();
    const values = { ...loadedSettings };
    for (const field of fields()) {
      if (field.type === "checkbox") {
        values[field.dataset.key] = field.checked;
        continue;
      }
      if (field.tagName === "SELECT") {
        values[field.dataset.key] = field.value;
        continue;
      }
      const value = Number(field.value);
      if (field.value.trim() === "" || Number.isNaN(value)) {
        setCardCollapsed(field.closest(".settings-card"), false);
        alert("Every setting needs a number.");
        field.focus();
        return;
      }
      values[field.dataset.key] = isTemp(field)
        ? exactStoredTemp(field)
        : value;
    }

    const button = e.target.querySelector("button[type=submit]");
    const status = document.getElementById("saveStatus");
    button.disabled = true;
    status.textContent = "";
    try {
      const res = await fetch("/api/settings", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(values),
      });
      const data = await res.json();
      if (!data.ok) throw new Error(data.error || "save failed");
      loadedSettings = data.settings || values;
      status.textContent = "Saved — applies on the next reading.";
    } catch (err) {
      alert(`Save failed: ${err.message}`);
    } finally {
      button.disabled = false;
    }
  });

document.getElementById("unitSwitch").addEventListener("change", (e) => {
  const newUnit = e.target.checked ? "F" : "C";
  if (newUnit === unit) return;
  for (const field of fields()) {
    if (!isTemp(field) || field.value.trim() === "") continue;
    const value = Number(field.value);
    if (!Number.isNaN(value)) {
      const stored = exactStoredTemp(field, unit);
      field.dataset.celsius = stored;
      field.value = formatTemp(displayTemp(field, stored, newUnit));
    }
  }
  unit = newUnit;
  localStorage.setItem("homeclimate-unit", unit);
  renderPlantCorrection();
  applyUnit();
  renderThermostats();
});

applyUnit();
loadSettings();
// The Pi polls ecobees every five minutes. Refresh only status,
// never the form, so unsaved settings cannot be overwritten.
setInterval(loadThermostats, 60000);
