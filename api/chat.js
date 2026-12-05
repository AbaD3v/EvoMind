import { currentHost } from "../server/host.mjs";

export default async function handler(req, res) {
  res.setHeader("Cache-Control", "no-store");
  let path = "/chat";
  let body;
  if (req.method === "POST") {
    if (typeof req.body?.message !== "string" || !req.body.message.trim() || req.body.message.length > 6000
        || !Array.isArray(req.body.history || [])) return res.status(400).end();
    body = JSON.stringify({ message: req.body.message, history: req.body.history || [] });
    if (Buffer.byteLength(body) > 65536) return res.status(413).end();
  } else if (req.method === "GET" && typeof req.query.ticket === "string" && /^[\w-]{32}$/.test(req.query.ticket)) {
    path += "/" + req.query.ticket;
  } else {
    return res.status(req.method === "GET" ? 400 : 405).end();
  }
  const origin = await currentHost();
  if (!origin) return res.status(503).end();
  try {
    const response = await fetch(origin + path, { method: req.method, body, redirect: "error",
      headers: { Origin: "https://evomind-two.vercel.app", "Content-Type": "application/json" },
      signal: AbortSignal.timeout(8000) });
    if (!response.ok) return res.status([400, 404, 429].includes(response.status) ? response.status : 503).end();
    return res.status(response.status).json(await response.json());
  } catch {
    return res.status(503).end();
  }
}
