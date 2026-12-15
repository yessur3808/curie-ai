"""Adaptive Proactive Timing, Category, and Channel Contextual Bandit.

Learns each owner's natural rhythm—which hours of the day, proactive message
categories, and channels actually receive engagement vs. silence—using a
persisted Beta-Bernoulli model. Defaults strictly to a neutral 1.0 multiplier
when no observations exist so behavior is deterministic and surprise-free.
"""

from __future__ import annotations

from datetime import datetime, timezone
import logging
from typing import Any

logger = logging.getLogger(__name__)


def _bucket_keys(
    *, hour: int | None = None, category: str = "", channel: str = ""
) -> list[str]:
    keys: list[str] = []
    if hour is not None:
        keys.append(f"hour:{int(hour) % 24:02d}")
    clean_cat = str(category or "").strip().casefold()[:40]
    if clean_cat:
        keys.append(f"cat:{clean_cat}")
    clean_chan = str(channel or "").strip().casefold()[:32]
    if clean_chan:
        keys.append(f"chan:{clean_chan}")
    return keys


def record_proactive_impression(
    owner_id: str,
    *,
    hour: int | None = None,
    category: str = "",
    channel: str = "",
) -> int:
    """Record that a proactive message was sent in the given context buckets."""
    owner = str(owner_id or "").strip()
    keys = _bucket_keys(hour=hour, category=category, channel=channel)
    if not owner or not keys:
        return 0
    now = datetime.now(timezone.utc).isoformat()
    from memory import local_store

    updated = 0
    with local_store._LOCK, local_store._managed_connection() as conn:
        for key in keys:
            conn.execute(
                "INSERT INTO proactive_bandit_stats("
                "owner_id, bucket_key, alpha, beta, impressions, engagements, updated_at"
                ") VALUES(?,?,2.0,2.0,1,0,?) "
                "ON CONFLICT(owner_id, bucket_key) DO UPDATE SET "
                "impressions = impressions + 1, "
                "beta = beta + 0.35, "
                "updated_at = excluded.updated_at",
                (owner, key, now),
            )
            updated += 1
    return updated


def record_proactive_engagement(
    owner_id: str,
    *,
    hour: int | None = None,
    category: str = "",
    channel: str = "",
    engaged: bool = True,
) -> int:
    """Reinforce (engaged=True) or penalize (engaged=False) contextual buckets."""
    owner = str(owner_id or "").strip()
    keys = _bucket_keys(hour=hour, category=category, channel=channel)
    if not owner or not keys:
        return 0
    now = datetime.now(timezone.utc).isoformat()
    from memory import local_store

    updated = 0
    with local_store._LOCK, local_store._managed_connection() as conn:
        for key in keys:
            if engaged:
                conn.execute(
                    "INSERT INTO proactive_bandit_stats("
                    "owner_id, bucket_key, alpha, beta, impressions, engagements, updated_at"
                    ") VALUES(?,?,3.0,2.0,1,1,?) "
                    "ON CONFLICT(owner_id, bucket_key) DO UPDATE SET "
                    "alpha = alpha + 1.0, "
                    "beta = MAX(1.0, beta - 0.35), "
                    "engagements = engagements + 1, "
                    "updated_at = excluded.updated_at",
                    (owner, key, now),
                )
            else:
                conn.execute(
                    "INSERT INTO proactive_bandit_stats("
                    "owner_id, bucket_key, alpha, beta, impressions, engagements, updated_at"
                    ") VALUES(?,?,2.0,3.0,1,0,?) "
                    "ON CONFLICT(owner_id, bucket_key) DO UPDATE SET "
                    "beta = beta + 1.0, "
                    "updated_at = excluded.updated_at",
                    (owner, key, now),
                )
            updated += 1
    return updated


def proactive_affinity_score(
    owner_id: str,
    *,
    hour: int | None = None,
    category: str = "",
    channel: str = "",
) -> float:
    """Return a bounded priority multiplier in [0.65, 1.30] (1.0 when unobserved)."""
    owner = str(owner_id or "").strip()
    keys = _bucket_keys(hour=hour, category=category, channel=channel)
    if not owner or not keys:
        return 1.0
    import json
    from memory import local_store

    try:
        with local_store._LOCK, local_store._managed_read_connection() as conn:
            rows = conn.execute(
                "SELECT bucket_key, alpha, beta, impressions "
                "FROM proactive_bandit_stats WHERE owner_id=? "
                "AND bucket_key IN (SELECT value FROM json_each(?))",
                (owner, json.dumps(keys)),
            ).fetchall()
    except Exception:
        return 1.0

    means: list[float] = []
    for row in rows:
        impressions = int(row["impressions"] or 0)
        if impressions < 1:
            continue
        alpha = max(0.5, float(row["alpha"] or 2.0))
        beta = max(0.5, float(row["beta"] or 2.0))
        means.append(alpha / (alpha + beta))

    if not means:
        return 1.0
    avg_mean = sum(means) / len(means)
    # Neutral prior mean is 0.5 -> maps [0.0..1.0] to [0.65..1.30] with 0.5 -> 0.975~1.0
    multiplier = 0.65 + 0.65 * avg_mean
    return round(max(0.65, min(1.30, multiplier)), 3)


def bandit_summary(owner_id: str) -> dict[str, Any]:
    """Return inspectable engagement statistics per hour/category/channel."""
    owner = str(owner_id or "").strip()
    if not owner:
        return {"owner_id": "", "buckets": []}
    from memory import local_store

    with local_store._LOCK, local_store._managed_read_connection() as conn:
        rows = conn.execute(
            "SELECT bucket_key, alpha, beta, impressions, engagements, updated_at "
            "FROM proactive_bandit_stats WHERE owner_id=? "
            "ORDER BY impressions DESC, updated_at DESC LIMIT 40",
            (owner,),
        ).fetchall()
    return {
        "owner_id": owner,
        "buckets": [
            {
                "bucket": str(r["bucket_key"]),
                "mean_engagement": round(
                    float(r["alpha"]) / max(1e-6, float(r["alpha"]) + float(r["beta"])),
                    3,
                ),
                "impressions": int(r["impressions"] or 0),
                "engagements": int(r["engagements"] or 0),
            }
            for r in rows
        ],
    }


__all__ = [
    "bandit_summary",
    "proactive_affinity_score",
    "record_proactive_engagement",
    "record_proactive_impression",
]
