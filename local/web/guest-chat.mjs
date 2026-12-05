export async function* guestEvents(message, previousTurn, workspace) {
  const response = await fetch("/api/chat", { method: "POST", headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ message, previous_turn: previousTurn, workspace }), signal: AbortSignal.timeout(15000) });
  if (response.status === 429) throw new Error("Очередь на GPU заполнена. Попробуй чуть позже.");
  if (!response.ok) throw new Error("Домашняя GPU сейчас недоступна. Попробуй позже.");
  const { ticket } = await response.json();
  if (typeof ticket !== "string" || !/^[\w-]{32}$/.test(ticket)) throw new Error("Сервер вернул неверный номер запроса.");
  const deadline = Date.now() + 12 * 60 * 1000;
  let previous;
  let cursor = 0;
  while (Date.now() < deadline) {
    const poll = await fetch(`/api/chat?ticket=${ticket}&cursor=${cursor}`, { cache: "no-store", signal: AbortSignal.timeout(15000) });
    if (poll.status === 404) throw new Error("Запрос больше недоступен. Отправь сообщение ещё раз.");
    if (!poll.ok) throw new Error("Связь с домашней GPU прервалась.");
    const { state, text, events, cursor: next } = await poll.json();
    if (Array.isArray(events)) {
      if (next !== cursor + events.length) throw new Error("Нарушен порядок событий запроса.");
      cursor = next;
      for (const event of events) {
        yield { type: "data", data: [event] };
        if (event.type === "answer") return;
      }
    }
    if ((state === "done" || state === "error") && typeof text === "string") {
      yield { type: "data", data: [{ type: "answer", ok: state === "done", text }] };
      return;
    }
    if (state !== "queued" && state !== "running") throw new Error("Неизвестный статус запроса.");
    if (state !== previous) {
      yield { type: "status", stage: state === "queued" ? "pending" : "generating" };
      previous = state;
    }
    if (events?.length === 128) continue;
    await new Promise((resolve) => setTimeout(resolve, 1500));
  }
  throw new Error("Время ожидания ответа истекло.");
}
