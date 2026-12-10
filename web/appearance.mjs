const LABELS = {
  accent: ["Акцент", { blue: "синий", purple: "фиолетовый", green: "зелёный", red: "красный" }],
  text_size: ["Текст", { small: "мельче", normal: "обычный", large: "крупнее" }],
  spacing: ["Отступы", { compact: "компактные", normal: "обычные", roomy: "просторные" }],
  sidebar_width: ["Сайдбар", { narrow: "узкий", normal: "обычный", wide: "широкий" }],
  chat_width: ["Область чата", { narrow: "узкая", normal: "обычная", wide: "широкая" }],
};

export function appearancePatch(value) {
  return Object.fromEntries(Object.entries(LABELS).flatMap(([key, [, options]]) => {
    const setting = value?.[key];
    return typeof setting === "string" && Object.hasOwn(options, setting) ? [[key, setting]] : [];
  }));
}

export function appearanceLabels(patch) {
  return Object.entries(appearancePatch(patch)).map(([key, value]) => {
    const [label, options] = LABELS[key];
    return `${label} — ${options[value]}`;
  });
}

export function applyAppearance(root, appearance) {
  const settings = appearancePatch(appearance);
  for (const key of Object.keys(LABELS)) {
    const attribute = `data-ui-${key.replaceAll("_", "-")}`;
    if (Object.hasOwn(settings, key)) root.setAttribute(attribute, settings[key]);
    else root.removeAttribute(attribute);
  }
}
