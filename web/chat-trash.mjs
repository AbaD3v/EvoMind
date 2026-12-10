import { element, lightIcon } from "./chat-dom.mjs";

const ACCENTS = ["red", "purple", "blue", "green"];
const TEXT_LIMITS = { title: 90, message: 260, confirm_label: 36, cancel_label: 36 };

export function trashConfirmationOptions(value) {
  if (typeof value === "boolean") return value;
  if (!value || typeof value !== "object" || Array.isArray(value)) return undefined;
  const options = {};
  for (const [field, limit] of Object.entries(TEXT_LIMITS)) {
    const text = value[field];
    if (typeof text === "string" && text.trim() && Array.from(text).length <= limit) options[field] = text.trim();
  }
  if (ACCENTS.includes(value.accent)) options.accent = value.accent;
  return Object.keys(options).length ? options : undefined;
}

export function trashConfirmationContent(options, chatTitle) {
  const panel = element("div", "trash-confirmation");
  panel.dataset.accent = options.accent ?? "red";
  const icon = element("span", "trash-confirmation-icon");
  icon.append(lightIcon("delete"));
  const substitute = (template) => template.replaceAll("{chat}", () => chatTitle);
  const title = element("h2", "", substitute(options.title ?? "Переместить чат в корзину?"));
  const message = element("p", "", substitute(options.message ?? "Чат «{chat}» можно будет восстановить из корзины."));
  const actions = element("div", "trash-confirmation-actions");
  const cancel = element("button", "small-button", options.cancel_label ?? "Отмена");
  const confirm = element("button", "small-button trash-confirmation-accept", options.confirm_label ?? "В корзину");
  cancel.type = confirm.type = "button";
  actions.append(cancel, confirm);
  panel.append(icon, title, message, actions);
  return { panel, title, message, cancel, confirm };
}
