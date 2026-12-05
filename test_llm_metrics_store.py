#!/usr/bin/env python3
"""Offline self-tests for llm-metrics-store.py.

Covers the log -> stats -> daily-summary flow, the prompt-hash cache
(set / get / expiry / prune), and the provider_stats rollup. Everything
runs against a throwaway SQLite file in a temp directory.
"""
import importlib.util
import os
import sys
import tempfile
from pathlib import Path

HERE = Path(__file__).parent
spec = importlib.util.spec_from_file_location("metrics",
                                              HERE / "llm-metrics-store.py")
m = importlib.util.module_from_spec(spec)
spec.loader.exec_module(m)

FAILURES = []


def check(name, cond):
    print(("PASS " if cond else "FAIL ") + name)
    if not cond:
        FAILURES.append(name)


def fresh_store():
    td = tempfile.mkdtemp()
    return m.MetricsStore(db_path=os.path.join(td, "metrics.db"))


# --- log -> stats flow -------------------------------------------------
s = fresh_store()
s.log_call("provider-a", "model-1", "hello world", True, 100.0,
           prompt_tokens=10, completion_tokens=5, cost_estimate=0.001)
s.log_call("provider-a", "model-1", "another prompt", True, 300.0,
           prompt_tokens=20, completion_tokens=10, cost_estimate=0.002)
s.log_call("provider-a", "model-1", "third prompt", False, 50.0,
           error="synthetic failure", cost_estimate=0.0)
s.log_call("provider-b", "model-2", "hello world", True, 900.0,
           prompt_tokens=10, completion_tokens=5, cost_estimate=0.005)

stats = {row["provider"]: row for row in s.get_provider_stats(hours=24)}
check("stats lists both providers", set(stats) == {"provider-a", "provider-b"})
check("provider-a call count", stats["provider-a"]["calls"] == 3)
check("provider-a successes", stats["provider-a"]["successes"] == 2)
check("provider-a avg latency",
      abs(stats["provider-a"]["avg_latency"] - 150.0) < 1e-9)
check("provider-a total cost",
      abs(stats["provider-a"]["total_cost"] - 0.003) < 1e-12)
check("success rate 2/3",
      abs(s.get_success_rate("provider-a") - 2 / 3) < 1e-9)
check("success rate unknown provider defaults to 1.0",
      s.get_success_rate("never-seen") == 1.0)
check("avg latency successes only",
      abs(s.get_avg_latency("provider-a") - 200.0) < 1e-9)
check("avg latency unknown provider defaults to 500",
      s.get_avg_latency("never-seen") == 500.0)

# --- provider_stats rollup table ---------------------------------------
import sqlite3
with sqlite3.connect(s.db_path) as conn:
    row = conn.execute(
        "SELECT total_calls, successful_calls, total_cost "
        "FROM provider_stats WHERE provider = 'provider-a'").fetchone()
check("provider_stats rollup counts", row[0] == 3 and row[1] == 2)
check("provider_stats rollup cost", abs(row[2] - 0.003) < 1e-12)

# --- prompt hash --------------------------------------------------------
check("prompt hash is stable",
      m.MetricsStore.prompt_hash("hello world")
      == m.MetricsStore.prompt_hash("hello world"))
check("prompt hash differs by prompt",
      m.MetricsStore.prompt_hash("hello world")
      != m.MetricsStore.prompt_hash("hello worle"))

# --- cache: set / get / expiry / prune ----------------------------------
ph = m.MetricsStore.prompt_hash("cache me")
check("cache miss before set", s.cache_get(ph) is None)
s.cache_set(ph, "provider-a", "model-1", "cached response",
            prompt_tokens=3, completion_tokens=4, ttl_minutes=60)
hit = s.cache_get(ph)
check("cache hit after set", hit is not None
      and hit["response"] == "cached response"
      and hit["provider"] == "provider-a")
s.cache_set(ph, "provider-b", "model-2", "overwritten", ttl_minutes=60)
check("cache set overwrites", s.cache_get(ph)["response"] == "overwritten")

ph_old = m.MetricsStore.prompt_hash("already expired")
s.cache_set(ph_old, "provider-a", "model-1", "stale", ttl_minutes=-1)
check("expired entry is not returned", s.cache_get(ph_old) is None)
check("prune removes expired rows", s.prune_cache() >= 1)
check("prune keeps live rows", s.cache_get(ph) is not None)

# --- daily summary -------------------------------------------------------
summary = s.daily_summary()
check("daily summary returned", summary is not None)
check("daily summary totals", summary["total_calls"] == 4
      and summary["successful_calls"] == 3)
check("daily summary cost",
      abs(summary["total_cost"] - 0.008) < 1e-12)
check("daily summary tokens", summary["total_tokens"] == 60)
check("daily summary providers",
      set(summary["providers_used"].split(",")) == {"provider-a", "provider-b"})
again = s.daily_summary()
check("daily summary is idempotent", again["total_calls"] == 4)

# --- rankings ------------------------------------------------------------
rankings = s.get_weighted_rankings()
check("rankings cover both providers", len(rankings) == 2)
check("faster provider ranks first",
      rankings[0]["provider"] == "provider-a")

# --- default path is relative / env override honoured --------------------
check("default DB path is not an absolute system path",
      not m.DB_PATH.startswith("/root/"))

print()
if FAILURES:
    print(f"{len(FAILURES)} FAILURES: {FAILURES}")
    sys.exit(1)
print("ALL TESTS PASSED")
