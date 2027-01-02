import crypto from 'node:crypto';
import { getApp, getApps, initializeApp } from 'firebase-admin/app';
import { getFirestore } from 'firebase-admin/firestore';

export const WORK_ID_RE = /^[a-f0-9]{14}$/;
export const TOKEN_RE = /^[a-f0-9]{64}$/;
export const DEFAULT_WORK_IDS_URL =
  'https://seasnakes.github.io/gloria-prompt-archive/data/work-ids.json';

export class HttpError extends Error {
  constructor(status, message) {
    super(message);
    this.status = status;
  }
}

export function hashVisitorToken(token) {
  return crypto.createHash('sha256').update(token).digest('hex');
}

/**
 * Loads and caches valid work IDs from data/work-ids.json so only real catalog
 * entries can be queried or liked. Includes throttled on-miss refresh so newly
 * synced works become valid quickly without hammering upstream GitHub Pages.
 */
export class CatalogValidator {
  constructor({
    url = DEFAULT_WORK_IDS_URL,
    fetcher = fetch,
    ttlMs = 10 * 60 * 1000,
    missRefreshCooldownMs = 60 * 1000,
  } = {}) {
    this.url = url;
    this.fetcher = fetcher;
    this.ttlMs = ttlMs;
    this.missRefreshCooldownMs = missRefreshCooldownMs;
    this.ids = new Set();
    this.sampleIds = [];
    this.updatedAt = null;
    this.lastLoadedAt = 0;
    this.lastRefreshAttemptAt = 0;
    this.refreshPromise = null;
  }

  async ensureLoaded(force = false) {
    const now = Date.now();
    if (!force && this.ids.size > 0 && now - this.lastLoadedAt < this.ttlMs) {
      return;
    }
    if (this.refreshPromise) {
      return this.refreshPromise;
    }
    this.lastRefreshAttemptAt = now;
    this.refreshPromise = this._fetchCatalog().finally(() => {
      this.refreshPromise = null;
    });
    return this.refreshPromise;
  }

  async _fetchCatalog() {
    let res;
    try {
      res = await this.fetcher(this.url, {
        method: 'GET',
        headers: { Accept: 'application/json' },
        signal: AbortSignal.timeout(15000),
      });
    } catch (error) {
      if (this.ids.size > 0) return;
      throw new HttpError(503, '作品目录同步中，请稍后重试。');
    }
    if (!res.ok) {
      if (this.ids.size > 0) return;
      throw new HttpError(503, '作品目录暂不可用，请稍后重试。');
    }
    let payload;
    try {
      payload = await res.json();
    } catch {
      if (this.ids.size > 0) return;
      throw new HttpError(503, '作品目录数据无效，请稍后重试。');
    }
    if (!Array.isArray(payload?.ids)) {
      if (this.ids.size > 0) return;
      throw new HttpError(503, '作品目录数据不完整，请稍后重试。');
    }
    const nextIds = new Set();
    const samples = [];
    for (const raw of payload.ids) {
      if (typeof raw === 'string' && WORK_ID_RE.test(raw)) {
        nextIds.add(raw);
        if (samples.length < 6) samples.push(raw);
      }
    }
    if (nextIds.size === 0) {
      if (this.ids.size > 0) return;
      throw new HttpError(503, '作品目录为空，请稍后重试。');
    }
    this.ids = nextIds;
    this.sampleIds = samples;
    this.updatedAt = typeof payload.updatedAt === 'string' ? payload.updatedAt : null;
    this.lastLoadedAt = Date.now();
  }

  async assertAllValid(workIds) {
    await this.ensureLoaded(false);
    let missing = workIds.filter((id) => !this.ids.has(id));
    if (missing.length > 0 && Date.now() - this.lastRefreshAttemptAt >= this.missRefreshCooldownMs) {
      await this.ensureLoaded(true);
      missing = workIds.filter((id) => !this.ids.has(id));
    }
    if (missing.length > 0) {
      throw new HttpError(404, '作品尚未同步，请稍后重试。');
    }
  }

  async getSummary() {
    try {
      await this.ensureLoaded(false);
    } catch {
      // Non-fatal for diagnostic summary
    }
    return {
      catalogCount: this.ids.size,
      catalogUpdatedAt: this.updatedAt,
      sampleWorkIds: this.sampleIds,
    };
  }
}

class LruCache {
  constructor({ maxEntries = 3000, ttlMs = 10 * 60 * 1000 } = {}) {
    this.maxEntries = maxEntries;
    this.ttlMs = ttlMs;
    this.map = new Map();
  }

  get(key) {
    const entry = this.map.get(key);
    if (!entry) return undefined;
    if (Date.now() - entry.cachedAt > this.ttlMs) {
      this.map.delete(key);
      return undefined;
    }
    // Refresh recency
    this.map.delete(key);
    this.map.set(key, entry);
    return entry.value;
  }

  set(key, value) {
    if (this.map.has(key)) this.map.delete(key);
    this.map.set(key, { value, cachedAt: Date.now() });
    if (this.map.size > this.maxEntries) {
      const oldestKey = this.map.keys().next().value;
      this.map.delete(oldestKey);
    }
  }
}

/**
 * Firestore-backed likes store with in-memory aggregate count cache and LRU
 * visitor cache. Optimized for Cloud Run Starter Tier (1 max instance):
 * - Warm /api/counts (anonymous) and /api/ranking perform 0 Firestore reads.
 * - Authenticated visitors read their own single document at most once per cache window.
 * - Only works with count > 0 exist in work_counts, keeping cold-start reads minimal.
 */
export class FirestoreLikesStore {
  constructor({
    projectId,
    databaseId,
    countsTtlMs = 10 * 60 * 1000,
    visitorCacheSize = 3000,
    visitorTtlMs = 10 * 60 * 1000,
    rankingPageSize = 1000,
  }) {
    const app = getApps().length
      ? getApp()
      : initializeApp(projectId ? { projectId } : undefined);
    this.db = getFirestore(app, databaseId);
    this.countsCol = this.db.collection('work_counts');
    this.visitorsCol = this.db.collection('visitors');
    this.countsTtlMs = countsTtlMs;
    this.rankingPageSize = rankingPageSize;
    this.countsMap = new Map();
    this.countsLoadedAt = 0;
    this.countsLoadPromise = null;
    this.visitorCache = new LruCache({ maxEntries: visitorCacheSize, ttlMs: visitorTtlMs });
  }

  async ensureCountsLoaded(force = false) {
    const now = Date.now();
    if (!force && this.countsLoadedAt > 0 && now - this.countsLoadedAt < this.countsTtlMs) {
      return;
    }
    if (this.countsLoadPromise) return this.countsLoadPromise;
    this.countsLoadPromise = (async () => {
      const snap = await this.countsCol.get();
      const next = new Map();
      for (const doc of snap.docs) {
        const data = doc.data();
        const count = Number(data?.count);
        if (WORK_ID_RE.test(doc.id) && Number.isSafeInteger(count) && count > 0) {
          next.set(doc.id, count);
        }
      }
      this.countsMap = next;
      this.countsLoadedAt = Date.now();
    })().finally(() => {
      this.countsLoadPromise = null;
    });
    return this.countsLoadPromise;
  }

  async createVisitor() {
    const token = crypto.randomBytes(32).toString('hex');
    const visitorHash = hashVisitorToken(token);
    const now = new Date().toISOString();
    await this.visitorsCol.doc(visitorHash).create({
      likedIds: [],
      createdAt: now,
      updatedAt: now,
    });
    this.visitorCache.set(visitorHash, new Set());
    return { token };
  }

  async _getVisitorLikedSet(token) {
    if (!TOKEN_RE.test(token || '')) {
      throw new HttpError(401, '点赞标识已失效，请刷新后重试。');
    }
    const visitorHash = hashVisitorToken(token);
    const cached = this.visitorCache.get(visitorHash);
    if (cached !== undefined) return cached;

    const snap = await this.visitorsCol.doc(visitorHash).get();
    if (!snap.exists) {
      throw new HttpError(401, '点赞标识已失效，请刷新后重试。');
    }
    const rawIds = Array.isArray(snap.data()?.likedIds) ? snap.data().likedIds : [];
    const likedSet = new Set(rawIds.filter((id) => typeof id === 'string' && WORK_ID_RE.test(id)));
    this.visitorCache.set(visitorHash, likedSet);
    return likedSet;
  }

  async getCounts(workIds, token = null) {
    await this.ensureCountsLoaded(false);
    const likedSet = token !== null ? await this._getVisitorLikedSet(token) : null;
    const items = {};
    for (const id of workIds) {
      items[id] = {
        count: this.countsMap.get(id) || 0,
        liked: likedSet ? likedSet.has(id) : false,
      };
    }
    return { items };
  }

  async setLike(token, workId, desired) {
    if (!TOKEN_RE.test(token || '')) {
      throw new HttpError(401, '点赞标识已失效，请刷新后重试。');
    }
    await this.ensureCountsLoaded(false);
    const visitorHash = hashVisitorToken(token);
    const visitorRef = this.visitorsCol.doc(visitorHash);
    const workRef = this.countsCol.doc(workId);
    const now = new Date().toISOString();

    const result = await this.db.runTransaction(async (tx) => {
      const [visitorSnap, workSnap] = await Promise.all([tx.get(visitorRef), tx.get(workRef)]);
      if (!visitorSnap.exists) {
        throw new HttpError(401, '点赞标识已失效，请刷新后重试。');
      }
      const rawIds = Array.isArray(visitorSnap.data()?.likedIds) ? visitorSnap.data().likedIds : [];
      const likedSet = new Set(rawIds.filter((id) => typeof id === 'string' && WORK_ID_RE.test(id)));
      const currentCount = workSnap.exists ? Math.max(0, Number(workSnap.data()?.count) || 0) : 0;
      const currentlyLiked = likedSet.has(workId);

      if (currentlyLiked === desired) {
        return { count: currentCount, liked: desired, likedSet };
      }

      const nextCount = desired ? currentCount + 1 : Math.max(0, currentCount - 1);
      if (desired) likedSet.add(workId);
      else likedSet.delete(workId);

      tx.set(
        visitorRef,
        {
          likedIds: [...likedSet],
          updatedAt: now,
        },
        { merge: true }
      );

      if (nextCount > 0) {
        tx.set(workRef, {
          workId,
          count: nextCount,
          updatedAt: now,
        });
      } else if (workSnap.exists) {
        tx.delete(workRef);
      }

      return { count: nextCount, liked: desired, likedSet };
    });

    if (result.count > 0) this.countsMap.set(workId, result.count);
    else this.countsMap.delete(workId);
    this.visitorCache.set(visitorHash, result.likedSet);

    return { count: result.count, liked: result.liked };
  }

  async getRanking(after = '') {
    await this.ensureCountsLoaded(false);
    return buildRankingPage(this.countsMap, after, this.rankingPageSize);
  }

  async getStats() {
    await this.ensureCountsLoaded(false);
    let totalLikes = 0;
    for (const c of this.countsMap.values()) totalLikes += c;
    return {
      likedWorksCount: this.countsMap.size,
      totalLikes,
    };
  }
}

/**
 * Pure in-memory store with the exact same semantics for automated tests.
 */
export class MemoryLikesStore {
  constructor({ rankingPageSize = 1000 } = {}) {
    this.countsMap = new Map();
    this.visitors = new Map();
    this.rankingPageSize = rankingPageSize;
  }

  async createVisitor() {
    const token = crypto.randomBytes(32).toString('hex');
    this.visitors.set(hashVisitorToken(token), new Set());
    return { token };
  }

  async getCounts(workIds, token = null) {
    let likedSet = null;
    if (token !== null) {
      if (!TOKEN_RE.test(token || '')) {
        throw new HttpError(401, '点赞标识已失效，请刷新后重试。');
      }
      likedSet = this.visitors.get(hashVisitorToken(token));
      if (!likedSet) {
        throw new HttpError(401, '点赞标识已失效，请刷新后重试。');
      }
    }
    const items = {};
    for (const id of workIds) {
      items[id] = {
        count: this.countsMap.get(id) || 0,
        liked: likedSet ? likedSet.has(id) : false,
      };
    }
    return { items };
  }

  async setLike(token, workId, desired) {
    if (!TOKEN_RE.test(token || '')) {
      throw new HttpError(401, '点赞标识已失效，请刷新后重试。');
    }
    const likedSet = this.visitors.get(hashVisitorToken(token));
    if (!likedSet) {
      throw new HttpError(401, '点赞标识已失效，请刷新后重试。');
    }
    const currentCount = this.countsMap.get(workId) || 0;
    const currentlyLiked = likedSet.has(workId);
    if (currentlyLiked === desired) {
      return { count: currentCount, liked: desired };
    }
    const nextCount = desired ? currentCount + 1 : Math.max(0, currentCount - 1);
    if (desired) likedSet.add(workId);
    else likedSet.delete(workId);

    if (nextCount > 0) this.countsMap.set(workId, nextCount);
    else this.countsMap.delete(workId);

    return { count: nextCount, liked: desired };
  }

  async getRanking(after = '') {
    return buildRankingPage(this.countsMap, after, this.rankingPageSize);
  }

  async getStats() {
    let totalLikes = 0;
    for (const c of this.countsMap.values()) totalLikes += c;
    return { likedWorksCount: this.countsMap.size, totalLikes };
  }
}

export function buildRankingPage(countsMap, after = '', pageSize = 1000) {
  const rows = [];
  for (const [workId, count] of countsMap.entries()) {
    if (count > 0 && (!after || workId > after)) {
      rows.push([workId, count]);
    }
  }
  rows.sort((a, b) => (a[0] < b[0] ? -1 : a[0] > b[0] ? 1 : 0));
  const hasMore = rows.length > pageSize;
  const page = hasMore ? rows.slice(0, pageSize) : rows;
  return {
    items: page.map(([work_id, count]) => ({ work_id, count })),
    nextCursor: hasMore ? page[page.length - 1][0] : null,
  };
}
