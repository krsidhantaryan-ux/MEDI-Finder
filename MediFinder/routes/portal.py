"""Pharmacy registration, authentication, inventory dashboard, CSV bulk sync, and catalog starter pack routes."""

import csv
import io

from flask import Blueprint, Response, jsonify, redirect, render_template, request, session
from werkzeug.security import generate_password_hash

from MediFinder.clinical import (
    expire_stale_reservations,
    infer_rx_required,
    is_allowed_file,
    is_batch_expired,
    save_file,
    verify_shop_password,
)
from MediFinder.db import format_fallback_pickup_code, get_db
from MediFinder.seo import invalidate_ssr_cache

portal_bp = Blueprint("portal", __name__)


def _compute_dashboard_kpis(items, reservations):
    total_skus = len(items)
    low_stock_count = 0
    expired_count = 0
    for item in items:
        avail = max(0, int(item["stock_quantity"] or 0) - int(item["active_holds"] or 0))
        if avail <= 5:
            low_stock_count += 1
        if is_batch_expired(item["expiry_date"]):
            expired_count += 1

    active_holds_count = sum(1 for r in reservations if (r["status"] or "Pending") == "Pending")
    completed_count = sum(1 for r in reservations if r["status"] == "Completed")
    return {
        "total_skus": total_skus,
        "low_stock_count": low_stock_count,
        "expired_count": expired_count,
        "active_holds_count": active_holds_count,
        "completed_count": completed_count,
    }


@portal_bp.route("/register", methods=["GET", "POST"])
def register():
    prefill = {
        "name": request.args.get("name", "").strip(),
        "city": request.args.get("city", "").strip(),
        "lat": request.args.get("lat", "").strip(),
        "lng": request.args.get("lng", "").strip(),
        "phone": request.args.get("phone", "").strip(),
        "opening_hours": request.args.get("hours", "").strip(),
    }

    if request.method == "POST":
        name = request.form.get("name", "").strip()
        password = request.form.get("password", "").strip()
        license_number = request.form.get("license_number", "").strip()
        phone = request.form.get("phone", "").strip()
        opening_hours = request.form.get("opening_hours", "").strip()
        city = request.form.get("city", "").strip()
        raw_lat = request.form.get("lat", "").strip()
        raw_lng = request.form.get("lng", "").strip()

        lat_val, lng_val = None, None
        if raw_lat and raw_lng:
            try:
                p_lat, p_lng = float(raw_lat), float(raw_lng)
                if -90.0 <= p_lat <= 90.0 and -180.0 <= p_lng <= 180.0:
                    lat_val, lng_val = p_lat, p_lng
            except ValueError:
                pass

        raw_license = request.files.get("license_image")
        raw_gst = request.files.get("gst_certificate")
        raw_photo = request.files.get("shop_photo")

        if raw_gst and raw_gst.filename and not is_allowed_file(raw_gst.filename):
            return render_template("register.html", error="GST certificate must be an image or PDF file.", prefill=prefill)

        license_file = save_file(raw_license)
        gst_file = save_file(raw_gst)
        photo_file = save_file(raw_photo)

        if name and password and license_number and license_file and photo_file:
            db = get_db()
            existing = db.execute("SELECT id FROM shops WHERE LOWER(name) = LOWER(?)", (name,)).fetchone()
            if existing:
                return render_template("register.html", error="Shop name already registered.", prefill=prefill)

            hashed_pw = generate_password_hash(password)
            try:
                cur = db.cursor()
                cur.execute("""
                    INSERT INTO shops (
                        name, city, lat, lng, password, license_number, license_image, gst_certificate,
                        shop_photo, phone, opening_hours, status
                    )
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'Pending')
                """, (name, city, lat_val, lng_val, hashed_pw, license_number, license_file, gst_file, photo_file, phone, opening_hours))
                db.commit()
                session["shop_id"] = cur.lastrowid
                return redirect("/dashboard")
            except Exception:
                return render_template("register.html", error="Shop name already registered.", prefill=prefill)

        return render_template(
            "register.html",
            error="Please fill in all required fields and upload valid image files (.png, .jpg, .jpeg, .webp).",
            prefill=prefill,
        )

    return render_template("register.html", prefill=prefill)


@portal_bp.route("/login", methods=["GET", "POST"])
def login():
    if request.method == "POST":
        username = request.form.get("username", "").strip()
        password = request.form.get("password", "").strip()

        db = get_db()
        candidates = db.execute("SELECT * FROM shops WHERE name = ? ORDER BY id DESC", (username,)).fetchall()
        if not candidates:
            candidates = db.execute(
                "SELECT * FROM shops WHERE LOWER(name) = LOWER(?) ORDER BY id DESC",
                (username,),
            ).fetchall()

        for shop in candidates:
            pw_matches, needs_rehash = verify_shop_password(shop["password"], password)
            if pw_matches:
                if needs_rehash:
                    db.execute(
                        "UPDATE shops SET password = ? WHERE id = ?",
                        (generate_password_hash(password), shop["id"]),
                    )
                    db.commit()
                session["shop_id"] = shop["id"]
                return redirect("/dashboard")

        return render_template("login.html", error="Invalid Shop Name or Password.")

    return render_template("login.html")


@portal_bp.route("/logout")
def logout():
    session.pop("shop_id", None)
    return redirect("/")


@portal_bp.route("/dashboard", methods=["GET", "POST"])
def dashboard():
    if "shop_id" not in session:
        return redirect("/login")

    db = get_db()
    shop = db.execute("SELECT * FROM shops WHERE id = ?", (session["shop_id"],)).fetchone()
    if not shop:
        session.pop("shop_id", None)
        return redirect("/login")

    expire_stale_reservations(db)

    if request.method == "POST":
        med_name = request.form.get("med_name", "").strip()
        salt_composition = request.form.get("salt_composition", "").strip()
        price = max(0.0, request.form.get("price", type=float, default=0.0))
        stock_quantity = max(0, request.form.get("stock_quantity", type=int, default=1))
        dosage = request.form.get("dosage", "").strip()
        expiry_date = request.form.get("expiry_date", "").strip()[:10]
        rx_flag = 1 if request.form.get("rx_required") in ("1", "on", "true", "yes") else 0
        if not rx_flag and infer_rx_required(med_name, salt_composition, 0):
            rx_flag = 1

        if med_name:
            db.execute("""
                INSERT INTO inventory (
                    shop_id, med_name, salt_composition, price, stock_quantity, dosage, rx_required, expiry_date
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """, (session["shop_id"], med_name, salt_composition, price, stock_quantity, dosage, rx_flag, expiry_date))
            db.commit()
            invalidate_ssr_cache()
            return redirect("/dashboard")

    raw_items = db.execute("""
        SELECT
            i.*,
            COALESCE((
                SELECT SUM(COALESCE(r.quantity, 1))
                FROM reservations r
                WHERE r.inventory_id = i.id AND r.status = 'Pending'
            ), 0) AS active_holds
        FROM inventory i
        WHERE i.shop_id = ?
        ORDER BY i.id DESC
    """, (session["shop_id"],)).fetchall()

    items = []
    for row in raw_items:
        d = dict(row)
        d["is_expired"] = is_batch_expired(d.get("expiry_date"))
        d["rx_effective"] = infer_rx_required(d.get("med_name"), d.get("salt_composition"), d.get("rx_required"))
        items.append(d)

    reservations = db.execute("""
        SELECT
            r.id,
            r.customer_phone,
            r.customer_name,
            COALESCE(r.quantity, 1) AS quantity,
            COALESCE(r.status, 'Pending') AS status,
            r.pickup_code,
            r.created_at,
            r.expires_at,
            i.med_name
        FROM reservations r
        JOIN inventory i ON r.inventory_id = i.id
        WHERE i.shop_id = ?
        ORDER BY
            CASE WHEN COALESCE(r.status, 'Pending') = 'Pending' THEN 0 ELSE 1 END,
            r.id DESC
    """, (session["shop_id"],)).fetchall()

    kpi = _compute_dashboard_kpis(items, reservations)
    csv_notice = session.pop("csv_notice", None)

    return render_template(
        "dashboard.html",
        items=items,
        shop=shop,
        reservations=reservations,
        kpi=kpi,
        csv_notice=csv_notice,
    )


@portal_bp.route("/api/dashboard/summary")
def api_dashboard_summary():
    if "shop_id" not in session:
        return jsonify({"authenticated": False}), 401

    db = get_db()
    expire_stale_reservations(db)
    raw_items = db.execute("""
        SELECT
            i.*,
            COALESCE((
                SELECT SUM(COALESCE(r.quantity, 1))
                FROM reservations r
                WHERE r.inventory_id = i.id AND r.status = 'Pending'
            ), 0) AS active_holds
        FROM inventory i
        WHERE i.shop_id = ?
    """, (session["shop_id"],)).fetchall()
    items = [dict(r) for r in raw_items]

    reservations = db.execute("""
        SELECT
            r.id,
            r.customer_phone,
            r.customer_name,
            COALESCE(r.quantity, 1) AS quantity,
            COALESCE(r.status, 'Pending') AS status,
            r.pickup_code,
            r.created_at,
            r.expires_at,
            i.med_name
        FROM reservations r
        JOIN inventory i ON r.inventory_id = i.id
        WHERE i.shop_id = ?
        ORDER BY
            CASE WHEN COALESCE(r.status, 'Pending') = 'Pending' THEN 0 ELSE 1 END,
            r.id DESC
        LIMIT 25
    """, (session["shop_id"],)).fetchall()

    kpi = _compute_dashboard_kpis(items, reservations)
    pending_list = [
        {
            "id": r["id"],
            "med_name": r["med_name"],
            "quantity": int(r["quantity"] or 1),
            "customer_name": r["customer_name"] or "",
            "customer_phone": r["customer_phone"] or "",
            "pickup_code": r["pickup_code"] or format_fallback_pickup_code(r["id"]),
            "expires_at": r["expires_at"] or "",
        }
        for r in reservations
        if (r["status"] or "Pending") == "Pending"
    ]

    return jsonify({
        "authenticated": True,
        "kpi": kpi,
        "pending_holds": pending_list,
    })


@portal_bp.route("/inventory/<int:med_id>/adjust_stock", methods=["POST"])
def adjust_medicine_stock(med_id):
    if "shop_id" not in session:
        if request.is_json or request.headers.get("Accept") == "application/json":
            return jsonify({"ok": False, "error": "Authentication required"}), 401
        return redirect("/login")

    payload = request.get_json(silent=True) or {}
    raw_delta = payload.get("delta") if "delta" in payload else request.form.get("delta", "0")
    try:
        delta = int(raw_delta)
    except (TypeError, ValueError):
        delta = 0

    db = get_db()
    row = db.execute("""
        SELECT
            i.id,
            i.stock_quantity,
            COALESCE((
                SELECT SUM(COALESCE(r.quantity, 1))
                FROM reservations r
                WHERE r.inventory_id = i.id AND r.status = 'Pending'
            ), 0) AS active_holds
        FROM inventory i
        WHERE i.id = ? AND i.shop_id = ?
    """, (med_id, session["shop_id"])).fetchone()

    if not row:
        if request.is_json or request.headers.get("Accept") == "application/json":
            return jsonify({"ok": False, "error": "Medicine not found"}), 404
        return redirect("/dashboard")

    new_stock = max(0, int(row["stock_quantity"] or 0) + delta)
    db.execute(
        "UPDATE inventory SET stock_quantity = ? WHERE id = ? AND shop_id = ?",
        (new_stock, med_id, session["shop_id"]),
    )
    db.commit()
    invalidate_ssr_cache()

    avail = max(0, new_stock - int(row["active_holds"] or 0))
    if request.is_json or "application/json" in (request.headers.get("Accept") or ""):
        return jsonify({
            "ok": True,
            "med_id": med_id,
            "stock_quantity": new_stock,
            "active_holds": int(row["active_holds"] or 0),
            "available_quantity": avail,
            "low_stock": avail <= 5,
        })
    return redirect("/dashboard")


@portal_bp.route("/dashboard/export_csv")
def export_inventory_csv():
    if "shop_id" not in session:
        return redirect("/login")

    db = get_db()
    rows = db.execute("""
        SELECT med_name, salt_composition, dosage, price, stock_quantity, rx_required, expiry_date
        FROM inventory
        WHERE shop_id = ?
        ORDER BY med_name ASC
    """, (session["shop_id"],)).fetchall()

    buf = io.StringIO()
    writer = csv.writer(buf)
    writer.writerow([
        "med_name",
        "salt_composition",
        "dosage",
        "price",
        "stock_quantity",
        "rx_required",
        "expiry_date",
    ])
    for r in rows:
        writer.writerow([
            r["med_name"] or "",
            r["salt_composition"] or "",
            r["dosage"] or "",
            r["price"] if r["price"] is not None else 0.0,
            r["stock_quantity"] if r["stock_quantity"] is not None else 0,
            1 if infer_rx_required(r["med_name"], r["salt_composition"], r["rx_required"]) else 0,
            r["expiry_date"] or "",
        ])

    return Response(
        buf.getvalue(),
        mimetype="text/csv",
        headers={"Content-Disposition": "attachment; filename=medfinder_inventory.csv"},
    )


@portal_bp.route("/dashboard/import_csv", methods=["POST"])
def import_inventory_csv():
    if "shop_id" not in session:
        return redirect("/login")

    upload = request.files.get("csv_file")
    if not upload or not upload.filename:
        session["csv_notice"] = "Please choose a .csv file to upload."
        return redirect("/dashboard")

    try:
        raw_text = upload.stream.read().decode("utf-8-sig", errors="replace")
    except Exception:
        session["csv_notice"] = "Could not read CSV file encoding."
        return redirect("/dashboard")

    reader = csv.DictReader(io.StringIO(raw_text))
    db = get_db()
    inserted = 0
    updated = 0

    for row in reader:
        norm = {(k or "").strip().lower(): (v or "").strip() for k, v in row.items()}
        med_name = norm.get("med_name") or norm.get("medicine") or norm.get("name") or ""
        if not med_name:
            continue
        salt = norm.get("salt_composition") or norm.get("salt") or norm.get("generic") or ""
        dosage = norm.get("dosage") or ""
        try:
            price = max(0.0, float(norm.get("price") or 0.0))
        except ValueError:
            price = 0.0
        try:
            stock_qty = max(0, int(float(norm.get("stock_quantity") or norm.get("stock") or 0)))
        except ValueError:
            stock_qty = 0
        rx_raw = (norm.get("rx_required") or norm.get("rx") or "").lower()
        rx_flag = 1 if rx_raw in ("1", "true", "yes", "y", "rx", "h") else 0
        if not rx_flag and infer_rx_required(med_name, salt, 0):
            rx_flag = 1
        expiry_date = (norm.get("expiry_date") or norm.get("expiry") or "")[:10]

        existing = db.execute(
            "SELECT id FROM inventory WHERE shop_id = ? AND LOWER(med_name) = LOWER(?)",
            (session["shop_id"], med_name),
        ).fetchone()
        if existing:
            db.execute("""
                UPDATE inventory
                SET salt_composition = ?, dosage = ?, price = ?, stock_quantity = ?, rx_required = ?, expiry_date = ?
                WHERE id = ? AND shop_id = ?
            """, (salt, dosage, price, stock_qty, rx_flag, expiry_date, existing["id"], session["shop_id"]))
            updated += 1
        else:
            db.execute("""
                INSERT INTO inventory (
                    shop_id, med_name, salt_composition, price, stock_quantity, dosage, rx_required, expiry_date
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """, (session["shop_id"], med_name, salt, price, stock_qty, dosage, rx_flag, expiry_date))
            inserted += 1

    db.commit()
    invalidate_ssr_cache()
    session["csv_notice"] = f"CSV sync complete: {inserted} added, {updated} updated."
    return redirect("/dashboard")


@portal_bp.route("/dashboard/import_catalog_pack", methods=["POST"])
def import_catalog_pack():
    if "shop_id" not in session:
        return redirect("/login")

    pack_type = request.form.get("pack_type", "branded").strip().lower()
    is_gen_pack = pack_type in ("generic", "janaushadhi")
    pack_limit = max(1, min(50, request.form.get("limit", type=int, default=25)))
    default_stock = max(1, min(200, request.form.get("default_stock", type=int, default=20)))
    db = get_db()

    rows = db.execute("""
        SELECT med_name, salt_composition, pack_size, mrp, rx_required
        FROM medicine_catalog
        WHERE is_generic = ? AND mrp > 0
        ORDER BY id ASC
        LIMIT ?
    """, (1 if is_gen_pack else 0, pack_limit)).fetchall()

    added = 0
    for r in rows:
        existing = db.execute(
            "SELECT id FROM inventory WHERE shop_id = ? AND LOWER(med_name) = LOWER(?)",
            (session["shop_id"], r["med_name"]),
        ).fetchone()
        if existing:
            continue
        db.execute("""
            INSERT INTO inventory (
                shop_id, med_name, salt_composition, price, stock_quantity, dosage, rx_required, expiry_date
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, '2028-12-31')
        """, (
            session["shop_id"],
            r["med_name"],
            r["salt_composition"] or "",
            round(float(r["mrp"] or 0.0), 2),
            default_stock,
            r["pack_size"] or "",
            1 if infer_rx_required(r["med_name"], r["salt_composition"], r["rx_required"]) else 0,
        ))
        added += 1

    db.commit()
    invalidate_ssr_cache()
    label = "PMBJP Jan Aushadhi Generic" if is_gen_pack else "Indian Branded"
    session["csv_notice"] = f"Imported {added} real {label} medicines from the catalog ({default_stock} units each)."
    return redirect("/dashboard")


@portal_bp.route("/update_location", methods=["POST"])
def update_location():
    if "shop_id" not in session:
        return redirect("/login")

    db = get_db()
    shop = db.execute("SELECT * FROM shops WHERE id = ?", (session["shop_id"],)).fetchone()
    if not shop:
        session.pop("shop_id", None)
        return redirect("/login")

    raw_lat = request.form.get("lat", "").strip()
    raw_lng = request.form.get("lng", "").strip()
    city = request.form.get("city", "").strip() or (shop["city"] or "")
    phone = request.form.get("phone", shop["phone"] or "").strip()
    opening_hours = request.form.get("opening_hours", shop["opening_hours"] or "").strip()

    lat_val = shop["lat"]
    lng_val = shop["lng"]
    if raw_lat and raw_lng:
        try:
            parsed_lat = float(raw_lat)
            parsed_lng = float(raw_lng)
            if -90.0 <= parsed_lat <= 90.0 and -180.0 <= parsed_lng <= 180.0:
                lat_val = parsed_lat
                lng_val = parsed_lng
        except ValueError:
            pass

    db.execute(
        "UPDATE shops SET lat = ?, lng = ?, city = ?, phone = ?, opening_hours = ? WHERE id = ?",
        (lat_val, lng_val, city, phone, opening_hours, session["shop_id"]),
    )
    db.commit()
    invalidate_ssr_cache()
    return redirect("/dashboard")


@portal_bp.route("/update_medicine/<int:med_id>", methods=["POST"])
def update_medicine(med_id):
    if "shop_id" not in session:
        return redirect("/login")

    med_name = request.form.get("med_name", "").strip()
    salt_composition = request.form.get("salt_composition", "").strip()
    dosage = request.form.get("dosage", "").strip()
    price = max(0.0, request.form.get("price", type=float, default=0.0))
    stock_quantity = max(0, request.form.get("stock_quantity", type=int, default=0))
    expiry_date = request.form.get("expiry_date", "").strip()[:10]
    has_rx_field = "rx_required" in request.form or "rx_present" in request.form
    rx_flag = 1 if request.form.get("rx_required") in ("1", "on", "true", "yes") else 0

    db = get_db()
    if med_name:
        if has_rx_field:
            db.execute("""
                UPDATE inventory
                SET med_name = ?, salt_composition = ?, dosage = ?, price = ?, stock_quantity = ?,
                    rx_required = ?, expiry_date = ?
                WHERE id = ? AND shop_id = ?
            """, (med_name, salt_composition, dosage, price, stock_quantity, rx_flag, expiry_date, med_id, session["shop_id"]))
        else:
            db.execute("""
                UPDATE inventory
                SET med_name = ?, salt_composition = ?, dosage = ?, price = ?, stock_quantity = ?
                WHERE id = ? AND shop_id = ?
            """, (med_name, salt_composition, dosage, price, stock_quantity, med_id, session["shop_id"]))
    else:
        db.execute("""
            UPDATE inventory
            SET price = ?, stock_quantity = ?
            WHERE id = ? AND shop_id = ?
        """, (price, stock_quantity, med_id, session["shop_id"]))
    db.commit()
    invalidate_ssr_cache()
    return redirect("/dashboard")


@portal_bp.route("/delete_medicine/<int:med_id>", methods=["POST"])
def delete_medicine(med_id):
    if "shop_id" not in session:
        return redirect("/login")

    db = get_db()
    db.execute("DELETE FROM inventory WHERE id = ? AND shop_id = ?", (med_id, session["shop_id"]))
    db.commit()
    invalidate_ssr_cache()
    return redirect("/dashboard")


@portal_bp.route("/reservation/<int:res_id>/<action>", methods=["POST"])
def update_reservation_status(res_id, action):
    if "shop_id" not in session:
        return redirect("/login")

    if action not in ("complete", "cancel"):
        return redirect("/dashboard")

    db = get_db()
    res_row = db.execute("""
        SELECT r.id, r.inventory_id, COALESCE(r.quantity, 1) AS quantity, COALESCE(r.status, 'Pending') AS status
        FROM reservations r
        JOIN inventory i ON r.inventory_id = i.id
        WHERE r.id = ? AND i.shop_id = ?
    """, (res_id, session["shop_id"])).fetchone()

    if res_row and res_row["status"] == "Pending":
        if action == "complete":
            db.execute(
                "UPDATE inventory SET stock_quantity = MAX(0, COALESCE(stock_quantity, 0) - ?) WHERE id = ?",
                (res_row["quantity"], res_row["inventory_id"]),
            )
            db.execute("UPDATE reservations SET status = 'Completed' WHERE id = ?", (res_id,))
        elif action == "cancel":
            db.execute("UPDATE reservations SET status = 'Cancelled' WHERE id = ?", (res_id,))
        db.commit()
        invalidate_ssr_cache()

    return redirect("/dashboard")
