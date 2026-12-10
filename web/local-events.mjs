const STOPPING_RETRY_LIMIT = 9;

class LocalChatError extends Error {
  constructor(message, status) {
    super(message);
    this.status = status;
  }
}

export async function* streamLocalEvents(message, requestId, previousTurn, workspace, { resume = false, onReconnect } = {}) {
  const initial = resume ? resumeLocalEvents(requestId) : startLocalEvents(message, requestId, previousTurn, workspace);
  try {
    yield* initial;
  } catch (error) {
    if (!onReconnect || (error.status >= 400 && error.status < 500)) throw error;
    onReconnect();
    yield* resumeLocalEvents(requestId);
  }
}

async function* startLocalEvents(message, requestId, previousTurn, workspace) {
  const options = {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ message, request_id: requestId, previous_turn: previousTurn, workspace }),
  };
  for (let retry = 0; ; retry++) {
    const response = await fetch("/api/chat", options);
    if (response.status === 409) {
      const payload = await response.json().catch(() => null);
      if (payload?.code === "model_stopping" && retry < STOPPING_RETRY_LIMIT) {
        if (retry === 0) yield { type: "status", stage: "stopping_previous" };
        await new Promise((resolve) => setTimeout(resolve, Math.min(250 * 2 ** retry, 4000)));
        continue;
      }
      throw new LocalChatError(payload?.error || "EvoMind уже обрабатывает запрос.", 409);
    }
    if (response.status === 400) {
      const payload = await response.json().catch(() => null);
      throw new LocalChatError(payload?.error || "Сообщение пустое или слишком длинное.", 400);
    }
    yield* readLocalResponse(response);
    return;
  }
}

async function* resumeLocalEvents(requestId) {
  const query = new URLSearchParams({ request_id: requestId });
  const response = await fetch(`/api/chat/resume?${query}`);
  if (response.status === 404) throw new LocalChatError("Запрос больше недоступен. Его можно повторить.", 404);
  yield* readLocalResponse(response);
}

function workspaceUrl(path) {
  const guest = globalThis.document?.querySelector('meta[name="evomind-guest"]')?.content === "true"
    && globalThis.document?.querySelector('meta[name="evomind-local"]')?.content !== "true";
  if (!guest) return path;
  const [route, search] = path.split("?");
  const params = new URLSearchParams(search);
  params.set("route", route);
  return "/api/workspace?" + params;
}

export async function localUiButtons(action, data) {
  const options = action ? { method: "POST", headers: { "Content-Type": "application/json" },
    body: JSON.stringify(data) } : {};
  const response = await fetch(workspaceUrl(action ? `/api/ui-buttons/${action}` : "/api/ui-buttons"), options);
  const result = await response.json();
  if (!response.ok) throw new LocalChatError(result.error || "Нет доступа к правкам интерфейса.", response.status);
  return result;
}

async function* readLocalResponse(response) {
  if (!response.ok || !response.body) {
    throw new LocalChatError("Проверь, запущен ли EvoMind на компьютере.", response.status);
  }
  let remainder = "";
  for await (const chunk of response.body.pipeThrough(new TextDecoderStream())) {
    const lines = (remainder + chunk).split("\n");
    remainder = lines.pop();
    for (const line of lines) {
      if (!line) continue;
      const update = JSON.parse(line);
      if (typeof update?.type !== "string") continue;
      yield { type: "data", data: [update] };
      if (update.type === "answer") return;
    }
  }
  throw new Error("Поток событий завершился до получения ответа.");
}

export async function stopLocalRequest(requestId) {
  const response = await fetch("/api/cancel", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ request_id: requestId }),
  });
  if (!response.ok && response.status !== 404) throw new Error("Не удалось остановить запрос.");
}

export async function reportUiCheck(requestId, number, failure) {
  const options = {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ request_id: requestId, number, failure }),
  };
  const response = await fetch("/api/chat/ui-check", options).catch(() => fetch("/api/chat/ui-check", options));
  if (!response.ok && response.status !== 409) throw new LocalChatError("Не удалось вернуть результат проверки виджета.", response.status);
}

export async function listLocalTools(includeBuiltins = false) {
  const query = new URLSearchParams({ diagnostics: "1" });
  if (includeBuiltins) query.set("include", "builtin");
  const response = await fetch(workspaceUrl(`/api/tools?${query}`));
  if (!response.ok) throw new Error("Не удалось загрузить локальную библиотеку.");
  const payload = await response.json();
  return Array.isArray(payload) ? { tools: payload, unreadable: 0 } : payload;
}

export async function downloadLibraryBackup() {
  const response = await fetch("/api/tools/backup");
  if (!response.ok) throw new Error("Не удалось создать копию библиотеки.");
  const filename = /filename="([^"]+)"/.exec(response.headers.get("Content-Disposition"))?.[1];
  return { blob: await response.blob(), filename: filename ?? "evomind-tools.sqlite" };
}

export async function restoreLibraryBackup(file) {
  const response = await fetch("/api/tools/restore", {
    method: "POST",
    headers: { "Content-Type": "application/vnd.sqlite3" },
    body: file,
  });
  const payload = await response.json().catch(() => null);
  if (!response.ok || !payload) throw new Error(payload?.error || "Не удалось загрузить копию библиотеки.");
  return payload;
}

export async function readLocalTool(toolId, version) {
  const query = new URLSearchParams({ id: toolId, version });
  const response = await fetch(workspaceUrl(`/api/tool?${query}`));
  if (response.status === 404) throw new Error("Эта версия инструмента недоступна.");
  if (!response.ok) throw new Error("Не удалось загрузить инструмент.");
  return response.json();
}

export async function runLocalTool(toolId, version, body) {
  const query = new URLSearchParams({ id: toolId, version });
  const response = await fetch(workspaceUrl(`/api/tool/run?${query}`), {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body,
  });
  if (!response.ok) {
    const payload = await response.json().catch(() => null);
    throw new Error(payload?.error || "Не удалось выполнить инструмент.");
  }
  return response.text();
}

export async function saveLocalWorkflow(name, body) {
  const response = await fetch(workspaceUrl(`/api/workflow?${new URLSearchParams({ name })}`), {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body,
  });
  const payload = await response.json().catch(() => null);
  if (!response.ok || !payload?.tool_id) throw new Error(payload?.error || "Не удалось сохранить цепочку.");
  return payload;
}
