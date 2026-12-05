import { currentHost } from "../server/host.mjs";

const routes = new Map([
  ["/api/tools", ["GET", "include", "diagnostics"]], ["/api/tool", ["GET", "id", "version"]],
  ["/api/tool/run", ["POST", "id", "version"]], ["/api/workflow", ["POST", "name"]],
  ["/api/ui-buttons", ["GET"]], ["/api/ui-buttons/preview", ["POST"]],
  ["/api/ui-buttons/apply", ["POST"]], ["/api/ui-buttons/undo", ["POST"]],
]);

export default async function handler(req, res) {
  res.setHeader("Cache-Control", "no-store");
  const { route, ...params } = req.query;
  const action = routes.get(route);
  if (!action) return res.status(404).end();
  if (req.method !== action[0]) return res.status(405).end();
  if (Object.entries(params).some(([key, value]) => !action.slice(1).includes(key) || typeof value !== "string"))
    return res.status(400).end();
  const site = "https://evomind-two.vercel.app";
  if (req.headers.origin && req.headers.origin !== site) return res.status(403).end();
  const write = req.method === "POST";
  if (write && !/^application\/json(?:;|$)/i.test(req.headers["content-type"] || "")) return res.status(415).end();
  const body = write ? JSON.stringify(req.body) : undefined;
  if (write && (!body || Buffer.byteLength(body) > 4 * 1024 * 1024)) return res.status(413).end();
  const origin = await currentHost();
  if (!origin) return res.status(503).json({ error: "Домашний сервер EvoMind сейчас недоступен." });
  try {
    const url = new URL(route, origin);
    url.search = new URLSearchParams(params).toString();
    const response = await fetch(url, { method: req.method, body, redirect: "error",
      headers: { Origin: site, "Content-Type": "application/json" }, signal: AbortSignal.timeout(23000) });
    if (!response.headers.get("content-type")?.includes("application/json")) return res.status(503).end();
    const text = await response.text();
    return res.status(response.status).setHeader("Content-Type", "application/json; charset=utf-8").end(text);
  } catch {
    return res.status(503).json({ error: "Не удалось связаться с домашним сервером." });
  }
}
