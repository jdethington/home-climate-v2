// Shared seasonal display text (issue #65). The public and admin
// pages provide convertReason(), toDisplay(), and unitLabel().

function directionText(direction) {
  if (direction === "warming") return "banking heat";
  if (direction === "cooling") return "banking cooling";
  return "";
}

function seasonText(data) {
  const details = data.seasonal || {};
  if (!details.season_label) {
    return details.season_reason
      ? "Season unavailable — " + convertReason(details.season_reason)
      : "";
  }
  let text = details.season_label;
  if (details.season_reason) {
    text += " — " + convertReason(details.season_reason);
  }
  if (data.recommendation === "OPEN" && details.direction) {
    text += " · " + directionText(details.direction);
  }
  return text;
}

function windowTimeText(value) {
  const date = new Date(value);
  const now = new Date();
  const time = date.toLocaleTimeString([], {
    hour: "numeric",
    minute: "2-digit",
  });
  if (date.toDateString() === now.toDateString()) return time;
  const tomorrow = new Date(now);
  tomorrow.setDate(now.getDate() + 1);
  if (date.toDateString() === tomorrow.toDateString()) {
    return "tomorrow " + time;
  }
  return (
    date.toLocaleDateString([], {
      month: "short",
      day: "numeric",
    }) +
    " " +
    time
  );
}

function predictionText(data) {
  const details = data.seasonal || {};
  if (!details.season_label) return "";
  const windows = details.predicted_windows || [];
  if (!windows.length) {
    return "No helpful window expected in the next 24 hours (estimate).";
  }
  const window = windows[0];
  const start =
    new Date(window.start) <= new Date() ? "now" : windowTimeText(window.start);
  return (
    "Estimated helpful window: " +
    start +
    "–" +
    windowTimeText(window.end) +
    " (" +
    directionText(window.direction) +
    ")."
  );
}

function forecastText(data) {
  const details = data.seasonal || {};
  if (!details.season_label && !details.forecast_updated_at) return "";
  const temp = (value) =>
    value === null || value === undefined
      ? "—"
      : toDisplay(value) + " " + unitLabel();
  const rain =
    details.rain_chance === null || details.rain_chance === undefined
      ? "—"
      : details.rain_chance.toFixed(0) + "%";
  const updated = details.forecast_updated_at
    ? windowTimeText(details.forecast_updated_at)
    : "—";
  return (
    "Overnight low " +
    temp(details.overnight_low_c) +
    " · Next 24-hour high " +
    temp(details.next_24h_high_c) +
    " · Rain " +
    rain +
    " · Forecast updated " +
    updated
  );
}
