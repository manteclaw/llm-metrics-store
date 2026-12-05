#!/usr/bin/env python3
"""SQLite metrics store for multi-provider LLM calls.

Log every call's provider, model, latency, success/failure, token counts
and cost estimate into a local SQLite database, then query it back:
per-provider stats, a prompt-hash response cache, and a daily summary.

This is a *persistence* layer only. It places no calls, routes nothing,
and retries nothing — whatever code you already use to talk to providers
writes rows here, and this class is what you ask when you want to know
which provider has actually been fast, reliable, or cheap this week.

Cost figures are caller-supplied estimates, stored exactly as given.
They are bookkeeping, not billing truth — your provider invoice is the
billing truth.

Stdlib-only Python 3.10+. The database path defaults to ./metrics.db
and can be overridden with the METRICS_DB environment variable or the
db_path constructor argument.
"""
import hashlib
import json
import os
import sqlite3
import sys
from datetime import datetime, timedelta

# Register datetime adapter for Python 3.12+
sqlite3.register_adapter(datetime, lambda dt: dt.isoformat())

DB_PATH = os.environ.get("METRICS_DB", "metrics.db")


class MetricsStore:
    def __init__(self, db_path=DB_PATH):
        self.db_path = str(db_path)
        parent = os.path.dirname(self.db_path)
        if parent:
            os.makedirs(parent, exist_ok=True)
        self._init_db()

    def _init_db(self):
        with sqlite3.connect(self.db_path) as conn:
            conn.executescript("""
                CREATE TABLE IF NOT EXISTS calls (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    provider TEXT NOT NULL,
                    model TEXT,
                    prompt_hash TEXT,
                    prompt_tokens INTEGER,
                    completion_tokens INTEGER,
                    latency_ms REAL,
                    success INTEGER,
                    error TEXT,
                    task_type TEXT,
                    cost_estimate REAL,
                    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                );
                CREATE INDEX IF NOT EXISTS idx_calls_provider ON calls(provider);
                CREATE INDEX IF NOT EXISTS idx_calls_created ON calls(created_at);
                CREATE INDEX IF NOT EXISTS idx_calls_success ON calls(success);

                CREATE TABLE IF NOT EXISTS provider_stats (
                    provider TEXT PRIMARY KEY,
                    total_calls INTEGER DEFAULT 0,
                    successful_calls INTEGER DEFAULT 0,
                    avg_latency_ms REAL,
                    avg_prompt_tokens REAL,
                    avg_completion_tokens REAL,
                    total_cost REAL DEFAULT 0,
                    last_success TIMESTAMP,
                    last_failure TIMESTAMP,
                    weight REAL DEFAULT 1.0,
                    updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                );

                CREATE TABLE IF NOT EXISTS cache (
                    prompt_hash TEXT PRIMARY KEY,
                    provider TEXT,
                    model TEXT,
                    response TEXT,
                    prompt_tokens INTEGER,
                    completion_tokens INTEGER,
                    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                    expires_at TIMESTAMP
                );
                CREATE INDEX IF NOT EXISTS idx_cache_expires ON cache(expires_at);

                CREATE TABLE IF NOT EXISTS daily_summary (
                    date TEXT PRIMARY KEY,
                    total_calls INTEGER DEFAULT 0,
                    successful_calls INTEGER DEFAULT 0,
                    total_cost REAL DEFAULT 0,
                    total_tokens INTEGER DEFAULT 0,
                    avg_latency_ms REAL,
                    providers_used TEXT
                );
            """)

    @staticmethod
    def prompt_hash(prompt):
        """Stable short hash used to key the response cache."""
        return hashlib.sha256(prompt.encode()).hexdigest()[:16]

    def log_call(self, provider, model, prompt, success, latency_ms,
                 prompt_tokens=0, completion_tokens=0, error=None,
                 task_type="general", cost_estimate=0.0):
        ph = self.prompt_hash(prompt)
        with sqlite3.connect(self.db_path) as conn:
            conn.execute("""
                INSERT INTO calls (provider, model, prompt_hash, prompt_tokens,
                    completion_tokens, latency_ms, success, error, task_type,
                    cost_estimate)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """, (provider, model, ph, prompt_tokens, completion_tokens,
                  latency_ms, int(success), error, task_type, cost_estimate))

            # Update provider_stats (expressions see pre-update values,
            # so the running average below is over the old totals).
            conn.execute("""
                INSERT INTO provider_stats (provider, total_calls,
                    successful_calls, avg_latency_ms, total_cost)
                VALUES (?, 1, ?, ?, ?)
                ON CONFLICT(provider) DO UPDATE SET
                    total_calls = total_calls + 1,
                    successful_calls = successful_calls + ?,
                    avg_latency_ms =
                        (avg_latency_ms * total_calls + ?) / (total_calls + 1),
                    total_cost = total_cost + ?,
                    last_success = CASE WHEN ? = 1
                        THEN CURRENT_TIMESTAMP ELSE last_success END,
                    last_failure = CASE WHEN ? = 0
                        THEN CURRENT_TIMESTAMP ELSE last_failure END,
                    updated_at = CURRENT_TIMESTAMP
            """, (provider, int(success), latency_ms, cost_estimate,
                  int(success), latency_ms, cost_estimate,
                  int(success), int(success)))

    def get_provider_stats(self, hours=24):
        cutoff = (datetime.now() - timedelta(hours=hours)).strftime(
            '%Y-%m-%d %H:%M:%S')
        with sqlite3.connect(self.db_path) as conn:
            conn.row_factory = sqlite3.Row
            rows = conn.execute("""
                SELECT provider,
                    COUNT(*) as calls,
                    SUM(success) as successes,
                    AVG(latency_ms) as avg_latency,
                    AVG(prompt_tokens) as avg_prompt_tokens,
                    AVG(completion_tokens) as avg_completion_tokens,
                    SUM(cost_estimate) as total_cost
                FROM calls
                WHERE created_at > ?
                GROUP BY provider
            """, (cutoff,)).fetchall()
        return [dict(r) for r in rows]

    def get_success_rate(self, provider, hours=24):
        cutoff = (datetime.now() - timedelta(hours=hours)).strftime(
            '%Y-%m-%d %H:%M:%S')
        with sqlite3.connect(self.db_path) as conn:
            row = conn.execute("""
                SELECT SUM(success) as s, COUNT(*) as c FROM calls
                WHERE provider = ? AND created_at > ?
            """, (provider, cutoff)).fetchone()
        if row and row[1] > 0:
            return row[0] / row[1]
        return 1.0  # No data yet: default optimistic

    def get_avg_latency(self, provider, hours=24):
        cutoff = datetime.now() - timedelta(hours=hours)
        with sqlite3.connect(self.db_path) as conn:
            row = conn.execute("""
                SELECT AVG(latency_ms) FROM calls
                WHERE provider = ? AND success = 1 AND created_at > ?
            """, (provider, cutoff)).fetchone()
        return row[0] or 500.0  # No data yet: default 500ms

    def get_weighted_rankings(self):
        """Providers sorted by composite score (success rate / latency)."""
        stats = self.get_provider_stats(hours=1)  # Last hour: responsiveness
        scored = []
        for s in stats:
            provider = s["provider"]
            success = s.get("successes", 0) / max(s.get("calls", 1), 1)
            latency = s.get("avg_latency", 500)
            score = success / (latency / 1000 + 0.1)
            scored.append({
                "provider": provider,
                "score": score,
                "success_rate": success,
                "avg_latency_ms": latency,
                "calls": s.get("calls", 0)
            })
        scored.sort(key=lambda x: x["score"], reverse=True)
        return scored

    def cache_get(self, prompt_hash):
        with sqlite3.connect(self.db_path) as conn:
            conn.row_factory = sqlite3.Row
            row = conn.execute("""
                SELECT * FROM cache
                WHERE prompt_hash = ? AND expires_at > CURRENT_TIMESTAMP
            """, (prompt_hash,)).fetchone()
        return dict(row) if row else None

    def cache_set(self, prompt_hash, provider, model, response,
                  prompt_tokens=0, completion_tokens=0, ttl_minutes=60):
        # Store in CURRENT_TIMESTAMP's format ('YYYY-MM-DD HH:MM:SS') so
        # the string comparison in cache_get/prune_cache is correct —
        # an ISO 'T' separator would sort after the space and make
        # expired rows look live.
        expires = (datetime.now() + timedelta(minutes=ttl_minutes)).strftime(
            '%Y-%m-%d %H:%M:%S')
        with sqlite3.connect(self.db_path) as conn:
            conn.execute("""
                INSERT INTO cache (prompt_hash, provider, model, response,
                    prompt_tokens, completion_tokens, expires_at)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(prompt_hash) DO UPDATE SET
                    provider=excluded.provider, model=excluded.model,
                    response=excluded.response,
                    prompt_tokens=excluded.prompt_tokens,
                    completion_tokens=excluded.completion_tokens,
                    created_at=CURRENT_TIMESTAMP,
                    expires_at=excluded.expires_at
            """, (prompt_hash, provider, model, response, prompt_tokens,
                  completion_tokens, expires))

    def prune_cache(self):
        with sqlite3.connect(self.db_path) as conn:
            cur = conn.execute(
                "DELETE FROM cache WHERE expires_at < CURRENT_TIMESTAMP")
            return cur.rowcount

    def daily_summary(self):
        """Roll today's calls into the daily_summary table; return the row."""
        today = datetime.now().strftime("%Y-%m-%d")
        with sqlite3.connect(self.db_path) as conn:
            row = conn.execute("""
                SELECT COUNT(*) as calls, SUM(success) as successes,
                       AVG(latency_ms) as avg_latency,
                       SUM(cost_estimate) as total_cost,
                       SUM(prompt_tokens + completion_tokens) as total_tokens,
                       GROUP_CONCAT(DISTINCT provider) as providers
                FROM calls WHERE date(created_at) = ?
            """, (today,)).fetchone()
            conn.execute("""
                INSERT INTO daily_summary (date, total_calls, successful_calls,
                    total_cost, total_tokens, avg_latency_ms, providers_used)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(date) DO UPDATE SET
                    total_calls=excluded.total_calls,
                    successful_calls=excluded.successful_calls,
                    total_cost=excluded.total_cost,
                    total_tokens=excluded.total_tokens,
                    avg_latency_ms=excluded.avg_latency_ms,
                    providers_used=excluded.providers_used
            """, (today, row[0] or 0, row[1] or 0, row[3] or 0.0,
                  row[4] or 0, row[2] or 0, row[5] or ""))
            conn.row_factory = sqlite3.Row
            out = conn.execute("SELECT * FROM daily_summary WHERE date = ?",
                               (today,)).fetchone()
        return dict(out) if out else None

    def dashboard(self):
        """Print a one-pane status view."""
        stats = self.get_provider_stats(hours=24)
        rankings = self.get_weighted_rankings()
        print("=" * 60)
        print(f"24h Provider Stats  |  {datetime.now().strftime('%Y-%m-%d %H:%M')}")
        print("=" * 60)
        for s in stats:
            rate = s.get("successes", 0) / max(s.get("calls", 1), 1) * 100
            print(f"  {s['provider']:12s} | {s['calls']:4d} calls | "
                  f"{rate:5.1f}% | {s.get('avg_latency', 0):.0f}ms | "
                  f"${s.get('total_cost', 0):.4f}")
        print("-" * 60)
        print("Weighted Rankings (last hour):")
        for i, r in enumerate(rankings[:5], 1):
            print(f"  {i}. {r['provider']:12s} | score={r['score']:.2f} | "
                  f"{r['success_rate'] * 100:.0f}% | {r['avg_latency_ms']:.0f}ms")
        print("=" * 60)


def main(argv=None):
    argv = list(sys.argv[1:] if argv is None else argv)
    store = MetricsStore()
    cmd = argv[0] if argv else "dashboard"
    if cmd == "dashboard":
        store.dashboard()
    elif cmd == "summary":
        store.daily_summary()
        with sqlite3.connect(store.db_path) as conn:
            conn.row_factory = sqlite3.Row
            rows = conn.execute(
                "SELECT * FROM daily_summary ORDER BY date DESC LIMIT 7"
            ).fetchall()
        for r in rows:
            print(json.dumps(dict(r), indent=2))
    elif cmd == "prune-cache":
        print(f"Pruned {store.prune_cache()} expired cache rows")
    else:
        print(__doc__)
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
