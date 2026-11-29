"""REST JSON API endpoints for search, generic substitutes, clinical safety, Rx matching, and atomic 2-hour holds."""

import os
import secrets

from flask import Blueprint, current_app, jsonify, request, session

from MediFinder.clinical import (
    analyze_medication_safety,
    calculate_haversine,
    compute_seconds_remaining,
    evaluate_shop_open_status,
    expire_stale_reservations,
    extract_normalized_salts,
    generate_pickup_code,
    infer_rx_required,
    is_batch_expired,
    normalize_phone_digits,
)
from MediFinder.db import (
    atomic_write_transaction,
    format_fallback_pickup_code,
    get_active_postgres_url,
    get_db,
)
from MediFinder.seo import invalidate_ssr_cache

api_bp = Blueprint("api", __name__)


def get_csrf_token():
    token = session.get("_csrf_token")
    if not token:
        token = secrets.token_hex(16)
        session["_csrf_token"] = token
    return token


@api_bp.route("/api/health")
def api_health():
    db = get_db()
    cat_row = db.execute("SELECT COUNT(*) FROM medicine_catalog").fetchone()
    catalog_count = int(cat_row[0]) if cat_row else 0
    return jsonify({
        "status": "ok",
        "db_engine": "postgresql" if get_active_postgres_url() else "sqlite",
        "catalog_count": catalog_count,
        "supabase_project_ref": os.environ.get("SUPABASE_PROJECT_REF", "mqgejhfudhnliyyzomur"),
    })


@api_bp.route("/api/csrf-token")
def api_csrf_token():
    return jsonify({"csrf_token": get_csrf_token()})


@api_bp.route("/api/catalog")
def api_catalog():
    q = request.args.get("q", "").strip()
    generic_only = request.args.get("generic_only", "").lower() in ("1", "true", "yes")
    limit = min(50, max(1, request.args.get("limit", type=int, default=12)))

    db = get_db()
    if not q:
        where_sql = "WHERE is_generic = 1" if generic_only else ""
        rows = db.execute(f"""
            SELECT id, med_name, manufacturer, salt_composition, pack_size, mrp, is_generic, rx_required, source
            FROM medicine_catalog
            {where_sql}
            ORDER BY id ASC
            LIMIT ?
        """, (limit,)).fetchall()
    else:
        prefix_term = f"{q}%"
        any_term = f"%{q}%"
        gen_clause = "AND is_generic = 1" if generic_only else ""
        rows = db.execute(f"""
            SELECT id, med_name, manufacturer, salt_composition, pack_size, mrp, is_generic, rx_required, source
            FROM medicine_catalog
            WHERE (LOWER(med_name) LIKE LOWER(?) OR LOWER(salt_composition) LIKE LOWER(?))
            {gen_clause}
            ORDER BY
                CASE WHEN LOWER(med_name) LIKE LOWER(?) THEN 0 ELSE 1 END,
                is_generic DESC,
                mrp ASC
            LIMIT ?
        """, (any_term, any_term, prefix_term, limit)).fetchall()

    return jsonify([
        {
            "id": r["id"],
            "med_name": r["med_name"],
            "manufacturer": r["manufacturer"] or "",
            "salt_composition": r["salt_composition"] or "",
            "pack_size": r["pack_size"] or "",
            "mrp": round(float(r["mrp"] or 0.0), 2),
            "is_generic": bool(r["is_generic"]),
            "rx_required": infer_rx_required(r["med_name"], r["salt_composition"], r["rx_required"]),
            "source": r["source"] or "Indian Medicine Catalog",
        }
        for r in rows
    ])


@api_bp.route("/api/shops")
def api_shops():
    db = get_db()
    rows = db.execute("""
        SELECT
            s.id,
            s.name,
            s.city,
            s.lat,
            s.lng,
            s.phone,
            s.opening_hours,
            COUNT(i.id) AS medicine_count
        FROM shops s
        LEFT JOIN inventory i ON i.shop_id = s.id
        WHERE s.status = 'Verified' AND s.lat IS NOT NULL AND s.lng IS NOT NULL
        GROUP BY s.id
        ORDER BY s.id DESC
    """).fetchall()
    out = []
    for r in rows:
        d = dict(r)
        is_24x7, is_open_now = evaluate_shop_open_status(d.get("opening_hours"))
        d["is_24x7"] = is_24x7
        d["is_open_now"] = is_open_now
        out.append(d)
    return jsonify(out)


@api_bp.route("/api/autocomplete")
def api_autocomplete():
    q = request.args.get("q", "").strip()
    if len(q) < 1:
        return jsonify([])

    db = get_db()
    expire_stale_reservations(db)
    like_any = f"%{q}%"
    rows = db.execute("""
        SELECT
            i.med_name,
            i.salt_composition,
            i.price,
            i.stock_quantity,
            i.rx_required,
            i.expiry_date,
            s.id AS shop_id,
            COALESCE((
                SELECT SUM(COALESCE(r.quantity, 1))
                FROM reservations r
                WHERE r.inventory_id = i.id AND r.status = 'Pending'
            ), 0) AS active_holds
        FROM inventory i
        JOIN shops s ON s.id = i.shop_id
        WHERE s.status = 'Verified'
          AND (LOWER(i.med_name) LIKE LOWER(?) OR LOWER(i.salt_composition) LIKE LOWER(?))
    """, (like_any, like_any)).fetchall()

    grouped = {}
    q_lower = q.lower()
    for r in rows:
        if is_batch_expired(r["expiry_date"]):
            continue
        med_name = (r["med_name"] or "").strip()
        if not med_name:
            continue
        avail = max(0, int(r["stock_quantity"] or 0) - int(r["active_holds"] or 0))
        key = med_name.lower()
        salt = (r["salt_composition"] or "").strip()
        price = float(r["price"] or 0.0)
        rx = infer_rx_required(med_name, salt, r["rx_required"])

        entry = grouped.get(key)
        if not entry:
            entry = {
                "med_name": med_name,
                "salt_composition": salt,
                "min_price": price if price > 0 else None,
                "store_ids": set(),
                "in_stock_stores": set(),
                "rx_required": rx,
                "starts_with": med_name.lower().startswith(q_lower) or salt.lower().startswith(q_lower),
            }
            grouped[key] = entry
        else:
            if not entry["salt_composition"] and salt:
                entry["salt_composition"] = salt
            if price > 0 and (entry["min_price"] is None or price < entry["min_price"]):
                entry["min_price"] = price
            entry["rx_required"] = entry["rx_required"] or rx

        entry["store_ids"].add(r["shop_id"])
        if avail > 0:
            entry["in_stock_stores"].add(r["shop_id"])

    suggestions = []
    for entry in grouped.values():
        suggestions.append({
            "med_name": entry["med_name"],
            "salt_composition": entry["salt_composition"],
            "min_price": round(entry["min_price"], 2) if entry["min_price"] is not None else 0.0,
            "store_count": len(entry["store_ids"]),
            "in_stock_stores": len(entry["in_stock_stores"]),
            "rx_required": entry["rx_required"],
            "manufacturer": "",
            "pack_size": "",
            "is_catalog_only": False,
            "_rank": (0 if entry["starts_with"] else 1, -len(entry["in_stock_stores"]), entry["med_name"].lower()),
        })

    if len(suggestions) < 10 and len(q) >= 2:
        cat_rows = db.execute("""
            SELECT med_name, manufacturer, salt_composition, pack_size, mrp, is_generic, rx_required, source
            FROM medicine_catalog
            WHERE LOWER(med_name) LIKE LOWER(?) OR LOWER(salt_composition) LIKE LOWER(?)
            ORDER BY
                CASE WHEN LOWER(med_name) LIKE LOWER(?) THEN 0 ELSE 1 END,
                is_generic DESC,
                mrp ASC
            LIMIT 12
        """, (like_any, like_any, f"{q}%")).fetchall()
        for c in cat_rows:
            cname = (c["med_name"] or "").strip()
            if not cname or cname.lower() in grouped:
                continue
            grouped[cname.lower()] = True
            csalt = (c["salt_composition"] or "").strip()
            suggestions.append({
                "med_name": cname,
                "salt_composition": csalt,
                "min_price": round(float(c["mrp"] or 0.0), 2),
                "store_count": 0,
                "in_stock_stores": 0,
                "rx_required": infer_rx_required(cname, csalt, c["rx_required"]),
                "manufacturer": c["manufacturer"] or ("PMBJP Jan Aushadhi" if c["is_generic"] else ""),
                "pack_size": c["pack_size"] or "",
                "is_generic": bool(c["is_generic"]),
                "is_catalog_only": True,
                "_rank": (2 if (cname.lower().startswith(q_lower) or csalt.lower().startswith(q_lower)) else 3, 0, cname.lower()),
            })

    suggestions.sort(key=lambda item: item["_rank"])
    for item in suggestions:
        item.pop("_rank", None)

    return jsonify(suggestions[:10])


@api_bp.route("/api/search")
def api_search():
    query = request.args.get("query", "").strip()
    city = request.args.get("city", "").strip()
    user_lat = request.args.get("lat", type=float)
    user_lng = request.args.get("lng", type=float)
    in_stock_only = request.args.get("in_stock", "").strip().lower() in ("1", "true", "yes")
    open_now_only = request.args.get("open_now", "").strip().lower() in ("1", "true", "yes")
    only_24x7 = request.args.get("only_24x7", "").strip().lower() in ("1", "true", "yes")
    sort_by = request.args.get("sort", "").strip().lower()

    if not query:
        return jsonify([])

    db = get_db()
    expire_stale_reservations(db)

    base_select = """
    SELECT
        s.id AS shop_id,
        s.name AS shop_name,
        s.city,
        s.lat,
        s.lng,
        s.phone AS shop_phone,
        s.opening_hours,
        s.address,
        i.id AS med_id,
        i.id AS id,
        i.med_name,
        i.salt_composition,
        i.price,
        i.stock_quantity,
        i.dosage,
        i.rx_required,
        i.expiry_date,
        COALESCE((
            SELECT SUM(COALESCE(r.quantity, 1))
            FROM reservations r
            WHERE r.inventory_id = i.id AND r.status = 'Pending'
        ), 0) AS active_holds
    FROM inventory i
    JOIN shops s ON s.id = i.shop_id
    WHERE (LOWER(i.med_name) LIKE LOWER(?) OR LOWER(i.salt_composition) LIKE LOWER(?))
      AND s.status = 'Verified'
    """
    search_term = f"%{query}%"
    params = [search_term, search_term]
    sql = base_select

    if city:
        city_parts = [p.strip() for p in city.split(",") if p.strip()]
        if city_parts:
            clauses = " OR ".join(
                ["LOWER(COALESCE(s.city, '')) LIKE LOWER(?) OR LOWER(COALESCE(s.address, '')) LIKE LOWER(?)" for _ in city_parts]
            )
            sql += f" AND ({clauses})"
            for part in city_parts:
                like_val = f"%{part}%"
                params.extend([like_val, like_val])

    rows = db.execute(sql, params).fetchall()

    if not rows and city and user_lat is not None and user_lng is not None:
        fallback_rows = db.execute(base_select, [search_term, search_term]).fetchall()
        rows = [
            r for r in fallback_rows
            if (d := calculate_haversine(user_lat, user_lng, r["lat"], r["lng"])) is not None and d <= 25.0
        ]

    results = []
    for r in rows:
        item = dict(r)
        if is_batch_expired(item.get("expiry_date")):
            continue

        stock_qty = int(item.get("stock_quantity") or 0)
        held_qty = int(item.get("active_holds") or 0)
        available_qty = max(0, stock_qty - held_qty)
        item["available_quantity"] = available_qty
        item["distance_km"] = calculate_haversine(user_lat, user_lng, r["lat"], r["lng"])
        item["rx_required"] = infer_rx_required(
            item.get("med_name"),
            item.get("salt_composition"),
            item.get("rx_required"),
        )
        is_24x7, is_open_now = evaluate_shop_open_status(item.get("opening_hours"))
        item["is_24x7"] = is_24x7
        item["is_open_now"] = is_open_now

        if in_stock_only and available_qty <= 0:
            continue
        if only_24x7 and not is_24x7:
            continue
        if open_now_only and not is_open_now:
            continue

        results.append(item)

    if sort_by == "price_asc":
        results.sort(key=lambda x: (float(x.get("price") or 0.0), x["distance_km"] if x["distance_km"] is not None else float("inf")))
    elif sort_by == "stock_desc":
        results.sort(key=lambda x: (-int(x.get("available_quantity") or 0), x["distance_km"] if x["distance_km"] is not None else float("inf")))
    elif user_lat is not None and user_lng is not None:
        results.sort(key=lambda x: x["distance_km"] if x["distance_km"] is not None else float("inf"))

    return jsonify(results)


@api_bp.route("/api/substitutes")
def api_substitutes():
    query = request.args.get("query", "").strip()
    salt = request.args.get("salt", "").strip()
    exclude_name = request.args.get("exclude_med_name", "").strip() or query
    ref_price = request.args.get("ref_price", type=float)
    user_lat = request.args.get("lat", type=float)
    user_lng = request.args.get("lng", type=float)

    db = get_db()
    expire_stale_reservations(db)

    if not salt and query:
        seed = db.execute("""
            SELECT salt_composition, price, med_name
            FROM inventory i
            JOIN shops s ON s.id = i.shop_id
            WHERE s.status = 'Verified'
              AND LOWER(i.med_name) LIKE LOWER(?)
              AND TRIM(COALESCE(i.salt_composition, '')) != ''
            ORDER BY i.price DESC
            LIMIT 1
        """, (f"%{query}%",)).fetchone()
        if seed:
            salt = (seed["salt_composition"] or "").strip()
            if ref_price is None:
                ref_price = float(seed["price"] or 0.0)
            if not exclude_name:
                exclude_name = seed["med_name"] or ""
        else:
            cat_seed = db.execute("""
                SELECT salt_composition, mrp, med_name
                FROM medicine_catalog
                WHERE LOWER(med_name) LIKE LOWER(?)
                  AND TRIM(COALESCE(salt_composition, '')) != ''
                ORDER BY mrp DESC
                LIMIT 1
            """, (f"%{query}%",)).fetchone()
            if cat_seed:
                salt = (cat_seed["salt_composition"] or "").strip()
                if ref_price is None:
                    ref_price = float(cat_seed["mrp"] or 0.0)
                if not exclude_name:
                    exclude_name = cat_seed["med_name"] or ""

    salts = extract_normalized_salts(query, salt)
    if not salts:
        return jsonify({"salt": salt, "substitutes": []})

    primary_salt = salts[0]
    rows = db.execute("""
        SELECT
            s.id AS shop_id,
            s.name AS shop_name,
            s.city,
            s.lat,
            s.lng,
            s.phone AS shop_phone,
            s.opening_hours,
            i.id AS med_id,
            i.med_name,
            i.salt_composition,
            i.price,
            i.stock_quantity,
            i.dosage,
            i.rx_required,
            i.expiry_date,
            COALESCE((
                SELECT SUM(COALESCE(r.quantity, 1))
                FROM reservations r
                WHERE r.inventory_id = i.id AND r.status = 'Pending'
            ), 0) AS active_holds
        FROM inventory i
        JOIN shops s ON s.id = i.shop_id
        WHERE s.status = 'Verified'
          AND LOWER(COALESCE(i.salt_composition, '')) LIKE LOWER(?)
    """, (f"%{primary_salt}%",)).fetchall()

    substitutes = []
    excl_lower = exclude_name.lower().strip()
    for r in rows:
        if is_batch_expired(r["expiry_date"]):
            continue
        med_name = (r["med_name"] or "").strip()
        if excl_lower and med_name.lower() == excl_lower:
            continue
        avail = max(0, int(r["stock_quantity"] or 0) - int(r["active_holds"] or 0))
        if avail <= 0:
            continue
        price = float(r["price"] or 0.0)
        savings_amt = 0.0
        savings_pct = 0
        if ref_price and ref_price > 0 and price < ref_price:
            savings_amt = round(ref_price - price, 2)
            savings_pct = int(round((savings_amt / ref_price) * 100))

        is_24x7, is_open_now = evaluate_shop_open_status(r["opening_hours"])
        substitutes.append({
            "med_id": r["med_id"],
            "id": r["med_id"],
            "med_name": med_name,
            "salt_composition": r["salt_composition"],
            "price": price,
            "available_quantity": avail,
            "dosage": r["dosage"] or "",
            "shop_id": r["shop_id"],
            "shop_name": r["shop_name"],
            "city": r["city"],
            "lat": r["lat"],
            "lng": r["lng"],
            "shop_phone": r["shop_phone"] or "",
            "opening_hours": r["opening_hours"] or "",
            "is_24x7": is_24x7,
            "is_open_now": is_open_now,
            "rx_required": infer_rx_required(med_name, r["salt_composition"], r["rx_required"]),
            "distance_km": calculate_haversine(user_lat, user_lng, r["lat"], r["lng"]),
            "savings_amount": savings_amt,
            "savings_pct": savings_pct,
        })

    substitutes.sort(
        key=lambda x: (
            float(x["price"]),
            x["distance_km"] if x["distance_km"] is not None else float("inf"),
        )
    )

    seen_sub_names = {s["med_name"].lower() for s in substitutes}
    if excl_lower:
        seen_sub_names.add(excl_lower)
    if len(substitutes) < 6:
        cat_subs = db.execute("""
            SELECT id, med_name, manufacturer, salt_composition, pack_size, mrp, is_generic, rx_required, source
            FROM medicine_catalog
            WHERE LOWER(COALESCE(salt_composition, '')) LIKE LOWER(?)
              AND mrp > 0
            ORDER BY is_generic DESC, mrp ASC
            LIMIT 8
        """, (f"%{primary_salt}%",)).fetchall()
        for cs in cat_subs:
            cname = (cs["med_name"] or "").strip()
            if not cname or cname.lower() in seen_sub_names:
                continue
            price = float(cs["mrp"] or 0.0)
            if ref_price and ref_price > 0 and price >= ref_price and not cs["is_generic"]:
                continue
            seen_sub_names.add(cname.lower())
            savings_amt = round(ref_price - price, 2) if (ref_price and ref_price > 0 and price < ref_price) else 0.0
            savings_pct = int(round((savings_amt / ref_price) * 100)) if (ref_price and ref_price > 0 and savings_amt > 0) else 0
            substitutes.append({
                "med_id": None,
                "id": None,
                "med_name": cname,
                "salt_composition": cs["salt_composition"] or "",
                "price": round(price, 2),
                "available_quantity": 0,
                "dosage": cs["pack_size"] or "",
                "shop_id": None,
                "shop_name": cs["manufacturer"] or cs["source"] or "PMBJP Jan Aushadhi Catalog",
                "city": "Official MRP Reference",
                "lat": None,
                "lng": None,
                "shop_phone": "",
                "opening_hours": "",
                "is_24x7": False,
                "is_open_now": False,
                "rx_required": infer_rx_required(cname, cs["salt_composition"], cs["rx_required"]),
                "distance_km": None,
                "savings_amount": savings_amt,
                "savings_pct": savings_pct,
                "is_catalog_reference": True,
                "is_generic": bool(cs["is_generic"]),
            })
            if len(substitutes) >= 6:
                break

    return jsonify({
        "salt": salt or primary_salt.title(),
        "reference_price": ref_price,
        "substitutes": substitutes[:6],
    })


@api_bp.route("/api/safety-check", methods=["POST"])
def api_safety_check():
    data = request.get_json(silent=True) or {}
    raw_items = data.get("items") or []
    db = get_db()

    enriched = []
    for item in raw_items[:20]:
        if isinstance(item, str):
            term = item.strip()
            if not term:
                continue
            row = db.execute(
                "SELECT med_name, salt_composition FROM inventory WHERE LOWER(med_name) LIKE LOWER(?) LIMIT 1",
                (f"%{term}%",),
            ).fetchone()
            if row:
                enriched.append({"med_name": row["med_name"], "salt_composition": row["salt_composition"]})
            else:
                enriched.append({"med_name": term, "salt_composition": ""})
        elif isinstance(item, dict):
            med_name = str(item.get("med_name") or item.get("name") or "").strip()
            salt = str(item.get("salt_composition") or item.get("salt") or "").strip()
            if med_name and not salt:
                row = db.execute(
                    "SELECT salt_composition FROM inventory WHERE LOWER(med_name) LIKE LOWER(?) LIMIT 1",
                    (f"%{med_name}%",),
                ).fetchone()
                if row:
                    salt = row["salt_composition"] or ""
            enriched.append({"med_name": med_name, "salt_composition": salt})

    warnings = analyze_medication_safety(enriched)
    return jsonify({
        "safe": len(warnings) == 0,
        "warnings": warnings,
        "checked_count": len(enriched),
    })


@api_bp.route("/api/prescription-match", methods=["POST"])
def api_prescription_match():
    data = request.get_json(silent=True) or {}
    raw_items = data.get("items") or []
    user_lat = data.get("lat")
    user_lng = data.get("lng")
    try:
        user_lat = float(user_lat) if user_lat is not None else None
        user_lng = float(user_lng) if user_lng is not None else None
    except (TypeError, ValueError):
        user_lat, user_lng = None, None

    requested = []
    seen = set()
    for raw in raw_items[:15]:
        term = (raw.get("name") if isinstance(raw, dict) else str(raw or "")).strip()
        if term and term.lower() not in seen:
            seen.add(term.lower())
            requested.append(term)

    if not requested:
        return jsonify({"success": False, "error": "Add at least one medicine to match."}), 400

    db = get_db()
    expire_stale_reservations(db)

    shops = db.execute("""
        SELECT id, name, city, lat, lng, phone, opening_hours, address
        FROM shops
        WHERE status = 'Verified'
    """).fetchall()

    inv_rows = db.execute("""
        SELECT
            i.id,
            i.shop_id,
            i.med_name,
            i.salt_composition,
            i.price,
            i.stock_quantity,
            i.dosage,
            i.rx_required,
            i.expiry_date,
            COALESCE((
                SELECT SUM(COALESCE(r.quantity, 1))
                FROM reservations r
                WHERE r.inventory_id = i.id AND r.status = 'Pending'
            ), 0) AS active_holds
        FROM inventory i
        JOIN shops s ON s.id = i.shop_id
        WHERE s.status = 'Verified'
    """).fetchall()

    by_shop = {}
    for row in inv_rows:
        if is_batch_expired(row["expiry_date"]):
            continue
        avail = max(0, int(row["stock_quantity"] or 0) - int(row["active_holds"] or 0))
        if avail <= 0:
            continue
        by_shop.setdefault(row["shop_id"], []).append(dict(row, available_quantity=avail))

    safety_inputs = []
    for term in requested:
        matched_salt = ""
        matched_label = term
        t_low = term.lower()
        for row in inv_rows:
            if t_low in (row["med_name"] or "").lower() or t_low in (row["salt_composition"] or "").lower():
                matched_label = row["med_name"] or term
                matched_salt = row["salt_composition"] or ""
                break
        safety_inputs.append({"med_name": matched_label, "salt_composition": matched_salt})
    safety_warnings = analyze_medication_safety(safety_inputs)

    ranked_shops = []
    for shop in shops:
        stock_list = by_shop.get(shop["id"], [])
        if not stock_list:
            continue

        matched_items = []
        missing_items = []
        total_price = 0.0

        for term in requested:
            t_low = term.lower()
            candidates = [
                inv for inv in stock_list
                if t_low in (inv["med_name"] or "").lower() or t_low in (inv["salt_composition"] or "").lower()
            ]
            if candidates:
                candidates.sort(key=lambda c: float(c.get("price") or 0.0))
                best = candidates[0]
                price_val = float(best.get("price") or 0.0)
                total_price += price_val
                matched_items.append({
                    "requested": term,
                    "med_id": best["id"],
                    "med_name": best["med_name"],
                    "salt_composition": best["salt_composition"] or "",
                    "price": round(price_val, 2),
                    "available_quantity": best["available_quantity"],
                    "rx_required": infer_rx_required(best["med_name"], best["salt_composition"], best["rx_required"]),
                })
            else:
                missing_items.append(term)

        if not matched_items:
            continue

        dist = calculate_haversine(user_lat, user_lng, shop["lat"], shop["lng"])
        is_24x7, is_open_now = evaluate_shop_open_status(shop["opening_hours"])
        ranked_shops.append({
            "shop_id": shop["id"],
            "shop_name": shop["name"],
            "city": shop["city"] or "",
            "lat": shop["lat"],
            "lng": shop["lng"],
            "shop_phone": shop["phone"] or "",
            "opening_hours": shop["opening_hours"] or "",
            "is_24x7": is_24x7,
            "is_open_now": is_open_now,
            "distance_km": dist,
            "matched_count": len(matched_items),
            "requested_count": len(requested),
            "complete_match": len(matched_items) == len(requested),
            "total_price": round(total_price, 2),
            "matched_items": matched_items,
            "missing_items": missing_items,
        })

    ranked_shops.sort(
        key=lambda s: (
            -s["matched_count"],
            s["distance_km"] if s["distance_km"] is not None else float("inf"),
            s["total_price"],
        )
    )

    return jsonify({
        "success": True,
        "requested_items": requested,
        "safety_warnings": safety_warnings,
        "pharmacies": ranked_shops[:10],
    })


@api_bp.route("/api/reserve", methods=["POST"])
def reserve_medicine():
    data = request.get_json(silent=True) or {}
    med_id = data.get("med_id") if data.get("med_id") is not None else data.get("id")
    phone = str(data.get("phone") or "").strip()
    customer_name = str(data.get("customer_name") or "").strip()[:80]
    raw_qty = data.get("quantity", 1)

    try:
        med_id = int(med_id)
    except (TypeError, ValueError):
        return jsonify({"success": False, "error": "Valid medicine selection is required"}), 400

    if not phone:
        return jsonify({"success": False, "error": "Phone number is required"}), 400

    digits_only = "".join(ch for ch in phone if ch.isdigit())
    if len(digits_only) < 7 or len(digits_only) > 15:
        return jsonify({"success": False, "error": "Please enter a valid phone number (7-15 digits)"}), 400

    norm_phone = normalize_phone_digits(phone)

    try:
        quantity = int(raw_qty)
    except (TypeError, ValueError):
        quantity = 1
    if quantity < 1:
        return jsonify({"success": False, "error": "Hold quantity must be at least 1"}), 400
    if quantity > 20:
        return jsonify({"success": False, "error": "Maximum 20 units per online hold"}), 400

    db = get_db()
    expire_stale_reservations(db)

    max_holds = int(current_app.config.get("MAX_ACTIVE_HOLDS_PER_PHONE", 5))

    # Serialize concurrent reservations via BEGIN IMMEDIATE (SQLite) / FOR UPDATE (PostgreSQL)
    with atomic_write_transaction(db):
        if getattr(db, "is_postgres", False):
            db.execute("SELECT id FROM inventory WHERE id = ? FOR UPDATE", (med_id,))

        pending_for_phone = db.execute("""
            SELECT r.id, r.customer_phone, i.med_name, i.salt_composition
            FROM reservations r
            JOIN inventory i ON i.id = r.inventory_id
            WHERE r.status = 'Pending'
              AND (r.customer_phone_norm = ? OR r.customer_phone_norm = '' OR r.customer_phone_norm IS NULL)
        """, (norm_phone,)).fetchall()
        matching_pending = [
            r for r in pending_for_phone
            if normalize_phone_digits(r["customer_phone"]) == norm_phone
        ]
        if len(matching_pending) >= max_holds:
            return jsonify({
                "success": False,
                "error": f"Active hold limit reached ({max_holds} simultaneous holds per phone number). Cancel or complete an existing hold first.",
            }), 429

        inv_row = db.execute("""
            SELECT
                i.id,
                i.med_name,
                i.salt_composition,
                i.stock_quantity,
                i.rx_required,
                i.expiry_date,
                s.name AS shop_name,
                s.status AS shop_status,
                COALESCE((
                    SELECT SUM(COALESCE(r.quantity, 1))
                    FROM reservations r
                    WHERE r.inventory_id = i.id AND r.status = 'Pending'
                ), 0) AS active_holds
            FROM inventory i
            JOIN shops s ON s.id = i.shop_id
            WHERE i.id = ?
        """, (med_id,)).fetchone()

        if not inv_row or inv_row["shop_status"] != "Verified" or is_batch_expired(inv_row["expiry_date"]):
            return jsonify({"success": False, "error": "Medicine listing is unavailable"}), 404

        available_qty = max(0, int(inv_row["stock_quantity"] or 0) - int(inv_row["active_holds"] or 0))
        if available_qty <= 0:
            return jsonify({"success": False, "error": "Sorry, all units are currently out of stock or on hold"}), 400
        if quantity > available_qty:
            return jsonify({
                "success": False,
                "error": f"Only {available_qty} unit(s) currently available for hold",
            }), 400

        pickup_code = generate_pickup_code(db)
        cur = db.cursor()
        cur.execute("""
            INSERT INTO reservations (
                inventory_id, customer_phone, customer_phone_norm, customer_name,
                quantity, status, pickup_code, created_at, expires_at
            )
            VALUES (?, ?, ?, ?, ?, 'Pending', ?, datetime('now'), datetime('now', '+2 hours'))
        """, (med_id, phone, norm_phone, customer_name, quantity, pickup_code))
        res_id = cur.lastrowid
        res_row = db.execute("SELECT expires_at FROM reservations WHERE id = ?", (res_id,)).fetchone()

    invalidate_ssr_cache()

    combined_meds = [
        {"med_name": r["med_name"], "salt_composition": r["salt_composition"]}
        for r in matching_pending
    ] + [{"med_name": inv_row["med_name"], "salt_composition": inv_row["salt_composition"]}]
    safety_warnings = analyze_medication_safety(combined_meds)
    rx_req = infer_rx_required(inv_row["med_name"], inv_row["salt_composition"], inv_row["rx_required"])

    remaining_available = max(0, available_qty - quantity)
    return jsonify({
        "success": True,
        "status": "success",
        "message": f"Stock ({quantity} unit{'s' if quantity > 1 else ''}) placed on 2-hour hold at {inv_row['shop_name']}! Pickup Code: {pickup_code}",
        "reservation_id": res_id,
        "pickup_code": pickup_code,
        "quantity": quantity,
        "available_quantity": remaining_available,
        "expires_at": res_row["expires_at"] if res_row else None,
        "rx_required": rx_req,
        "safety_warnings": safety_warnings,
    })


@api_bp.route("/api/my-holds")
def api_my_holds():
    phone = request.args.get("phone", "").strip()
    norm_phone = normalize_phone_digits(phone)
    if len(norm_phone) < 7:
        return jsonify({"success": False, "error": "Enter a valid 7-15 digit phone number.", "holds": []}), 400

    db = get_db()
    expire_stale_reservations(db)

    rows = db.execute("""
        SELECT
            r.id AS reservation_id,
            r.customer_phone,
            r.customer_name,
            COALESCE(r.quantity, 1) AS quantity,
            COALESCE(r.status, 'Pending') AS status,
            r.pickup_code,
            r.created_at,
            r.expires_at,
            i.id AS med_id,
            i.med_name,
            i.salt_composition,
            i.price,
            i.rx_required,
            s.id AS shop_id,
            s.name AS shop_name,
            s.city,
            s.lat,
            s.lng,
            s.phone AS shop_phone,
            s.opening_hours
        FROM reservations r
        JOIN inventory i ON i.id = r.inventory_id
        JOIN shops s ON s.id = i.shop_id
        WHERE r.customer_phone_norm = ? OR r.customer_phone_norm = '' OR r.customer_phone_norm IS NULL
        ORDER BY
            CASE WHEN COALESCE(r.status, 'Pending') = 'Pending' THEN 0 ELSE 1 END,
            r.id DESC
    """, (norm_phone,)).fetchall()

    holds = []
    pending_meds = []
    for r in rows:
        if normalize_phone_digits(r["customer_phone"]) != norm_phone:
            continue
        status = r["status"] or "Pending"
        secs = compute_seconds_remaining(r["expires_at"]) if status == "Pending" else 0
        rx_req = infer_rx_required(r["med_name"], r["salt_composition"], r["rx_required"])
        item = {
            "reservation_id": r["reservation_id"],
            "pickup_code": r["pickup_code"] or format_fallback_pickup_code(r["reservation_id"]),
            "customer_name": r["customer_name"] or "",
            "quantity": int(r["quantity"] or 1),
            "status": status,
            "created_at": r["created_at"],
            "expires_at": r["expires_at"],
            "seconds_remaining": secs,
            "med_id": r["med_id"],
            "med_name": r["med_name"],
            "salt_composition": r["salt_composition"] or "",
            "price": float(r["price"] or 0.0),
            "total_price": round(float(r["price"] or 0.0) * int(r["quantity"] or 1), 2),
            "rx_required": rx_req,
            "shop_id": r["shop_id"],
            "shop_name": r["shop_name"],
            "city": r["city"] or "",
            "lat": r["lat"],
            "lng": r["lng"],
            "shop_phone": r["shop_phone"] or "",
            "opening_hours": r["opening_hours"] or "",
        }
        if status == "Pending":
            pending_meds.append({"med_name": r["med_name"], "salt_composition": r["salt_composition"]})
        holds.append(item)

    safety_warnings = analyze_medication_safety(pending_meds)
    active_count = sum(1 for h in holds if h["status"] == "Pending")

    return jsonify({
        "success": True,
        "active_count": active_count,
        "holds": holds[:20],
        "safety_warnings": safety_warnings,
    })


@api_bp.route("/api/my-holds/<int:res_id>/cancel", methods=["POST"])
def api_cancel_my_hold(res_id):
    data = request.get_json(silent=True) or {}
    phone = str(data.get("phone") or "").strip()
    norm_phone = normalize_phone_digits(phone)
    if len(norm_phone) < 7:
        return jsonify({"success": False, "error": "Phone verification required to cancel hold."}), 400

    db = get_db()
    row = db.execute(
        "SELECT id, customer_phone, status FROM reservations WHERE id = ?",
        (res_id,),
    ).fetchone()
    if not row or normalize_phone_digits(row["customer_phone"]) != norm_phone:
        return jsonify({"success": False, "error": "Hold not found for this phone number."}), 404

    if row["status"] != "Pending":
        return jsonify({"success": False, "error": f"Hold is already {row['status']}."}), 400

    db.execute("UPDATE reservations SET status = 'Cancelled' WHERE id = ?", (res_id,))
    db.commit()
    invalidate_ssr_cache()
    return jsonify({"success": True, "message": "Hold cancelled and units released back to pharmacy inventory."})
