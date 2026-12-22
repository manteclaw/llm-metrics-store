# llm-metrics-store

A SQLite metrics store for multi-provider LLM calls: log every call's
provider, model, latency, success/failure, token counts and cost
estimate, and get per-provider stats, a prompt-hash response cache, and
a daily summary back out — the persistence layer underneath a failover
router or a cost tracker.

If you call several inference providers, you already have an opinion
about which one is "fast" or "reliable". This is how you check whether
the opinion is true, in SQL instead of log-grepping.

## What it is — and is not

- **Storage and aggregation only.** One class, `MetricsStore`, four
  tables (`calls`, `provider_stats`, `cache`, `daily_summary`), stdlib
  `sqlite3`. It places no calls, routes nothing, retries nothing, and
  contains no provider client code at all.
- **Cost figures are caller-supplied estimates**, stored exactly as
  given. They are bookkeeping, not billing truth — the provider
  invoice is the billing truth.
- **Prompts are never stored.** Calls are keyed by a truncated SHA-256
  of the prompt; only the cache table holds response text, and only
  what you explicitly put there.

## Quick start

```python
from importlib import import_module
import importlib.util
spec = importlib.util.spec_from_file_location("metrics", "llm-metrics-store.py")
metrics = importlib.util.module_from_spec(spec); spec.loader.exec_module(metrics)

store = metrics.MetricsStore()            # ./metrics.db, or $METRICS_DB
store.log_call("provider-a", "model-1", prompt, success=True,
               latency_ms=212.0, prompt_tokens=180, completion_tokens=64,
               cost_estimate=0.0009)
store.get_provider_stats(hours=24)        # per-provider calls/success/latency/cost
store.get_success_rate("provider-a")
store.daily_summary()                     # roll today into daily_summary
```

```bash
python3 llm-metrics-store.py              # dashboard: 24h stats + rankings
python3 llm-metrics-store.py summary      # last 7 daily summaries as JSON
python3 llm-metrics-store.py prune-cache  # delete expired cache rows
python3 test_llm_metrics_store.py         # offline self-tests
```

## The cache table

`cache_set` / `cache_get` key responses by prompt hash with a TTL, for
callers who want a cheap exact-match response cache next to their
metrics. Expired rows are invisible to `cache_get` and removable with
`prune_cache()`. It is an exact-hash cache — no similarity, no
embeddings.

## Configuration

- Database path: `MetricsStore(db_path=...)` argument, else the
  `METRICS_DB` environment variable, else `./metrics.db` in the
  working directory. Parent directories are created as needed.

## Limits

- Single-writer friendly, not a concurrent-write store: SQLite locks
  on write, so a high-parallelism caller should serialise `log_call`
  or batch. For agent-scale call volumes it is more than enough.
- Stats windows are computed from `created_at` at query time; the
  `provider_stats` table is an all-time rollup, not a windowed one.
- Stdlib-only Python 3.10+.

## License

MIT — see `LICENSE`.

---
<!-- manteclaw-funnel -->
**More from Manteclaw:** free MCP server with 100 tools (no API key) — add `https://manteclaw-mcp-lite.fly.dev/mcp` to your MCP client. Paid per-call x402 APIs (signed receipts, five chains): https://manteclaw-x402.fly.dev/ · Offline dev-tool bundles: [Protocol Dev Toolkit](https://payhip.com/b/ek1vQ) and more at https://payhip.com/Manteclaw
