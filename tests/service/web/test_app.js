// SPDX-License-Identifier: GPL-3.0-or-later
"use strict";

const assert = require("node:assert/strict");
const {readFileSync} = require("node:fs");
const path = require("node:path");
const test = require("node:test");
const vm = require("node:vm");

const app = readFileSync(path.join(__dirname, "../../../src/smartfire_service/web/static/app.js"), "utf8");
const flush = () => new Promise((resolve) => setImmediate(resolve));

function browser() {
  const elements = new Map();
  const timers = new Map();
  const requests = [];
  const streams = [];
  let now = 0;
  let lastTimer = 0;

  function element(id) {
    if (!elements.has(id)) {
      const listeners = new Map();
      elements.set(id, {
        dataset: {},
        disabled: false,
        addEventListener: (type, listener) => listeners.set(type, listener),
        emit: (type, event) => listeners.get(type)?.(event),
      });
    }
    return elements.get(id);
  }

  class EventSource {
    static CLOSED = 2;

    constructor(url) {
      assert.equal(url, "/api/events");
      streams.push(this);
    }

    addEventListener(type, listener) {
      assert.equal(type, "status");
      this.status = (state) => listener({data: JSON.stringify(state)});
    }
  }

  function schedule(callback, delay, repeat = false) {
    timers.set(++lastTimer, {callback, due: now + delay, delay, repeat});
    return lastTimer;
  }

  vm.runInNewContext(app, {
    AbortController,
    EventSource,
    document: {hidden: true, getElementById: element, querySelectorAll: () => [], addEventListener() {}},
    performance: {now: () => now},
    setTimeout: schedule,
    setInterval: (callback, delay) => schedule(callback, delay, true),
    clearTimeout: (id) => timers.delete(id),
    clearInterval: (id) => timers.delete(id),
    fetch: (url, options) => new Promise((resolve, reject) => {
      requests.push({url, signal: options.signal, resolve});
      options.signal.addEventListener("abort", () => reject(options.signal.reason));
    }),
  });

  async function advance(ms) {
    const end = now + ms;
    while (true) {
      const next = [...timers].filter(([, timer]) => timer.due <= end).sort((a, b) => a[1].due - b[1].due)[0];
      if (!next) break;
      const [id, timer] = next;
      now = timer.due;
      if (timer.repeat) timer.due += timer.delay;
      else timers.delete(id);
      timer.callback();
      await flush();
    }
    now = end;
  }

  return {element, requests, streams, advance};
}

const ok = (status) => ({ok: true, json: async () => ({ok: true, status})});
const state = (power) => ({
  state: {power}, allowed: {turn_on: true, check_in: true},
  failsafe: {max_run: {enabled: true}}, features: {},
});

const refused = (message) => ({ok: false, json: async () => ({ok: false, error: {message}})});

test("a slower turn-on reply cannot put a later OFF first", async () => {
  const {element, requests, streams, advance} = browser();
  streams[0].status(state(false));
  element("turn-on").emit("click");
  await advance(400);
  element("turn-on").emit("click");
  element("off").emit("click");
  assert.equal(element("off").disabled, false);
  await flush();
  assert.deepEqual(requests.map(({url}) => url), ["/api/turn_on"]);

  let finishBody;
  requests[0].resolve({ok: true, json: () => new Promise((resolve) => { finishBody = resolve; })});
  await flush();
  assert.equal(requests.length, 1);
  finishBody({ok: true});
  await flush();
  assert.deepEqual(requests.map(({url}) => url), ["/api/turn_on", "/api/off"]);
  requests[1].resolve(ok());
});

test("a hung command is aborted at 15 seconds and the next tap proceeds", async () => {
  const {element, requests, streams, advance} = browser();
  streams[0].status(state(false));
  element("check-in").emit("click");
  element("off").emit("click");
  await flush();
  await advance(14999);
  assert.equal(requests.length, 1);
  assert.equal(requests[0].signal.aborted, false);
  await advance(1);
  assert.equal(requests[0].signal.aborted, true);
  assert.deepEqual(requests.map(({url}) => url), ["/api/check_in", "/api/off"]);
  requests[1].resolve(ok());
});

test("the newest queued failure is shown and a later tap restarts a drained queue", async () => {
  const {element, requests, streams} = browser();
  streams[0].status(state(false));
  element("check-in").emit("click");
  element("off").emit("click");
  await flush();
  assert.deepEqual(requests.map(({url}) => url), ["/api/check_in"]);
  requests[0].resolve(refused("older refusal"));
  await flush();
  assert.equal(element("command-result").textContent, "");
  assert.deepEqual(requests.map(({url}) => url), ["/api/check_in", "/api/off"]);
  requests[1].resolve(refused("newest refusal"));
  await flush();
  assert.equal(element("command-result").textContent, "newest refusal");
  element("off").emit("click");
  await flush();
  assert.equal(element("command-result").textContent, "");
  assert.deepEqual(requests.map(({url}) => url), ["/api/check_in", "/api/off", "/api/off"]);
  requests[2].resolve(ok());
  await flush();
  assert.equal(element("command-result").textContent, "");
});

test("turn-on confirmation ignores fast taps and held Enter", async () => {
  const {element, requests, streams, advance} = browser();
  streams[0].status(state(false));
  const turnOn = element("turn-on");
  function enter(repeat) {
    let prevented = false;
    turnOn.emit("keydown", {key: "Enter", repeat, preventDefault: () => { prevented = true; }});
    if (!prevented) turnOn.emit("click");
  }

  enter(false);
  await advance(399);
  turnOn.emit("click");
  await flush();
  assert.equal(requests.length, 0);
  await advance(1);
  enter(true);
  await flush();
  assert.equal(requests.length, 0);
  enter(false);
  await flush();
  assert.deepEqual(requests.map(({url}) => url), ["/api/turn_on"]);
  requests[0].resolve(ok());
});

test("a closed stream falls back to two-second polling until status arrives on reconnection", async () => {
  const {element, requests, streams, advance} = browser();
  streams[0].status(state(false));
  streams[0].readyState = 2;
  streams[0].onerror();
  await advance(1999);
  assert.equal(requests.length, 0);
  await advance(1);
  assert.equal(streams.length, 2);
  assert.equal(requests[0].url, "/api/state");
  requests[0].resolve(ok(state(true)));
  await flush();
  assert.equal(element("power").textContent, "Commanded on");
  await advance(2000);
  assert.equal(requests[1].url, "/api/state");
  streams[1].status(state(false));
  assert.equal(requests[1].signal.aborted, true);
  await advance(4000);
  assert.equal(requests.length, 2);
  assert.equal(element("power").textContent, "Commanded off");
});
