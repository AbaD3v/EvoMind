export function element(tag, className, text) {
  const node = document.createElement(tag);
  if (className) node.className = className;
  if (text !== undefined) node.textContent = text;
  return node;
}

export function lightIcon(name) {
  const icon = element("span", "icon");
  icon.dataset.icon = name;
  icon.setAttribute("aria-hidden", "true");
  return icon;
}
