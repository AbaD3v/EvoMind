import { getCache } from "@vercel/functions";

export const cacheKey = "evomind-two:guest-gpu:host:v1";

export async function currentHost() {
  const entry = await getCache().get(cacheKey);
  return entry?.expires > Date.now() && /^https:\/\/[a-z0-9-]+\.trycloudflare\.com$/.test(entry.origin)
    ? entry.origin : null;
}
