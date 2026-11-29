"""Public SSR pages, crawler endpoints (robots.txt, sitemap.xml), PWA assets, and Counter Pickup QR Pass."""

from datetime import datetime
import hmac
import io
import os
import re
from xml.sax.saxutils import escape as xml_escape

from flask import Blueprint, Response, current_app, redirect, render_template, request, send_from_directory

from MediFinder.clinical import (
    evaluate_shop_open_status,
    expire_stale_reservations,
    infer_rx_required,
    is_batch_expired,
    normalize_phone_digits,
)
from MediFinder.config import COMMON_CLINICAL_SALTS, HOME_FAQS, IST_OFFSET
from MediFinder.db import get_db
from MediFinder.seo import (
    build_canonical_url,
    fetch_featured_salts_ssr,
    fetch_platform_ssr_stats,
    fetch_verified_shops_ssr,
    get_base_url,
    render_not_found,
    salt_slug,
    shop_canonical_path,
    slugify_text,
)

public_bp = Blueprint("public", __name__)


@public_bp.route("/favicon.ico")
def favicon_ico():
    icon_dir = os.path.join(current_app.root_path, "static", "icons")
    ico_path = os.path.join(icon_dir, "favicon.ico")
    if os.path.exists(ico_path):
        return send_from_directory(icon_dir, "favicon.ico", mimetype="image/x-icon")
    return send_from_directory(icon_dir, "icon-192.svg", mimetype="image/svg+xml")


@public_bp.route("/robots.txt")
def robots_txt():
    base = get_base_url()
    lines = [
        "User-agent: Googlebot",
        "Allow: /",
        "Disallow: /logout",
        "Disallow: /admin/logout",
        "Disallow: /dashboard/export_csv",
        "",
        "User-agent: Googlebot-Image",
        "Allow: /static/images/",
        "Allow: /static/icons/",
        "",
        "User-agent: *",
        "Allow: /",
        "Disallow: /logout",
        "Disallow: /admin/logout",
        "Disallow: /dashboard/export_csv",
        "",
        f"Sitemap: {base}/sitemap.xml",
        "",
    ]
    return Response("\n".join(lines), mimetype="text/plain; charset=utf-8")


@public_bp.route("/google<token>.html")
def google_search_console_file(token):
    configured = os.environ.get("GOOGLE_VERIFICATION_TOKEN", "").strip()
    if configured and hmac.compare_digest(token, configured):
        body = f"google-site-verification: google{configured}.html"
        return Response(body, mimetype="text/html; charset=utf-8")
    return render_not_found()


@public_bp.route("/manifest.json")
def pwa_manifest():
    return send_from_directory(
        os.path.join(current_app.root_path, "static"),
        "manifest.json",
        mimetype="application/manifest+json",
    )


@public_bp.route("/sw.js")
def pwa_service_worker():
    res = send_from_directory(
        os.path.join(current_app.root_path, "static"),
        "sw.js",
        mimetype="application/javascript",
    )
    res.headers["Service-Worker-Allowed"] = "/"
    res.headers["Cache-Control"] = "no-store, max-age=0"
    return res


@public_bp.route("/uploads/<path:filename>")
def serve_upload(filename):
    safe = os.path.basename(filename)
    upload_dir = current_app.config["UPLOAD_FOLDER"]
    full = os.path.join(upload_dir, safe)
    if os.path.exists(full):
        return send_from_directory(upload_dir, safe)
    stem, ext = os.path.splitext(safe)
    alt_ext = ".webp" if ext.lower() != ".webp" else ".png"
    alt_name = stem + alt_ext
    if os.path.exists(os.path.join(upload_dir, alt_name)):
        return send_from_directory(upload_dir, alt_name)
    return render_not_found()


@public_bp.route("/sitemap.xml")
def sitemap_xml():
    base = get_base_url()
    today_iso = datetime.now(IST_OFFSET).strftime("%Y-%m-%d")
    db = get_db()

    urls = [
        (f"{base}/", "daily", "1.0"),
        (f"{base}/pharmacies", "daily", "0.9"),
        (f"{base}/medicines", "daily", "0.9"),
        (f"{base}/about", "weekly", "0.8"),
        (f"{base}/register", "monthly", "0.7"),
        (f"{base}/login", "monthly", "0.5"),
    ]

    for shop in fetch_verified_shops_ssr(db, limit=200):
        urls.append((f"{base}{shop['canonical_path']}", "daily", "0.8"))

    seen_salts = set()
    for slug in COMMON_CLINICAL_SALTS:
        seen_salts.add(slug)
        urls.append((f"{base}/salt/{slug}", "weekly", "0.8"))

    extra_salts = db.execute("""
        SELECT salt_composition, COUNT(*) AS c
        FROM medicine_catalog
        WHERE salt_composition IS NOT NULL AND salt_composition != ''
        GROUP BY salt_composition
        ORDER BY c DESC
        LIMIT 35
    """).fetchall()
    for row in extra_salts:
        s_slug = salt_slug(row["salt_composition"])
        if s_slug and len(s_slug) >= 3 and s_slug not in seen_salts:
            seen_salts.add(s_slug)
            urls.append((f"{base}/salt/{s_slug}", "weekly", "0.7"))

    xml_items = [
        "  <url>\n"
        f"    <loc>{xml_escape(loc)}</loc>\n"
        f"    <lastmod>{today_iso}</lastmod>\n"
        f"    <changefreq>{freq}</changefreq>\n"
        f"    <priority>{prio}</priority>\n"
        "  </url>"
        for loc, freq, prio in urls
    ]
    xml_doc = (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">\n'
        + "\n".join(xml_items)
        + "\n</urlset>\n"
    )
    return Response(xml_doc, mimetype="application/xml; charset=utf-8")


@public_bp.route("/")
def index():
    db = get_db()
    expire_stale_reservations(db)
    initial_q = request.args.get("q", "").strip()
    initial_city = request.args.get("city", "").strip()

    params = []
    where_clauses = ["s.status = 'Verified'", "i.stock_quantity > 0"]
    if initial_q:
        like_q = f"%{initial_q}%"
        where_clauses.append("(LOWER(i.med_name) LIKE LOWER(?) OR LOWER(i.salt_composition) LIKE LOWER(?))")
        params.extend([like_q, like_q])
    if initial_city:
        where_clauses.append("LOWER(COALESCE(s.city, '')) LIKE LOWER(?)")
        params.append(f"%{initial_city}%")

    where_sql = " AND ".join(where_clauses)
    inv_rows = db.execute(f"""
        SELECT
            i.id AS med_id,
            i.med_name,
            i.salt_composition,
            i.dosage,
            i.price,
            i.stock_quantity,
            i.rx_required,
            i.expiry_date,
            s.id AS shop_id,
            s.name AS shop_name,
            s.city AS shop_city,
            s.opening_hours,
            COALESCE(SUM(CASE WHEN r.status = 'Pending' THEN r.quantity ELSE 0 END), 0) AS reserved_qty
        FROM inventory i
        JOIN shops s ON s.id = i.shop_id
        LEFT JOIN reservations r ON r.inventory_id = i.id AND r.status = 'Pending'
        WHERE {where_sql}
        GROUP BY i.id, s.id
        ORDER BY i.price ASC, i.id ASC
        LIMIT 12
    """, tuple(params)).fetchall()

    ssr_inventory = []
    for row in inv_rows:
        d = dict(row)
        if is_batch_expired(d.get("expiry_date")):
            continue
        avail = max(0, int(d["stock_quantity"] or 0) - int(d["reserved_qty"] or 0))
        d["available_quantity"] = avail
        d["rx_flag"] = infer_rx_required(d.get("med_name"), d.get("salt_composition"), d.get("rx_required"))
        d["shop_url"] = shop_canonical_path(d["shop_id"], d["shop_name"])
        d["salt_url"] = f"/salt/{salt_slug(d['salt_composition'])}" if d.get("salt_composition") else "/medicines"
        ssr_inventory.append(d)
        if len(ssr_inventory) >= 8:
            break

    stats = fetch_platform_ssr_stats(db)
    verified_shops = fetch_verified_shops_ssr(db, limit=6)
    featured_salts = fetch_featured_salts_ssr(db, limit=8)

    return render_template(
        "index.html",
        initial_query=initial_q,
        initial_city=initial_city,
        ssr_inventory=ssr_inventory,
        ssr_shops=verified_shops,
        ssr_salts=featured_salts,
        ssr_stats=stats,
        ssr_faqs=HOME_FAQS,
        canonical_url=build_canonical_url("/"),
    )


@public_bp.route("/pharmacies")
def pharmacies_directory():
    db = get_db()
    city_filter = request.args.get("city", "").strip()
    shops = fetch_verified_shops_ssr(db, limit=100)
    if city_filter:
        shops = [s for s in shops if city_filter.lower() in (s.get("city_display") or "").lower()]
    stats = fetch_platform_ssr_stats(db)
    return render_template(
        "pharmacies.html",
        shops=shops,
        city_filter=city_filter,
        ssr_stats=stats,
        canonical_url=build_canonical_url("/pharmacies"),
    )


@public_bp.route("/pharmacy/<int:shop_id>")
@public_bp.route("/pharmacy/<int:shop_id>-<slug>")
def pharmacy_detail(shop_id, slug=None):
    db = get_db()
    expire_stale_reservations(db)
    shop_row = db.execute(
        "SELECT id, name, city, lat, lng, phone, opening_hours, license_number, status FROM shops WHERE id = ?",
        (shop_id,),
    ).fetchone()
    if not shop_row or shop_row["status"] != "Verified":
        return render_not_found("This pharmacy could not be found or has not completed Drug-License verification.")

    expected_slug = slugify_text(shop_row["name"])
    canonical_path = f"/pharmacy/{shop_id}-{expected_slug}"
    if slug != expected_slug:
        return redirect(canonical_path, code=301)

    shop = dict(shop_row)
    is_24x7, is_open_now = evaluate_shop_open_status(shop.get("opening_hours"))
    shop["is_24x7"] = is_24x7
    shop["is_open_now"] = is_open_now
    shop["city_display"] = (shop.get("city") or "Patna").strip() or "Patna"

    inv_rows = db.execute("""
        SELECT
            i.id,
            i.med_name,
            i.salt_composition,
            i.dosage,
            i.price,
            i.stock_quantity,
            i.rx_required,
            i.expiry_date,
            COALESCE(SUM(CASE WHEN r.status = 'Pending' THEN r.quantity ELSE 0 END), 0) AS reserved_qty
        FROM inventory i
        LEFT JOIN reservations r ON r.inventory_id = i.id AND r.status = 'Pending'
        WHERE i.shop_id = ?
        GROUP BY i.id
        ORDER BY i.med_name ASC
    """, (shop_id,)).fetchall()

    medicines = []
    for r in inv_rows:
        d = dict(r)
        if is_batch_expired(d.get("expiry_date")):
            continue
        d["available_quantity"] = max(0, int(d["stock_quantity"] or 0) - int(d["reserved_qty"] or 0))
        d["rx_flag"] = infer_rx_required(d.get("med_name"), d.get("salt_composition"), d.get("rx_required"))
        d["salt_url"] = f"/salt/{salt_slug(d['salt_composition'])}" if d.get("salt_composition") else "/medicines"
        medicines.append(d)

    other_shops = [s for s in fetch_verified_shops_ssr(db, limit=6) if s["id"] != shop_id][:4]
    return render_template(
        "pharmacy_detail.html",
        shop=shop,
        medicines=medicines,
        other_shops=other_shops,
        canonical_url=build_canonical_url(canonical_path),
    )


@public_bp.route("/medicines")
def medicines_directory():
    db = get_db()
    q = request.args.get("q", "").strip()
    generic_only = request.args.get("generic", "").lower() in ("1", "true", "yes")
    stats = fetch_platform_ssr_stats(db)
    featured_salts = fetch_featured_salts_ssr(db, limit=10)

    params = []
    clauses = []
    if q:
        like_q = f"%{q}%"
        clauses.append("(LOWER(med_name) LIKE LOWER(?) OR LOWER(salt_composition) LIKE LOWER(?))")
        params.extend([like_q, like_q])
    if generic_only:
        clauses.append("is_generic = 1")
    where_sql = f"WHERE {' AND '.join(clauses)}" if clauses else ""

    cat_rows = db.execute(f"""
        SELECT id, med_name, manufacturer, salt_composition, pack_size, mrp, is_generic, rx_required, source
        FROM medicine_catalog
        {where_sql}
        ORDER BY is_generic DESC, mrp ASC, id ASC
        LIMIT 36
    """, tuple(params)).fetchall()

    catalog_items = []
    for r in cat_rows:
        d = dict(r)
        d["rx_flag"] = infer_rx_required(d.get("med_name"), d.get("salt_composition"), d.get("rx_required"))
        d["salt_url"] = f"/salt/{salt_slug(d['salt_composition'])}" if d.get("salt_composition") else "/medicines"
        catalog_items.append(d)

    return render_template(
        "medicines.html",
        q=q,
        generic_only=generic_only,
        ssr_stats=stats,
        featured_salts=featured_salts,
        catalog_items=catalog_items,
        canonical_url=build_canonical_url("/medicines"),
    )


@public_bp.route("/salt/<slug>")
def salt_detail(slug):
    clean_slug = slugify_text(slug)
    if clean_slug != slug:
        return redirect(f"/salt/{clean_slug}", code=301)

    db = get_db()
    expire_stale_reservations(db)
    search_phrase = clean_slug.replace("-", " ")
    like_term = f"%{search_phrase}%"

    curated = COMMON_CLINICAL_SALTS.get(clean_slug)

    cat_rows = db.execute("""
        SELECT id, med_name, manufacturer, salt_composition, pack_size, mrp, is_generic, rx_required, source
        FROM medicine_catalog
        WHERE LOWER(salt_composition) LIKE LOWER(?) OR LOWER(med_name) LIKE LOWER(?)
        ORDER BY is_generic DESC, mrp ASC
        LIMIT 40
    """, (like_term, like_term)).fetchall()

    inv_rows = db.execute("""
        SELECT
            i.id,
            i.med_name,
            i.salt_composition,
            i.dosage,
            i.price,
            i.stock_quantity,
            i.rx_required,
            i.expiry_date,
            s.id AS shop_id,
            s.name AS shop_name,
            s.city AS shop_city,
            COALESCE(SUM(CASE WHEN r.status = 'Pending' THEN r.quantity ELSE 0 END), 0) AS reserved_qty
        FROM inventory i
        JOIN shops s ON s.id = i.shop_id
        LEFT JOIN reservations r ON r.inventory_id = i.id AND r.status = 'Pending'
        WHERE s.status = 'Verified'
          AND (LOWER(i.salt_composition) LIKE LOWER(?) OR LOWER(i.med_name) LIKE LOWER(?))
        GROUP BY i.id, s.id
        ORDER BY i.price ASC
        LIMIT 20
    """, (like_term, like_term)).fetchall()

    if not curated and not cat_rows and not inv_rows:
        return render_not_found(f"No verified formulations or active salt records matched '{search_phrase}'.")

    display_name = (
        curated["display_name"]
        if curated
        else (cat_rows[0]["salt_composition"] if cat_rows and cat_rows[0]["salt_composition"] else search_phrase.title())
    )
    rx_req = curated["rx_required"] if curated else infer_rx_required("", display_name, 0)
    therapeutic_class = curated["therapeutic_class"] if curated else ("Schedule H Prescription Salt" if rx_req else "Active Pharmaceutical Ingredient")
    summary_text = (
        curated["summary"]
        if curated
        else f"Standardized pharmaceutical formulations containing {display_name} listed across Indian branded manufacturers and PMBJP Jan Aushadhi generic stores."
    )
    safety_note = (
        curated["safety_note"]
        if curated
        else "Verify tablet strength and dosage schedule with a registered physician or licensed pharmacist before substituting brands."
    )

    catalog_list = []
    gen_prices = []
    brand_prices = []
    for r in cat_rows:
        d = dict(r)
        mrp_val = float(d.get("mrp") or 0.0)
        if mrp_val > 0:
            if d.get("is_generic"):
                gen_prices.append(mrp_val)
            else:
                brand_prices.append(mrp_val)
        d["rx_flag"] = infer_rx_required(d.get("med_name"), d.get("salt_composition"), d.get("rx_required"))
        catalog_list.append(d)

    local_stock = []
    for r in inv_rows:
        d = dict(r)
        if is_batch_expired(d.get("expiry_date")):
            continue
        d["available_quantity"] = max(0, int(d["stock_quantity"] or 0) - int(d["reserved_qty"] or 0))
        d["shop_url"] = shop_canonical_path(d["shop_id"], d["shop_name"])
        local_stock.append(d)

    min_gen = round(min(gen_prices), 2) if gen_prices else None
    max_brand = round(max(brand_prices), 2) if brand_prices else None
    savings_pct = (
        round(((max_brand - min_gen) / max_brand) * 100.0, 1)
        if (min_gen and max_brand and max_brand > min_gen)
        else None
    )

    salt_faqs = [
        {
            "question": f"Can I substitute a branded {display_name} medicine with a Jan Aushadhi generic?",
            "answer": f"Formulations sharing the exact active salt ({display_name}), strength, and dosage form deliver the same active pharmaceutical ingredient. Confirm strength equivalence and release profile (immediate vs sustained release) with your pharmacist before switching.",
        },
        {
            "question": f"Is a doctor's prescription required to buy {display_name} in India?",
            "answer": (
                f"Yes. {display_name} falls under CDSCO Schedule H regulations and requires a valid prescription presented at pharmacy pickup."
                if rx_req
                else f"Standard over-the-counter strengths of {display_name} are dispensed by licensed pharmacies, though combination or higher-dose packs may require a prescription."
            ),
        },
    ]

    related_salts = [s for s in fetch_featured_salts_ssr(db, limit=7) if s["slug"] != clean_slug][:6]

    return render_template(
        "salt_detail.html",
        slug=clean_slug,
        search_phrase=search_phrase,
        display_name=display_name,
        therapeutic_class=therapeutic_class,
        rx_required=rx_req,
        summary_text=summary_text,
        safety_note=safety_note,
        min_gen=min_gen,
        max_brand=max_brand,
        savings_pct=savings_pct,
        catalog_list=catalog_list,
        local_stock=local_stock,
        salt_faqs=salt_faqs,
        related_salts=related_salts,
        canonical_url=build_canonical_url(f"/salt/{clean_slug}"),
    )


@public_bp.route("/about")
def about_page():
    db = get_db()
    stats = fetch_platform_ssr_stats(db)
    verified_shops = fetch_verified_shops_ssr(db, limit=6)
    featured_salts = fetch_featured_salts_ssr(db, limit=6)
    return render_template(
        "about.html",
        ssr_stats=stats,
        ssr_shops=verified_shops,
        ssr_salts=featured_salts,
        canonical_url=build_canonical_url("/about"),
    )


@public_bp.route("/api/pickup-qr.svg")
def api_pickup_qr_svg():
    raw_code = (request.args.get("code") or "MF-0000").strip().upper()
    clean_code = re.sub(r"[^A-Z0-9-]", "", raw_code)[:20] or "MF-0000"
    verify_url = build_canonical_url(f"/verify-hold/{clean_code}")
    try:
        import segno

        qr = segno.make(verify_url, error="m")
        buf = io.BytesIO()
        qr.save(buf, kind="svg", scale=5, border=2, dark="#0f766e", light="#ffffff")
        svg_bytes = buf.getvalue()
    except Exception:
        fallback_svg = (
            f'<svg xmlns="http://www.w3.org/2000/svg" width="164" height="164" viewBox="0 0 164 164">'
            f'<rect width="164" height="164" rx="12" fill="#f0fdfa" stroke="#0f766e" stroke-width="3"/>'
            f'<text x="82" y="76" text-anchor="middle" font-family="sans-serif" font-size="13" fill="#0f766e">COUNTER HOLD</text>'
            f'<text x="82" y="102" text-anchor="middle" font-family="monospace" font-weight="bold" font-size="20" fill="#134e4a">{xml_escape(clean_code)}</text>'
            f"</svg>"
        )
        svg_bytes = fallback_svg.encode("utf-8")

    res = Response(svg_bytes, mimetype="image/svg+xml; charset=utf-8")
    res.headers["Cache-Control"] = "public, max-age=3600"
    return res


@public_bp.route("/verify-hold/<pickup_code>")
def verify_hold_pass(pickup_code):
    clean_code = re.sub(r"[^A-Z0-9-]", "", (pickup_code or "").strip().upper())[:20]
    if not clean_code:
        return render_not_found("Invalid counter pickup code.")

    db = get_db()
    expire_stale_reservations(db)
    row = db.execute("""
        SELECT
            r.id AS reservation_id,
            r.customer_phone,
            r.customer_name,
            COALESCE(r.quantity, 1) AS quantity,
            COALESCE(r.status, 'Pending') AS status,
            r.pickup_code,
            r.created_at,
            r.expires_at,
            i.med_name,
            i.salt_composition,
            i.dosage,
            i.price,
            i.rx_required,
            s.id AS shop_id,
            s.name AS shop_name,
            s.city
        FROM reservations r
        JOIN inventory i ON i.id = r.inventory_id
        JOIN shops s ON s.id = i.shop_id
        WHERE UPPER(r.pickup_code) = ?
        ORDER BY r.id DESC
        LIMIT 1
    """, (clean_code,)).fetchone()
    if not row:
        return render_not_found(f"No counter reservation matched pickup code '{clean_code}'.")

    d = dict(row)
    digits = normalize_phone_digits(d.get("customer_phone") or "")
    d["masked_phone"] = f"******{digits[-4:]}" if len(digits) >= 4 else "Verified Customer"
    qty = int(d.get("quantity") or 1)
    unit_price = float(d.get("price") or 0.0)
    d["total_price"] = round(qty * unit_price, 2)
    d["rx_required"] = infer_rx_required(d.get("med_name"), d.get("salt_composition"), d.get("rx_required"))
    d["shop_url"] = shop_canonical_path(d["shop_id"], d["shop_name"])
    return render_template(
        "verify_hold.html",
        hold=d,
        canonical_url=build_canonical_url(f"/verify-hold/{clean_code}"),
    )
