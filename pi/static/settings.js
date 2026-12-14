"use strict";

// System settings page (issues #60 and #65). Temperatures are
// stored in Celsius. Absolute temperatures use +32 in Fahrenheit;
// differences do not.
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

function showValue(field, value) {
  if (field.type === "checkbox") {
    field.checked = Boolean(value);
  } else if (isTemp(field)) {
    field.value = formatTemp(displayTemp(field, value));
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
        ? storedTemp(field, value)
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
    if (!isTemp(field) || field.value.trim() === "") continue;
    const value = Number(field.value);
    if (!Number.isNaN(value)) {
      field.value = formatTemp(
        displayTemp(field, storedTemp(field, value, unit), newUnit),
      );
    }
  }
  unit = newUnit;
  localStorage.setItem("homeclimate-unit", unit);
  applyUnit();
});

applyUnit();
loadSettings();
