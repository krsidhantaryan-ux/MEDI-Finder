"""Admin Drug-License compliance console routes."""

import hmac
import os

from flask import Blueprint, current_app, redirect, render_template, request, session
from werkzeug.security import check_password_hash

from MediFinder.config import ADMIN_PASSWORD_HASH, ADMIN_USERNAME
from MediFinder.db import get_db
from MediFinder.seo import invalidate_ssr_cache

admin_bp = Blueprint("admin", __name__)


@admin_bp.route("/admin", methods=["GET", "POST"])
def admin():
    if request.method == "POST":
        username = request.form.get("username", "").strip()
        password = request.form.get("password", "").strip()

        pw_valid = check_password_hash(ADMIN_PASSWORD_HASH, password)
        user_valid = hmac.compare_digest(username, ADMIN_USERNAME)
        if user_valid and pw_valid:
            session["admin"] = True
            return redirect("/admin/dashboard")

        return render_template("admin.html", error="Invalid admin credentials.")

    return render_template("admin.html")


@admin_bp.route("/admin/dashboard")
def admin_dashboard():
    if not session.get("admin"):
        return redirect("/admin")

    db = get_db()
    pending = db.execute("SELECT * FROM shops WHERE status = 'Pending' ORDER BY id DESC").fetchall()
    verified = db.execute("SELECT * FROM shops WHERE status = 'Verified' ORDER BY id DESC").fetchall()
    rejected = db.execute("SELECT * FROM shops WHERE status = 'Rejected' ORDER BY id DESC").fetchall()

    upload_dir = current_app.config["UPLOAD_FOLDER"]
    existing_uploads = set()
    if os.path.isdir(upload_dir):
        for fname in os.listdir(upload_dir):
            existing_uploads.add(fname)
            stem, ext = os.path.splitext(fname)
            if ext.lower() == ".webp":
                for legacy_ext in (".png", ".jpg", ".jpeg"):
                    existing_uploads.add(f"{stem}{legacy_ext}")

    return render_template(
        "admin_dashboard.html",
        pending=pending,
        verified=verified,
        rejected=rejected,
        existing_uploads=existing_uploads,
    )


def _set_shop_status(shop_id, status):
    if not session.get("admin"):
        return redirect("/admin")
    db = get_db()
    db.execute("UPDATE shops SET status = ? WHERE id = ?", (status, shop_id))
    db.commit()
    invalidate_ssr_cache()
    return redirect("/admin/dashboard")


@admin_bp.route("/approve/<int:shop_id>", methods=["GET", "POST"])
def approve(shop_id):
    return _set_shop_status(shop_id, "Verified")


@admin_bp.route("/reject/<int:shop_id>", methods=["GET", "POST"])
def reject(shop_id):
    return _set_shop_status(shop_id, "Rejected")


@admin_bp.route("/pending/<int:shop_id>", methods=["GET", "POST"])
def mark_pending(shop_id):
    return _set_shop_status(shop_id, "Pending")


@admin_bp.route("/admin/logout")
def admin_logout():
    session.pop("admin", None)
    return redirect("/admin")
