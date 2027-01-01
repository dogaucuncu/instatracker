/**
 * api.js — Backend API wrapper
 * All fetch calls to the FastAPI backend go through here.
 */

const API_BASE = '';  // same origin

/** Pull a readable sentence out of whatever shape the error came back in. */
function messageFrom(data) {
  if (!data || typeof data !== 'object') return '';
  const { detail, message } = data;
  if (typeof detail === 'string') return detail;
  return typeof message === 'string' ? message : '';
}

const api = {
  async _fetch(path, options = {}, again = true) {
    const res = await fetch(API_BASE + path, {
      headers: { 'Content-Type': 'application/json', ...options.headers },
      ...options,
    }).catch(() => {
      // The browser's own text for this is English ("Failed to fetch").
      throw new Error('Sunucuya ulaşılamadı. InstaTracker penceresi kapanmış olabilir.');
    });
    const data = await res.json().catch(() => ({}));
    if (!res.ok) {
      const err = new Error(messageFrom(data) || `Sunucu ${res.status} döndü.`);
      // Callers decide by status, not by message text: 401 means the session
      // is gone, 409 that another Instagram operation is in progress.
      err.status = res.status;
      if (res.status === 401 && again && await api.onUnauthorized()) {
        return this._fetch(path, options, false);
      }
      throw err;
    }
    return data;
  },

  /**
   * Set by app.js. Called on a 401, which is answered before anything is done:
   * resolves to true if the server is signed in again and the request can be
   * sent once more, or has taken the reader to sign-in otherwise.
   */
  onUnauthorized: async () => false,

  /** The newest rows of a list, or with `before` the ones older than that id. */
  _list(path, limit, before) {
    return this._fetch(`${path}?limit=${limit}` + (before ? `&before=${before}` : ''));
  },

  // ── Auth ──────────────────────────────────────────────────
  authStatus()           { return this._fetch('/api/auth/status'); },
  login(username, password) {
    return this._fetch('/api/auth/login', {
      method: 'POST',
      body: JSON.stringify({ username, password }),
    });
  },
  challengeRetry() {
    return this._fetch('/api/auth/challenge-retry', { method: 'POST' });
  },
  verify2fa(code) {
    return this._fetch('/api/auth/2fa', {
      method: 'POST',
      body: JSON.stringify({ code }),
    });
  },
  logout() {
    return this._fetch('/api/auth/logout', { method: 'POST' });
  },

  // ── Scan ──────────────────────────────────────────────────
  startScan()   { return this._fetch('/api/scan/start', { method: 'POST' }); },
  scanStatus()  { return this._fetch('/api/scan/status'); },
  scanHistory(limit, before) { return this._list('/api/scan/history', limit, before); },

  // ── Dashboard ─────────────────────────────────────────────
  dashboardStats()  { return this._fetch('/api/dashboard/stats'); },
  getUnfollowers(limit, before)  { return this._list('/api/events/unfollowers', limit, before); },
  getBlockers(limit, before)     { return this._list('/api/events/blockers', limit, before); },
  getDeactivated(limit, before)  { return this._list('/api/events/deactivated', limit, before); },
  getNewFollowers(limit, before) { return this._list('/api/events/new-followers', limit, before); },

  // ── Actions ───────────────────────────────────────────────
  unfollowUser(user_pk, username) {
    return this._fetch('/api/actions/unfollow', {
      method: 'POST',
      body: JSON.stringify({ user_pk, username }),
    });
  },
};
