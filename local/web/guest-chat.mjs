export async function* guestEvents(message, history) {
  const response = await fetch("/api/chat", { method: "POST", headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ message, history }), signal: AbortSignal.timeout(15000) });
  if (response.status === 429) throw new Error("Очередь на GPU заполнена. Попробуй чуть позже.");
  if (!response.ok) throw new Error("Домашняя GPU сейчас недоступна. Попробуй позже.");
  const { ticket } = await response.json();
  if (typeof ticket !== "string" || !/^[\w-]{32}$/.test(ticket)) throw new Error("Сервер вернул неверный номер запроса.");
  const deadline = Date.now() + 12 * 60 * 1000;
  let previous;
  while (Date.now() < deadline) {
    const poll = await fetch("/api/chat?ticket=" + ticket, { cache: "no-store", signal: AbortSignal.timeout(15000) });
    if (poll.status === 404) throw new Error("Запрос больше недоступен. Отправь сообщение ещё раз.");
    if (!poll.ok) throw new Error("Связь с домашней GPU прервалась.");
    const { state, text } = await poll.json();
    if ((state === "done" || state === "error") && typeof text === "string") {
      yield { type: "data", data: [{ type: "answer", ok: state === "done", text }] };
      return;
    }
    if (state !== "queued" && state !== "running") throw new Error("Неизвестный статус запроса.");
    if (state !== previous) {
      yield { type: "status", stage: state === "queued" ? "pending" : "generating" };
      previous = state;
    }
    await new Promise((resolve) => setTimeout(resolve, 1500));
  }
  throw new Error("Время ожидания ответа истекло.");
}
