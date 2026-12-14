"use strict";

// System settings page (issue #60 Phase 3). Temperature settings
// are differences stored in Celsius: Fahrenheit is Celsius * 1.8,
// with no +32.
let defaults = {};
let loadedSettings = {};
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

function showValue(field, value) {
  if (field.type === "checkbox") {
    field.checked = Boolean(value);
  } else if (field.hasAttribute("data-temp")) {
    field.value = formatTemp(unit === "F" ? value * 1.8 : value);
  } else {
    field.value = value;
  }
}

async function loadSettings() {
  const data = await (await fetch("/api/settings")).json();
  defaults = data.defaults || {};
  loadedSettings = data.settings || {};
  for (const field of fields()) {
    showValue(field, data.settings[field.dataset.key]);
  }
}

document.querySelectorAll(".reset-card").forEach((button) => {
  button.addEventListener("click", () => {
    const card = button.closest(".settings-card");
    card.querySelectorAll("[data-key]").forEach((field) => {
      showValue(field, defaults[field.dataset.key]);
    });
    document.getElementById("saveStatus").textContent =
      "Original values inserted — Save settings to apply.";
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
      const value = Number(field.value);
      if (field.value.trim() === "" || Number.isNaN(value)) {
        alert("Every setting needs a number.");
        field.focus();
        return;
      }
      values[field.dataset.key] =
        field.hasAttribute("data-temp") && unit === "F"
          ? (value * 5) / 9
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
      status.textContent = "Saved — applies on the next reading.";
    } catch (err) {
      alert(`Save failed: ${err.message}`);
    } finally {
      button.disabled = false;
    }
    loadedSettings = data.settings || values;
  });

document.getElementById("unitSwitch").addEventListener("change", (e) => {
  const newUnit = e.target.checked ? "F" : "C";
  if (newUnit === unit) return;
  for (const field of fields()) {
    if (!field.hasAttribute("data-temp") || field.value.trim() === "") continue;
    const value = Number(field.value);
    if (!Number.isNaN(value)) {
      field.value = formatTemp(newUnit === "F" ? value * 1.8 : (value * 5) / 9);
    }
  }
  unit = newUnit;
  localStorage.setItem("homeclimate-unit", unit);
  applyUnit();
});

applyUnit();
loadSettings();
