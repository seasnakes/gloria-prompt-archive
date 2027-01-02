import assert from 'node:assert/strict';
import fs from 'node:fs';
import os from 'node:os';
import path from 'node:path';
import test from 'node:test';
import { HttpError, MemoryLikesStore } from '../lib/likes-store.js';
import {
  DEFAULT_ALLOWED_ORIGINS,
  createServer,
  getClientIp,
  loadFirebaseConfig,
} from '../server.js';

const VALID_ID_1 = '41f444322dceb3';
const VALID_ID_2 = '97e8785136b675';
const UNKNOWN_ID = '00000000000000';

function createStubCatalog(ids = [VALID_ID_1, VALID_ID_2]) {
  const validSet = new Set(ids);
  return {
    async assertAllValid(workIds) {
      const missing = workIds.filter((id) => !validSet.has(id));
      if (missing.length > 0) {
        throw new HttpError(404, '作品尚未同步，请稍后重试。');
      }
    },
    async getSummary() {
      return {
        catalogCount: validSet.size,
        catalogUpdatedAt: '2026-12-31T00:00:00.000Z',
        sampleWorkIds: [...validSet],
      };
    },
  };
}

async function startTestServer() {
  const store = new MemoryLikesStore();
  const catalog = createStubCatalog();
  const server = createServer({
    store,
    catalog,
    allowedOrigins: DEFAULT_ALLOWED_ORIGINS,
    indexHtml: '<!doctype html><title>ok</title>',
  });
  await new Promise((resolve) => server.listen(0, '127.0.0.1', resolve));
  const { port } = server.address();
  const baseUrl = `http://127.0.0.1:${port}`;
  const close = () => new Promise((resolve, reject) => server.close((err) => (err ? reject(err) : resolve())));
  return { baseUrl, store, close };
}

test('GET /api/health and GET /api/status return service readiness and summary', async () => {
  const { baseUrl, close } = await startTestServer();
  try {
    const healthRes = await fetch(`${baseUrl}/api/health`);
    assert.equal(healthRes.status, 200);
    assert.deepEqual(await healthRes.json(), { ready: true, mode: 'anonymous' });

    const statusRes = await fetch(`${baseUrl}/api/status`);
    assert.equal(statusRes.status, 200);
    const status = await statusRes.json();
    assert.equal(status.ready, true);
    assert.equal(status.mode, 'anonymous');
    assert.equal(status.catalogCount, 2);
    assert.equal(status.likedWorksCount, 0);
    assert.equal(status.totalLikes, 0);
  } finally {
    await close();
  }
});

test('OPTIONS /api/counts allows all DEFAULT_ALLOWED_ORIGINS and blocks untrusted origins', async () => {
  const { baseUrl, close } = await startTestServer();
  try {
    for (const origin of DEFAULT_ALLOWED_ORIGINS) {
      const res = await fetch(`${baseUrl}/api/counts`, {
        method: 'OPTIONS',
        headers: {
          Origin: origin,
          'Access-Control-Request-Method': 'POST',
          'Access-Control-Request-Headers': 'content-type, authorization',
        },
      });
      assert.equal(res.status, 204, `Expected 204 for ${origin}`);
      assert.equal(res.headers.get('access-control-allow-origin'), origin);
      assert.equal(res.headers.get('access-control-allow-methods'), 'GET,POST,PUT,OPTIONS');
      assert.equal(res.headers.get('access-control-allow-headers'), 'Content-Type,Authorization');
    }

    const blockedRes = await fetch(`${baseUrl}/api/counts`, {
      method: 'OPTIONS',
      headers: {
        Origin: 'https://evil.example.com',
        'Access-Control-Request-Method': 'POST',
        'Access-Control-Request-Headers': 'content-type, authorization',
      },
    });
    assert.equal(blockedRes.status, 204);
    assert.equal(blockedRes.headers.get('access-control-allow-origin'), null);
  } finally {
    await close();
  }
});

test('visitor creation, counts query, idempotent likes, unlike, and ranking flow', async () => {
  const { baseUrl, close } = await startTestServer();
  try {
    const visitorRes = await fetch(`${baseUrl}/api/visitors`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({}),
    });
    assert.equal(visitorRes.status, 201);
    const { token } = await visitorRes.json();
    assert.match(token, /^[a-f0-9]{64}$/);

    const authHeaders = {
      'Content-Type': 'application/json',
      Authorization: `Bearer ${token}`,
    };

    const initialCountsRes = await fetch(`${baseUrl}/api/counts`, {
      method: 'POST',
      headers: authHeaders,
      body: JSON.stringify({ ids: [VALID_ID_1, VALID_ID_2] }),
    });
    assert.equal(initialCountsRes.status, 200);
    assert.deepEqual(await initialCountsRes.json(), {
      items: {
        [VALID_ID_1]: { count: 0, liked: false },
        [VALID_ID_2]: { count: 0, liked: false },
      },
    });

    const like1 = await fetch(`${baseUrl}/api/likes/${VALID_ID_1}`, {
      method: 'PUT',
      headers: authHeaders,
      body: JSON.stringify({ liked: true }),
    });
    assert.equal(like1.status, 200);
    assert.deepEqual(await like1.json(), { count: 1, liked: true });

    // Duplicate like must be idempotent
    const likeDup = await fetch(`${baseUrl}/api/likes/${VALID_ID_1}`, {
      method: 'PUT',
      headers: authHeaders,
      body: JSON.stringify({ liked: true }),
    });
    assert.equal(likeDup.status, 200);
    assert.deepEqual(await likeDup.json(), { count: 1, liked: true });

    const rankingLikeRes = await fetch(`${baseUrl}/api/ranking`);
    assert.equal(rankingLikeRes.status, 200);
    assert.deepEqual(await rankingLikeRes.json(), {
      items: [{ work_id: VALID_ID_1, count: 1 }],
      nextCursor: null,
    });

    const unlike = await fetch(`${baseUrl}/api/likes/${VALID_ID_1}`, {
      method: 'PUT',
      headers: authHeaders,
      body: JSON.stringify({ liked: false }),
    });
    assert.equal(unlike.status, 200);
    assert.deepEqual(await unlike.json(), { count: 0, liked: false });

    const rankingEmptyRes = await fetch(`${baseUrl}/api/ranking`);
    assert.equal(rankingEmptyRes.status, 200);
    assert.deepEqual(await rankingEmptyRes.json(), { items: [], nextCursor: null });
  } finally {
    await close();
  }
});

test('rejects invalid/unknown work IDs and missing/invalid bearer tokens', async () => {
  const { baseUrl, close } = await startTestServer();
  try {
    const badFormatCounts = await fetch(`${baseUrl}/api/counts`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ ids: ['not-a-valid-id'] }),
    });
    assert.equal(badFormatCounts.status, 400);

    const unknownWorkLike = await fetch(`${baseUrl}/api/likes/${UNKNOWN_ID}`, {
      method: 'PUT',
      headers: {
        'Content-Type': 'application/json',
        Authorization: `Bearer ${'a'.repeat(64)}`,
      },
      body: JSON.stringify({ liked: true }),
    });
    assert.equal(unknownWorkLike.status, 404);

    const noAuthLike = await fetch(`${baseUrl}/api/likes/${VALID_ID_1}`, {
      method: 'PUT',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ liked: true }),
    });
    assert.equal(noAuthLike.status, 401);

    const badAuthLike = await fetch(`${baseUrl}/api/likes/${VALID_ID_1}`, {
      method: 'PUT',
      headers: {
        'Content-Type': 'application/json',
        Authorization: 'Bearer invalid',
      },
      body: JSON.stringify({ liked: true }),
    });
    assert.equal(badAuthLike.status, 401);

    const badFormatLike = await fetch(`${baseUrl}/api/likes/BADID`, {
      method: 'PUT',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ liked: true }),
    });
    assert.equal(badFormatLike.status, 400);
  } finally {
    await close();
  }
});

test('getClientIp uses the rightmost trusted hop and resists X-Forwarded-For spoofing', () => {
  assert.equal(
    getClientIp({ headers: { 'x-forwarded-for': '1.2.3.4, 203.0.113.9' }, socket: {} }),
    '203.0.113.9'
  );
  assert.equal(
    getClientIp({ headers: { 'x-forwarded-for': '1.2.3.4, 203.0.113.9, 10.0.0.2' }, socket: {} }, 2),
    '203.0.113.9'
  );
  assert.equal(
    getClientIp({ headers: {}, socket: { remoteAddress: '127.0.0.1' } }),
    '127.0.0.1'
  );
});

test('loadFirebaseConfig reads env vars or local config without hardcoding a project ID', () => {
  const missingPath = path.join(os.tmpdir(), `missing-firebase-config-${Date.now()}.json`);
  assert.deepEqual(loadFirebaseConfig({}, missingPath), {
    projectId: undefined,
    firestoreDatabaseId: 'gloria-likes-db',
  });
  assert.deepEqual(
    loadFirebaseConfig({ GCP_PROJECT_ID: 'demo-proj', FIRESTORE_DATABASE_ID: 'custom-db' }, missingPath),
    {
      projectId: 'demo-proj',
      firestoreDatabaseId: 'custom-db',
    }
  );

  const tmpFile = path.join(os.tmpdir(), `test-firebase-config-${Date.now()}.json`);
  fs.writeFileSync(tmpFile, JSON.stringify({ projectId: 'file-proj', firestoreDatabaseId: 'file-db' }));
  try {
    assert.deepEqual(loadFirebaseConfig({}, tmpFile), {
      projectId: 'file-proj',
      firestoreDatabaseId: 'file-db',
    });
    assert.deepEqual(loadFirebaseConfig({ GOOGLE_CLOUD_PROJECT: 'env-proj' }, tmpFile), {
      projectId: 'env-proj',
      firestoreDatabaseId: 'file-db',
    });
  } finally {
    fs.rmSync(tmpFile, { force: true });
  }
});
