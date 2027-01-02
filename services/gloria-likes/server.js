import fs from 'node:fs';
import http from 'node:http';
import path from 'node:path';
import { fileURLToPath } from 'node:url';
import {
  CatalogValidator,
  DEFAULT_WORK_IDS_URL,
  FirestoreLikesStore,
  HttpError,
  TOKEN_RE,
  WORK_ID_RE,
} from './lib/likes-store.js';

const __dirname = path.dirname(fileURLToPath(import.meta.url));
const MAX_BODY_BYTES = 32 * 1024;
export const DEFAULT_ALLOWED_ORIGINS = [
  'https://seasnakes.github.io',
  'https://www.bilibili.com',
  'https://m.bilibili.com',
  'https://www.bilibilitoy.com',
  'https://bilibilitoy.com',
  'https://m.bilibilitoy.com',
];

class SlidingWindowLimiter {
  constructor({ limit, windowMs, maxKeys = 5000 }) {
    this.limit = limit;
    this.windowMs = windowMs;
    this.maxKeys = maxKeys;
    this.buckets = new Map();
  }

  allow(key) {
    const now = Date.now();
    const cutoff = now - this.windowMs;
    let timestamps = this.buckets.get(key);
    if (timestamps) {
      timestamps = timestamps.filter((t) => t > cutoff);
    } else {
      timestamps = [];
    }
    if (timestamps.length >= this.limit) {
      this.buckets.set(key, timestamps);
      return false;
    }
    timestamps.push(now);
    this.buckets.delete(key);
    this.buckets.set(key, timestamps);
    if (this.buckets.size > this.maxKeys) {
      const oldestKey = this.buckets.keys().next().value;
      this.buckets.delete(oldestKey);
    }
    return true;
  }
}

export function getClientIp(req, trustedProxyHops = 1) {
  const forwarded = req.headers['x-forwarded-for'];
  if (typeof forwarded === 'string' && forwarded.trim()) {
    const parts = forwarded
      .split(',')
      .map((part) => part.trim())
      .filter(Boolean);
    if (parts.length > 0) {
      const hops = Number.isInteger(trustedProxyHops) && trustedProxyHops >= 1 ? trustedProxyHops : 1;
      return parts[Math.max(0, parts.length - hops)];
    }
  }
  return req.socket?.remoteAddress || 'unknown';
}

function parseBearerToken(req) {
  const header = req.headers.authorization;
  if (header === undefined) return null;
  if (typeof header !== 'string' || !header.startsWith('Bearer ')) {
    throw new HttpError(401, '点赞标识已失效，请刷新后重试。');
  }
  const token = header.slice('Bearer '.length).trim();
  if (!TOKEN_RE.test(token)) {
    throw new HttpError(401, '点赞标识已失效，请刷新后重试。');
  }
  return token;
}

async function readJsonBody(req) {
  const chunks = [];
  let total = 0;
  for await (const chunk of req) {
    total += chunk.length;
    if (total > MAX_BODY_BYTES) {
      throw new HttpError(413, '请求体过大。');
    }
    chunks.push(chunk);
  }
  const raw = Buffer.concat(chunks).toString('utf8').trim();
  if (!raw) return {};
  try {
    const parsed = JSON.parse(raw);
    if (parsed === null || typeof parsed !== 'object' || Array.isArray(parsed)) {
      throw new Error('not an object');
    }
    return parsed;
  } catch {
    throw new HttpError(400, '请求格式无效。');
  }
}

function resolveAllowedOrigin(req, allowedOriginsSet) {
  const origin = req.headers.origin;
  if (typeof origin !== 'string' || !origin) return null;
  if (allowedOriginsSet.has(origin)) return origin;
  const host = req.headers.host;
  if (host && (origin === `https://${host}` || origin === `http://${host}`)) {
    return origin;
  }
  return null;
}

function applyCommonHeaders(res, allowedOrigin, isApi = true) {
  res.setHeader('X-Content-Type-Options', 'nosniff');
  res.setHeader('Referrer-Policy', 'no-referrer');
  res.setHeader('Vary', 'Origin');
  if (isApi) {
    res.setHeader('Cache-Control', 'no-store');
  }
  if (allowedOrigin) {
    res.setHeader('Access-Control-Allow-Origin', allowedOrigin);
  }
}

function sendJson(res, status, payload, allowedOrigin) {
  applyCommonHeaders(res, allowedOrigin, true);
  res.writeHead(status, { 'Content-Type': 'application/json; charset=utf-8' });
  res.end(JSON.stringify(payload));
}

export function createServer({
  store,
  catalog,
  allowedOrigins = DEFAULT_ALLOWED_ORIGINS,
  indexHtml = null,
  trustedProxyHops = 1,
} = {}) {
  const allowedOriginsSet = new Set(allowedOrigins.filter(Boolean));
  const visitorLimiter = new SlidingWindowLimiter({ limit: 30, windowMs: 60 * 1000 });
  const likeLimiter = new SlidingWindowLimiter({ limit: 90, windowMs: 60 * 1000 });
  const cachedHtml =
    indexHtml ?? fs.readFileSync(path.join(__dirname, 'public', 'index.html'), 'utf8');

  return http.createServer(async (req, res) => {
    const allowedOrigin = resolveAllowedOrigin(req, allowedOriginsSet);
    const method = req.method || 'GET';

    if (method === 'OPTIONS') {
      applyCommonHeaders(res, allowedOrigin, true);
      if (allowedOrigin) {
        res.setHeader('Access-Control-Allow-Methods', 'GET,POST,PUT,OPTIONS');
        res.setHeader('Access-Control-Allow-Headers', 'Content-Type,Authorization');
        res.setHeader('Access-Control-Max-Age', '600');
      }
      res.writeHead(204);
      res.end();
      return;
    }

    let url;
    try {
      url = new URL(req.url || '/', `http://${req.headers.host || 'localhost'}`);
    } catch {
      sendJson(res, 400, { error: '请求地址无效。' }, allowedOrigin);
      return;
    }

    const pathname = url.pathname;

    try {
      if (method === 'GET' && (pathname === '/' || pathname === '/index.html')) {
        applyCommonHeaders(res, allowedOrigin, false);
        res.setHeader('Cache-Control', 'no-cache');
        res.writeHead(200, { 'Content-Type': 'text/html; charset=utf-8' });
        res.end(cachedHtml);
        return;
      }

      if (method === 'GET' && (pathname === '/api/health' || pathname === '/health')) {
        sendJson(res, 200, { ready: true, mode: 'anonymous' }, allowedOrigin);
        return;
      }

      if (method === 'GET' && pathname === '/api/status') {
        const [catalogSummary, stats] = await Promise.all([
          catalog.getSummary(),
          store.getStats(),
        ]);
        sendJson(
          res,
          200,
          {
            ready: true,
            mode: 'anonymous',
            ...catalogSummary,
            ...stats,
          },
          allowedOrigin
        );
        return;
      }

      if (method === 'POST' && pathname === '/api/visitors') {
        if (!visitorLimiter.allow(getClientIp(req, trustedProxyHops))) {
          throw new HttpError(429, '操作过于频繁，请稍后重试。');
        }
        await readJsonBody(req);
        const created = await store.createVisitor();
        sendJson(res, 201, created, allowedOrigin);
        return;
      }

      if (method === 'POST' && pathname === '/api/counts') {
        const body = await readJsonBody(req);
        if (!Array.isArray(body.ids)) {
          throw new HttpError(400, '作品编号无效。');
        }
        if (body.ids.length > 100) {
          throw new HttpError(400, '单次最多查询 100 条作品。');
        }
        const uniqueIds = [];
        const seen = new Set();
        for (const rawId of body.ids) {
          if (typeof rawId !== 'string' || !WORK_ID_RE.test(rawId)) {
            throw new HttpError(400, '作品编号无效。');
          }
          if (!seen.has(rawId)) {
            seen.add(rawId);
            uniqueIds.push(rawId);
          }
        }
        const token = parseBearerToken(req);
        if (uniqueIds.length > 0) {
          await catalog.assertAllValid(uniqueIds);
        }
        const data = await store.getCounts(uniqueIds, token);
        sendJson(res, 200, data, allowedOrigin);
        return;
      }

      if (method === 'PUT' && pathname.startsWith('/api/likes/')) {
        const rawWorkId = pathname.slice('/api/likes/'.length);
        let workId;
        try {
          workId = decodeURIComponent(rawWorkId);
        } catch {
          throw new HttpError(400, '作品编号无效。');
        }
        if (!WORK_ID_RE.test(workId)) {
          throw new HttpError(400, '作品编号无效。');
        }
        const token = parseBearerToken(req);
        if (!token) {
          throw new HttpError(401, '点赞标识已失效，请刷新后重试。');
        }
        if (!likeLimiter.allow(token)) {
          throw new HttpError(429, '点赞过于频繁，请稍后重试。');
        }
        const body = await readJsonBody(req);
        if (typeof body.liked !== 'boolean') {
          throw new HttpError(400, '请求参数无效。');
        }
        await catalog.assertAllValid([workId]);
        const updated = await store.setLike(token, workId, body.liked);
        sendJson(res, 200, updated, allowedOrigin);
        return;
      }

      if (method === 'GET' && pathname === '/api/ranking') {
        const after = url.searchParams.get('after') || '';
        if (after && !WORK_ID_RE.test(after)) {
          throw new HttpError(400, '分页游标无效。');
        }
        const page = await store.getRanking(after);
        sendJson(res, 200, page, allowedOrigin);
        return;
      }

      sendJson(res, 404, { error: 'Not found' }, allowedOrigin);
    } catch (error) {
      if (error instanceof HttpError) {
        sendJson(res, error.status, { error: error.message }, allowedOrigin);
        return;
      }
      console.error('Unhandled API error:', error);
      sendJson(res, 500, { error: '点赞服务暂时不可用，请稍后重试。' }, allowedOrigin);
    }
  });
}

const DEFAULT_FIRESTORE_DATABASE_ID = 'gloria-likes-db';

export function loadFirebaseConfig(
  env = process.env,
  configPath = path.join(__dirname, 'firebase-applet-config.json')
) {
  let fileConfig = {};
  if (configPath && fs.existsSync(configPath)) {
    fileConfig = JSON.parse(fs.readFileSync(configPath, 'utf8'));
  }
  const projectId =
    env.GCP_PROJECT_ID ||
    env.GOOGLE_CLOUD_PROJECT ||
    env.GCLOUD_PROJECT ||
    fileConfig.projectId ||
    undefined;
  const firestoreDatabaseId =
    env.FIRESTORE_DATABASE_ID ||
    fileConfig.firestoreDatabaseId ||
    DEFAULT_FIRESTORE_DATABASE_ID;
  return { projectId, firestoreDatabaseId };
}

const isMain = process.argv[1] && path.resolve(process.argv[1]) === fileURLToPath(import.meta.url);

if (isMain) {
  const firebaseConfig = loadFirebaseConfig();
  const extraOrigins = (process.env.ALLOWED_ORIGINS || '')
    .split(',')
    .map((s) => s.trim())
    .filter(Boolean);
  const allowedOrigins = [...new Set([...DEFAULT_ALLOWED_ORIGINS, ...extraOrigins])];
  const parsedHops = Number.parseInt(process.env.TRUSTED_PROXY_HOPS || '1', 10);
  const trustedProxyHops = Number.isInteger(parsedHops) && parsedHops >= 1 ? parsedHops : 1;

  const catalog = new CatalogValidator({
    url: process.env.WORK_IDS_URL || DEFAULT_WORK_IDS_URL,
  });
  const store = new FirestoreLikesStore({
    projectId: firebaseConfig.projectId,
    databaseId: firebaseConfig.firestoreDatabaseId,
  });

  const server = createServer({ store, catalog, allowedOrigins, trustedProxyHops });
  const port = Number(process.env.PORT) || 8080;
  const host = process.env.K_SERVICE ? '0.0.0.0' : '127.0.0.1';

  server.listen(port, host, () => {
    console.log(`Gloria Likes API listening on http://localhost:${port}`);
  });
}
