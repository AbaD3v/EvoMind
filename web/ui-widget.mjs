export function widgetProgram(js) {
  return [
    '"use strict";',
    "const handle = (() => {", js, "\nreturn update; })();",
    "let state = {};",
    "self.onmessage = ({data}) => {",
    "  const next = handle(data.action, data.values, state);",
    "  if (!next || typeof next !== 'object' || Array.isArray(next)) throw Error('update должна вернуть объект состояния');",
    "  state = data.initial ? { ...data.initial, ...next } : next;",
    "  JSON.stringify(state, (_, v) => {",
    "    if (typeof v === 'number' && !Number.isFinite(v)) throw Error('Обработчик вернул некорректное число');",
    "    return v;",
    "  });",
    "  self.postMessage(state);",
    "};",
  ].join("\n");
}

// This function is serialized into an opaque sandbox. Only the worker evaluates authored JavaScript.
function mountWidgetPart(source, root, styles, errorBox, notify, publish, probe) {
  const style = document.createElement("style");
  style.textContent = source.css;
  styles.append(style);
  const tags = new Set(("article section header footer div span p h1 h2 h3 h4 ul ol li label button input select option " +
    "textarea output progress meter form fieldset legend table thead tbody tr th td details summary strong em b i small " +
    "code pre blockquote time hr br").split(" "));
  const attrs = new Set(("class id name value type placeholder for title min max step maxlength checked selected " +
    "disabled readonly multiple required open rows cols colspan rowspan role style hidden data-action data-bind data-html data-visible").split(" "));
  const inputs = new Set(["text", "number", "range", "checkbox", "radio", "color", "date", "time", "search"]);

  function fragment(html) {
    const template = document.createElement("template");
    template.innerHTML = html;
    for (const el of template.content.querySelectorAll("*")) {
      if (el.namespaceURI !== "http://www.w3.org/1999/xhtml" || !tags.has(el.localName)) {
        el.remove();
        continue;
      }
      for (const name of el.getAttributeNames()) {
        if (!attrs.has(name) && !name.startsWith("aria-")) el.removeAttribute(name);
      }
      if (el.matches("input") && !inputs.has(el.type)) el.type = "text";
      if (el.matches("button[data-action]")) el.type = "button";
    }
    return template.content;
  }
  root.replaceChildren(fragment(source.html));

  // Static HTML can already display a value before the first action. Use those defaults
  // for any binding that the author's init handler leaves unspecified.
  const initialBindings = Object.create(null);
  for (const node of root.querySelectorAll("[data-bind]")) {
    const value = node.matches("input, textarea, select, progress, meter") ? node.value : node.textContent.trim();
    let initial = value;
    try {
      const parsed = JSON.parse(value);
      if (typeof parsed === "number" || typeof parsed === "boolean") initial = parsed;
    } catch { /* Plain text stays a string. */ }
    initialBindings[node.dataset.bind] = initial;
  }

  const url = URL.createObjectURL(new Blob([source.program], { type: "text/javascript" }));
  let worker;
  let pending = 0;
  let timeout;
  let lastAction;
  let remaining;
  const idle = [];
  function notifyIdle() {
    if (pending === 0) for (const resolve of idle.splice(0)) resolve();
  }
  function fail(reason) {
    clearTimeout(timeout);
    worker?.terminate();
    worker = null;
    pending = 0;
    root.inert = true;
    errorBox.hidden = false;
    errorBox.textContent = "Ошибка в блоке. " + reason;
    notify("error", lastAction ? `Действие ${lastAction}. ${reason}` : reason);
    notifyIdle();
  }
  function armTimeout() {
    timeout = setTimeout(() => fail("Обработчик не завершился вовремя."), 3000);
  }
  function dispatch(action, initial) {
    if (!worker || !action) return;
    lastAction = action;
    const values = Object.create(null);
    for (const field of root.querySelectorAll("input[name], textarea[name], select[name]")) {
      if (field.type === "radio" && !field.checked) continue;
      values[field.name] = field.type === "checkbox" ? field.checked : field.value;
    }
    if (pending++ === 0) armTimeout();
    worker.postMessage({ action, values, initial });
  }
  function render(state, shared = false) {
    const rendered = new Set();
    for (const node of root.querySelectorAll("[data-html]")) {
      const html = state[node.dataset.html];
      if (typeof html !== "string") continue;
      rendered.add(node.dataset.html);
      if (html !== node.lastMarkup) {
        node.replaceChildren(fragment(html));
        node.lastMarkup = html;
      }
    }
    for (const node of root.querySelectorAll("[data-bind]")) {
      const key = node.dataset.bind;
      if (!Object.hasOwn(state, key)) continue;
      if (shared && node.matches("input, textarea, select")) continue;
      rendered.add(key);
      if (node.matches("input, textarea, select, progress, meter")) node.value = state[key] ?? "";
      else node.textContent = state[key] ?? "";
    }
    if (!shared) {
      for (const node of root.querySelectorAll("[data-visible]")) node.hidden = !state[node.dataset.visible];
    }
    return rendered;
  }
  root.addEventListener("click", (event) => dispatch(event.target.closest("button[data-action]")?.dataset.action));
  root.addEventListener("input", (event) => dispatch(event.target.dataset.action));
  root.addEventListener("submit", (event) => {
    event.preventDefault();
    dispatch(event.target.dataset.action);
  });
  try {
    worker = new Worker(url);
    let initialized = false;
    worker.onmessage = ({ data }) => {
      clearTimeout(timeout);
      if (--pending > 0) armTimeout();
      try {
        render(data);
        if (initialized && !root.querySelector("[data-html], [data-bind]")) publish(data);
        if (probe) {
          if (!initialized) {
            remaining = [...new Set([...root.querySelectorAll("[data-action]:not([disabled]):not([hidden])")]
              .map((node) => node.dataset.action).filter((action) => action && action !== "init"))];
            for (const field of root.querySelectorAll('input[type="number"][name]')) {
              if (field.value === "") field.value = field.min || field.max || "1";
            }
          }
          if (remaining.length) dispatch(remaining.shift());
          else notify("ready");
        } else if (!initialized) notify("ready");
        initialized = true;
      } catch (error) {
        fail(error.message);
      }
      notifyIdle();
    };
    worker.onerror = (event) => fail(event.message || "Проверь JavaScript обработчика.");
    dispatch("init", initialBindings);
  } catch (error) {
    fail(error.message);
  } finally {
    URL.revokeObjectURL(url);
  }
  return { render, whenIdle: () => pending ? new Promise((resolve) => idle.push(resolve)) : Promise.resolve() };
}

function runWidget(parts, mount, probe, tests) {
  const surface = document.querySelector("main");
  const statuses = parts.map(() => "loading");
  const views = [];
  const roots = [];
  let testing = false;
  let reported = false;
  const defaults = document.querySelector("style");
  function report(status, reason) {
    if (probe && reported) return;
    reported = true;
    parent.postMessage({ widgetStatus: status, widgetError: reason }, "*");
  }
  async function testValues() {
    for (const test of tests) {
      const inputs = roots.flatMap((root) => [...root.querySelectorAll("input[name], textarea[name]")]);
      const input = inputs.find((node) => node.name === test.input);
      if (!input) throw Error(`Для проверки не найдено поле ${test.input}.`);
      input.value = "";
      for (const character of test.value) {
        input.value += character;
        input.dispatchEvent(new Event("input", { bubbles: true }));
      }
      await Promise.all(views.map((view) => view.whenIdle()));
      if (reported) return;
      const values = roots.flatMap((root) => [...root.querySelectorAll("[data-bind]")]);
      for (const expected of test.expected) {
        const node = values.find((candidate) => candidate.dataset.bind === expected.binding);
        const seen = String(node?.value ?? node?.textContent ?? "").trim();
        const number = Number(seen.replace(/[\s%\p{Sc}]/gu, "").replace(",", "."));
        if (!seen || !Number.isFinite(number) || Math.abs(number - expected.number) > 1e-7) {
          throw Error(`После ввода ${test.value} в ${test.input} ожидается ${expected.binding} = ${expected.number}. ` +
            `Получено ${seen || "пустое значение"}.`);
        }
      }
    }
    report("ready");
  }
  for (const [index, source] of parts.entries()) {
    const host = document.createElement("section");
    surface.append(host);
    const shadow = host.attachShadow({ mode: "open" });
    // Existing authored styles may target body. Give each part its own CSS scope, inputs and worker.
    const body = document.createElement("body");
    const root = document.createElement("main");
    roots.push(root);
    const errorBox = document.createElement("p");
    errorBox.hidden = true;
    errorBox.setAttribute("role", "alert");
    shadow.append(defaults.cloneNode(true), body);
    body.append(root, errorBox);
    const view = mount(source, root, shadow, errorBox, (status, reason) => {
      statuses[index] = status;
      if (status === "error") report(status, reason);
      else if (!testing && statuses.every((item) => item === "ready")) {
        testing = true;
        if (tests.length) void testValues().catch((error) => report("error", error.message));
        else report("ready");
      }
    }, (state) => {
      // A new control may target an output already present in the same widget.
      const remaining = { ...state };
      for (let i = index - 1; i >= 0 && Object.keys(remaining).length; i--) {
        for (const key of views[i].render(remaining, true)) delete remaining[key];
      }
    }, probe && tests.length === 0);
    views.push(view);
  }
  new ResizeObserver(() => parent.postMessage({ widgetHeight: document.body.offsetHeight }, "*")).observe(document.body);
}

function widgetMessage(event) {
  if (event.origin !== "null") return;
  const frame = Array.from(document.querySelectorAll("iframe.ui-widget-frame")).find((el) => el.contentWindow === event.source);
  if (!frame) return;
  const height = event.data?.widgetHeight;
  if (Number.isFinite(height)) {
    frame.height = String(Math.min(420, Math.max(40, Math.ceil(height) + 2)));
  }
  const status = event.data?.widgetStatus;
  if (status === "ready" || status === "error") {
    frame.dataset.widgetStatus = status;
    if (status === "error" && typeof event.data.widgetError === "string") {
      frame.dataset.widgetError = event.data.widgetError.slice(0, 500);
    }
    frame.dispatchEvent(new Event("widget-status", { bubbles: true }));
  }
}

export function widgetFrame(block, { probe = false, tests = [] } = {}) {
  window.addEventListener("message", widgetMessage);
  const frame = document.createElement("iframe");
  frame.className = "ui-widget-frame";
  frame.title = block.title;
  frame.setAttribute("sandbox", "allow-scripts");
  frame.referrerPolicy = "no-referrer";
  frame.height = "112";
  frame.dataset.widgetStatus = "loading";
  const nonce = crypto.randomUUID();
  const parts = [block, ...(block.extensions ?? [])].map(({ html, css, js }) => ({ html, css, program: widgetProgram(js) }));
  const payload = JSON.stringify(parts).replaceAll("<", "\\u003c");
  const checks = JSON.stringify(tests).replaceAll("<", "\\u003c");
  frame.srcdoc = '<!doctype html><html lang="ru"><head><meta charset="utf-8">' +
    '<meta http-equiv="Content-Security-Policy" content="default-src \'none\'; script-src \'nonce-' + nonce +
    '\'; worker-src blob:; style-src \'unsafe-inline\'; base-uri \'none\'; form-action \'none\'">' +
    '<meta name="viewport" content="width=device-width,initial-scale=1"><style>' +
    ':root{color-scheme:dark}*{box-sizing:border-box}body{margin:0;color:#ecf2fc;font:14px system-ui,sans-serif;' +
    'overflow-wrap:anywhere}button,input,select,textarea{font:inherit;max-width:100%}[hidden]{display:none!important}' +
    '[role=alert]{color:#ffb4ae}#widget{display:grid;gap:8px}</style></head><body><main id="widget"></main>' +
    '<script nonce="' + nonce + '">(' + runWidget.toString() + ')(' + payload + ',' + mountWidgetPart.toString() +
    ',' + JSON.stringify(probe) + ',' + checks + ')</script></body></html>';
  return frame;
}

export async function checkWidgetSources(widgets) {
  const staging = document.createElement("div");
  staging.hidden = true;
  try {
    const checks = widgets.map(({ index, block, tests }) => new Promise((resolve) => {
      const frame = widgetFrame(block, { probe: true, tests });
      const timer = setTimeout(() => resolve({ index, reason: "Браузер не получил результат действий виджета вовремя." }), 12000);
      frame.addEventListener("widget-status", () => {
        clearTimeout(timer);
        resolve(frame.dataset.widgetStatus === "ready" ? null
          : { index, reason: frame.dataset.widgetError || "Ошибка JavaScript в виджете." });
      }, { once: true });
      staging.append(frame);
    }));
    document.body.append(staging);
    return (await Promise.all(checks)).find(Boolean) ?? null;
  } finally {
    staging.remove();
  }
}
