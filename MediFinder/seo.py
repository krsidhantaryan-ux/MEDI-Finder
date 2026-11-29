"""SEO URL canonicalization, JSON-LD helpers, and thread-safe TTL-cached SSR directory queries."""

import copy
import json
import os
import re
import threading
import time

from flask import jsonify, render_template, request

from MediFinder.clinical import evaluate_shop_open_status
from MediFinder.config import COMMON_CLINICAL_SALTS
from MediFinder.db import get_db_identity

_SSR_CACHE_LOCK = threading.Lock()
_SSR_CACHE = {}
_SSR_CACHE_TTL_SECONDS = 30.0
_SSR_CACHE_MAX_ENTRIES = 48
_SSR_MUTATION_EPOCH = 0


def invalidate_ssr_cache():
    """Invalidate cached SSR platform/salt aggregates immediately when shops or inventory change."""
    global _SSR_MUTATION_EPOCH
    with _SSR_CACHE_LOCK:
        _SSR_MUTATION_EPOCH += 1
        _SSR_CACHE.clear()


def _cache_get(key):
    now = time.monotonic()
    with _SSR_CACHE_LOCK:
        entry = _SSR_CACHE.get(key)
        if entry is not None:
            expires_at, val = entry
            if now < expires_at:
                return copy.deepcopy(val)
            _SSR_CACHE.pop(key, None)
    return None


def _cache_set(key, val):
    now = time.monotonic()
    with _SSR_CACHE_LOCK:
        if len(_SSR_CACHE) >= _SSR_CACHE_MAX_ENTRIES:
            expired = [k for k, (exp, _) in _SSR_CACHE.items() if exp <= now]
            for k in expired:
                _SSR_CACHE.pop(k, None)
            if len(_SSR_CACHE) >= _SSR_CACHE_MAX_ENTRIES:
                _SSR_CACHE.pop(next(iter(_SSR_CACHE)), None)
        _SSR_CACHE[key] = (now + _SSR_CACHE_TTL_SECONDS, copy.deepcopy(val))


def slugify_text(value):
    cleaned = re.sub(r"[^a-z0-9]+", "-", (value or "").strip().lower()).strip("-")
    return cleaned or "item"


def salt_slug(salt_text):
    primary = (salt_text or "").split("+")[0].split("(")[0].strip()
    primary = re.sub(r"\b\d+(?:\.\d+)?\s*(?:mg|mcg|g|ml|iu|%)\b", "", primary, flags=re.IGNORECASE).strip()
    return slugify_text(primary or salt_text)


def shop_canonical_path(shop_id, shop_name):
    return f"/pharmacy/{int(shop_id)}-{slugify_text(shop_name)}"


def get_base_url():
    configured = os.environ.get("PUBLIC_BASE_URL", "").strip().rstrip("/")
    if configured:
        return configured
    proto = (request.headers.get("X-Forwarded-Proto") or request.scheme or "https").split(",")[0].strip()
    host = (request.headers.get("X-Forwarded-Host") or request.host or "localhost").split(",")[0].strip()
    return f"{proto}://{host}"


def build_canonical_url(path=None):
    target_path = path if path is not None else (request.path or "/")
    if target_path != "/" and target_path.endswith("/"):
        target_path = target_path.rstrip("/")
    return f"{get_base_url()}{target_path}"


def json_ld_dumps(payload):
    return json.dumps(payload, ensure_ascii=False).replace("</", "<\\/")


def render_not_found(message="The page, pharmacy, or active salt guide you requested does not exist or may have moved."):
    if request.path.startswith("/api/"):
        return jsonify({"success": False, "error": "Endpoint not found"}), 404
    return (
        render_template(
            "404.html",
            error_message=message,
            canonical_url=build_canonical_url(request.path),
        ),
        404,
    )


def fetch_platform_ssr_stats(db):
    cache_key = ("stats", get_db_identity(), _SSR_MUTATION_EPOCH)
    cached = _cache_get(cache_key)
    if cached is not None:
        return cached

    cat_row = db.execute("""
        SELECT
            COUNT(*) AS total_count,
            SUM(CASE WHEN is_generic = 1 THEN 1 ELSE 0 END) AS generic_count,
            SUM(CASE WHEN is_generic = 0 THEN 1 ELSE 0 END) AS branded_count,
            AVG(CASE WHEN is_generic = 0 AND mrp > 0 THEN mrp END) AS branded_avg,
            AVG(CASE WHEN is_generic = 1 AND mrp > 0 THEN mrp END) AS generic_avg
        FROM medicine_catalog
    """).fetchone()

    total_catalog = int(cat_row["total_count"] or 0) if cat_row else 0
    generic_count = int(cat_row["generic_count"] or 0) if cat_row else 0
    branded_count = int(cat_row["branded_count"] or 0) if cat_row else 0
    branded_avg = float(cat_row["branded_avg"] or 427.45) if cat_row and cat_row["branded_avg"] else 427.45
    generic_avg = float(cat_row["generic_avg"] or 122.16) if cat_row and cat_row["generic_avg"] else 122.16
    savings_pct = round(((branded_avg - generic_avg) / branded_avg) * 100.0, 2) if branded_avg > 0 else 71.42

    shop_row = db.execute("SELECT COUNT(*) FROM shops WHERE status = 'Verified'").fetchone()
    verified_shops = int(shop_row[0] or 0) if shop_row else 0

    inv_row = db.execute("""
        SELECT COUNT(*)
        FROM inventory i
        JOIN shops s ON s.id = i.shop_id
        WHERE s.status = 'Verified'
    """).fetchone()
    live_skus = int(inv_row[0] or 0) if inv_row else 0

    result = {
        "total_catalog": total_catalog,
        "generic_count": generic_count,
        "branded_count": branded_count,
        "branded_avg": round(branded_avg, 2),
        "generic_avg": round(generic_avg, 2),
        "savings_pct": savings_pct,
        "verified_shops": verified_shops,
        "live_skus": live_skus,
    }
    _cache_set(cache_key, result)
    return result


def fetch_verified_shops_ssr(db, limit=24):
    rows = db.execute("""
        SELECT
            s.id,
            s.name,
            s.city,
            s.lat,
            s.lng,
            s.phone,
            s.opening_hours,
            s.license_number,
            COUNT(i.id) AS medicine_count,
            MIN(CASE WHEN i.price > 0 THEN i.price END) AS min_price
        FROM shops s
        LEFT JOIN inventory i ON i.shop_id = s.id
        WHERE s.status = 'Verified'
        GROUP BY s.id
        ORDER BY medicine_count DESC, s.id ASC
        LIMIT ?
    """, (limit,)).fetchall()
    shops = []
    for r in rows:
        d = dict(r)
        is_24x7, is_open_now = evaluate_shop_open_status(d.get("opening_hours"))
        d["is_24x7"] = is_24x7
        d["is_open_now"] = is_open_now
        d["canonical_path"] = shop_canonical_path(d["id"], d["name"])
        d["city_display"] = (d.get("city") or "Patna").strip() or "Patna"
        shops.append(d)
    return shops


def fetch_featured_salts_ssr(db, limit=10):
    cache_key = ("featured_salts", get_db_identity(), _SSR_MUTATION_EPOCH, int(limit))
    cached = _cache_get(cache_key)
    if cached is not None:
        return cached

    results = []
    for slug, info in list(COMMON_CLINICAL_SALTS.items())[:limit]:
        like_term = f"%{slug.replace('-', ' ')}%"
        stat = db.execute("""
            SELECT
                COUNT(*) AS cnt,
                MIN(CASE WHEN is_generic = 1 AND mrp > 0 THEN mrp END) AS min_gen_mrp,
                MIN(CASE WHEN is_generic = 0 AND mrp > 0 THEN mrp END) AS min_brand_mrp,
                MAX(CASE WHEN is_generic = 0 AND mrp > 0 THEN mrp END) AS max_brand_mrp
            FROM medicine_catalog
            WHERE LOWER(salt_composition) LIKE LOWER(?)
        """, (like_term,)).fetchone()
        inv_stat = db.execute("""
            SELECT COUNT(*) AS live_cnt
            FROM inventory i
            JOIN shops s ON s.id = i.shop_id
            WHERE s.status = 'Verified'
              AND (LOWER(i.salt_composition) LIKE LOWER(?) OR LOWER(i.med_name) LIKE LOWER(?))
        """, (like_term, like_term)).fetchone()
        results.append({
            "slug": slug,
            "display_name": info["display_name"],
            "therapeutic_class": info["therapeutic_class"],
            "rx_required": info["rx_required"],
            "catalog_count": int(stat["cnt"] or 0) if stat else 0,
            "min_gen_mrp": round(float(stat["min_gen_mrp"]), 2) if stat and stat["min_gen_mrp"] else None,
            "min_brand_mrp": round(float(stat["min_brand_mrp"]), 2) if stat and stat["min_brand_mrp"] else None,
            "live_stock_count": int(inv_stat["live_cnt"] or 0) if inv_stat else 0,
        })
    _cache_set(cache_key, results)
    return results
