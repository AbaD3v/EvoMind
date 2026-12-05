import { createHash, timingSafeEqual } from "node:crypto";
import { getCache } from "@vercel/functions";

// SHA-256 fingerprint of the owner's 32-byte host credential.
const owner = Buffer.from("19228034533f393e8d7b0dcca6111e77f8949c06903390b1bd72084ee514a6a0", "hex");
import { cacheKey, currentHost } from "../server/host.mjs";

export default async function handler(req, res) {
  res.setHeader("Cache-Control", "no-store");
  const cache = getCache();
  if (req.method === "GET") {
    return res.status(200).json({ online: Boolean(await currentHost()) });
  }
  if (req.method !== "POST") return res.status(405).end();
  const credential = /^Bearer ([a-f0-9]{64})$/.exec(req.headers.authorization || "");
  if (!credential || !timingSafeEqual(owner, createHash("sha256").update(Buffer.from(credential[1], "hex")).digest())) {
    return res.status(403).end();
  }
  const origin = req.body?.origin;
  if (typeof origin !== "string" || !/^https:\/\/[a-z0-9-]+\.trycloudflare\.com$/.test(origin)) return res.status(400).end();
  await cache.set(cacheKey, { origin, expires: Date.now() + 120000 }, { ttl: 120 });
  return res.status(204).end();
}
