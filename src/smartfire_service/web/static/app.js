// SPDX-License-Identifier: GPL-3.0-or-later
"use strict";

const MS_PER_SECOND = 1000;
const SECONDS_PER_MINUTE = 60;
const SECONDS_PER_HOUR = 60 * SECONDS_PER_MINUTE;
const STATUS_POLL_MS = 2000;
const CAMERA_POLL_MS = 2000;
const MAX_FRAME_AGE_S = 5;
const COMMAND_TIMEOUT_MS = 15000;
const CONFIRM_WINDOW_MS = 6000;
const CONFIRM_MIN_DELAY_MS = 400;
const NO_STORE = "no-store";
const CAMERA_UNAVAILABLE = "Camera unavailable";
const TURN_ON_LABEL = "Turn on";
const COMMAND_HEADERS = {"Content-Type": "application/json", "X-Smartfire": "1"};

const byId = (id) => document.getElementById(id);
const turnOn = byId("turn-on");
const checkIn = byId("check-in");
const commandResult = byId("command-result");
const levelRows = document.querySelectorAll("[data-field]");
const snapshot = byId("snapshot");
const cameraStatus = byId("camera-status");
const camera = byId("camera");

let status = null;
let statusReceivedAt = 0;
let lastTap = 0;
let commandQueue = Promise.resolve();
let armedAt = null;
let confirmationTimer;
let frame = null;

function duration(seconds) {
  const total = Math.max(0, Math.ceil(seconds));
  if (total < SECONDS_PER_MINUTE) return `${total}s`;
  const minutes = Math.floor(total / SECONDS_PER_MINUTE);
  if (total < SECONDS_PER_HOUR) return `${minutes}m ${total % SECONDS_PER_MINUTE}s`;
  return `${Math.floor(total / SECONDS_PER_HOUR)}h ${minutes % SECONDS_PER_MINUTE}m`;
}

function disarmTurnOn() {
  clearTimeout(confirmationTimer);
  armedAt = null;
  delete turnOn.dataset.confirm;
  turnOn.textContent = TURN_ON_LABEL;
}

function renderTimers() {
  const elapsed = (performance.now() - statusReceivedAt) / MS_PER_SECOND;
  const age = byId("state-age");
  age.hidden = status?.age_s == null;
  if (!age.hidden) age.textContent = `Last sent ${duration(status.age_s + elapsed)} ago`;

  const connectivity = status?.failsafe?.connectivity;
  const maxRun = status?.failsafe?.max_run;
  const timers = [];
  if (connectivity?.enabled && connectivity.online === false) {
    timers.push(connectivity.off_in_s == null
      ? "Internet down"
      : `Internet down · auto-off in ${duration(connectivity.off_in_s - elapsed)}`);
  }
  if (maxRun?.enabled && maxRun.off_in_s != null) {
    timers.push(`Max run · auto-off in ${duration(maxRun.off_in_s - elapsed)}`);
  }
  const failsafe = byId("failsafe");
  failsafe.hidden = timers.length === 0;
  failsafe.textContent = timers.join(" · ");
}

function renderStatus(next) {
  status = next;
  statusReceivedAt = performance.now();
  byId("connection").textContent = status ? "Connected" : "Controller unavailable";
  byId("power").textContent = status?.state
    ? (status.state.power ? "Commanded on" : "Commanded off")
    : "State unknown";
  const fault = byId("fault");
  fault.hidden = !status?.fault;
  fault.textContent = status?.fault ? `Radio: ${status.fault}` : "";

  turnOn.disabled = status?.allowed.turn_on !== true;
  if (turnOn.disabled) disarmTurnOn();
  checkIn.hidden = status?.failsafe.max_run.enabled !== true;
  checkIn.disabled = status?.allowed.check_in !== true;
  for (const row of levelRows) {
    const field = row.dataset.field;
    const moves = status?.allowed.step?.[field];
    row.hidden = field !== "flame" && status?.features[field] !== true;
    row.querySelector(".value").textContent = status?.state?.[field] ?? "—";
    row.querySelector('[data-delta="-1"]').disabled = moves?.down !== true;
    row.querySelector('[data-delta="1"]').disabled = moves?.up !== true;
  }
  renderTimers();
}

function command(op, args = {}) {
  disarmTurnOn();
  const tap = ++lastTap;
  commandResult.textContent = "";
  // Chain each command on the previous reply so rapid taps reach the controller in tap order.
  commandQueue = commandQueue.then(async () => {
    const controller = new AbortController();
    const timeout = setTimeout(() => controller.abort(), COMMAND_TIMEOUT_MS);
    try {
      const reply = await fetch(`/api/${op}`, {
        method: "POST",
        headers: COMMAND_HEADERS,
        body: JSON.stringify(args),
        cache: NO_STORE,
        signal: controller.signal,
      });
      const result = await reply.json();
      if (tap === lastTap && (!reply.ok || !result.ok)) {
        commandResult.textContent = result.error?.message || "Command refused";
      }
    } catch {
      if (tap === lastTap) commandResult.textContent = "No command reply. Check the fireplace.";
    } finally {
      clearTimeout(timeout);
    }
  });
}

byId("off").addEventListener("click", () => command("off"));
checkIn.addEventListener("click", () => command("check_in"));
turnOn.addEventListener("keydown", (event) => {
  if (event.repeat && (event.key === "Enter" || event.key === " ")) event.preventDefault();
});
turnOn.addEventListener("click", () => {
  const now = performance.now();
  if (armedAt !== null && now - armedAt < CONFIRM_WINDOW_MS) {
    if (now - armedAt >= CONFIRM_MIN_DELAY_MS) command("turn_on");
    return;
  }
  disarmTurnOn();
  armedAt = now;
  turnOn.dataset.confirm = "";
  turnOn.textContent = "Confirm turn on";
  confirmationTimer = setTimeout(disarmTurnOn, CONFIRM_WINDOW_MS);
});
for (const row of levelRows) {
  for (const step of row.querySelectorAll("button")) {
    step.addEventListener("click", () => {
      command("step", {field: row.dataset.field, delta: Number(step.dataset.delta)});
    });
  }
}
document.addEventListener("keydown", (event) => {
  if (event.key === "Escape") disarmTurnOn();
});
document.addEventListener("visibilitychange", disarmTurnOn);

let statusPollTimer;
let statusPollRequest;

async function pollStatus() {
  statusPollRequest?.abort();
  const controller = new AbortController();
  statusPollRequest = controller;
  try {
    const reply = await fetch("/api/state", {cache: NO_STORE, signal: controller.signal});
    const result = await reply.json();
    if (!controller.signal.aborted) renderStatus(reply.ok && result.ok ? result.status : null);
  } catch {
    if (!controller.signal.aborted) renderStatus(null);
  } finally {
    if (statusPollRequest === controller) statusPollRequest = undefined;
  }
}

function startStatusPolling() {
  statusPollTimer ??= setInterval(pollStatus, STATUS_POLL_MS);
}

function connectEvents() {
  const events = new EventSource("/api/events");
  events.addEventListener("status", (event) => {
    const next = JSON.parse(event.data);
    clearInterval(statusPollTimer);
    statusPollTimer = undefined;
    statusPollRequest?.abort();
    renderStatus(next);
  });
  events.onerror = () => {
    startStatusPolling();
    if (events.readyState === EventSource.CLOSED) setTimeout(connectEvents, STATUS_POLL_MS);
  };
}
startStatusPolling();
if (typeof EventSource !== "undefined") connectEvents();

function clearFrame(message) {
  releaseFrameUrl();
  frame = null;
  snapshot.hidden = true;
  snapshot.removeAttribute("src");
  cameraStatus.textContent = message;
}

function releaseFrameUrl() {
  if (frame) URL.revokeObjectURL(frame.url);
}

snapshot.addEventListener("error", () => clearFrame("Camera image unavailable"));

function renderFrameAge() {
  if (!frame) return;
  const age = frame.age + (performance.now() - frame.receivedAt) / MS_PER_SECOND;
  if (age >= MAX_FRAME_AGE_S) {
    clearFrame("Camera image is stale");
  } else {
    cameraStatus.textContent = `Image ${duration(age)} old`;
  }
}

async function refreshCamera() {
  if (!document.hidden) {
    const startedAt = performance.now();
    try {
      const reply = await fetch("/api/camera/snapshot", {cache: NO_STORE});
      if (reply.status === 404) {
        camera.hidden = true;
        clearFrame("");
        return;
      }
      camera.hidden = false;
      if (!reply.ok) {
        const result = await reply.json();
        clearFrame(result.error?.message || CAMERA_UNAVAILABLE);
      } else {
        const image = await reply.blob();
        const age = Number.parseFloat(reply.headers.get("X-Camera-Age-S"));
        if (reply.headers.get("X-Camera-Online") !== "true" || !Number.isFinite(age) || age < 0) {
          clearFrame(CAMERA_UNAVAILABLE);
        } else {
          releaseFrameUrl();
          frame = {url: URL.createObjectURL(image), age, receivedAt: startedAt};
          snapshot.src = frame.url;
          snapshot.hidden = false;
          renderFrameAge();
        }
      }
    } catch {
      clearFrame(CAMERA_UNAVAILABLE);
    }
  }
  setTimeout(refreshCamera, CAMERA_POLL_MS);
}

setInterval(() => {
  renderTimers();
  renderFrameAge();
}, MS_PER_SECOND);
refreshCamera();
