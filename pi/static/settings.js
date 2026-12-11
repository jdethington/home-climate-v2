"use strict";

// System settings page (issue #60 Phase 3). Temperature settings
// are differences stored in Celsius: Fahrenheit is Celsius * 1.8,
// with no +32.
const unit = localStorage.getItem("homeclimate-unit") || "F";
document.querySelectorAll(".unit").forEach((el) => {
  el.textContent = "°" + unit;
});

function fields() {
  return [...document.querySelectorAll("[data-key]")];
}

async function loadSettings() {
  const data = await (await fetch("/api/settings")).json();
  for (const field of fields()) {
    const value = data.settings[field.dataset.key];
    if (field.type === "checkbox") {
      field.checked = Boolean(value);
    } else if (field.hasAttribute("data-temp") && unit === "F") {
      field.value = (value * 1.8).toFixed(2).replace(/\.?0+$/, "");
    } else {
      field.value = value;
    }
  }
}

document
  .getElementById("systemSettings")
  .addEventListener("submit", async (e) => {
    e.preventDefault();
    const values = {};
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
  });

loadSettings();
