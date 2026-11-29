"""MEDI-Finder Flask Application Assembly, Security Middleware & Error Handlers."""

import gzip
import hmac
import os
import re
import sys
from urllib.parse import urlencode, urlparse

_REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _REPO_ROOT not in sys.path:
    sys.path.insert(0, _REPO_ROOT)

sys.modules.setdefault("MediFinder.app", sys.modules[__name__])
sys.modules.setdefault("app", sys.modules[__name__])

from flask import Flask, Response, jsonify, redirect, render_template, request, session  # noqa: E402

from MediFinder.clinical import (  # noqa: E402
    analyze_medication_safety,
    calculate_haversine,
    infer_rx_required,
)
from MediFinder.config import (  # noqa: E402
    ADMIN_USERNAME,
    ASSET_VERSION,
    COMPRESSIBLE_MIMETYPES,
    DEFAULT_DB_PATH,
    SINGLE_HOP_TRAILING_SLASH_PATHS,
    UPLOAD_FOLDER,
)
from MediFinder.db import (  # noqa: E402
    _initialized_dbs,
    _translate_sql_for_postgres,
    bind_app,
    get_db,
    init_db,
)
from MediFinder.routes import register_blueprints  # noqa: E402
from MediFinder.routes.api import get_csrf_token  # noqa: E402
from MediFinder.seo import (  # noqa: E402
    build_canonical_url,
    get_base_url,
    json_ld_dumps,
    render_not_found,
    salt_slug,
    shop_canonical_path,
    slugify_text,
)

app = Flask(__name__)
app.secret_key = (
    os.environ.get("SECRET_KEY")
    or os.environ.get("FLASK_SECRET_KEY")
    or "medfinder_secure_production_key_2026"
)

app.config["UPLOAD_FOLDER"] = UPLOAD_FOLDER
app.config["DATABASE"] = DEFAULT_DB_PATH
app.config["MAX_CONTENT_LENGTH"] = 16 * 1024 * 1024
app.config["TEMPLATES_AUTO_RELOAD"] = True
app.config["MAX_ACTIVE_HOLDS_PER_PHONE"] = int(os.environ.get("MAX_ACTIVE_HOLDS_PER_PHONE", "5"))
os.makedirs(UPLOAD_FOLDER, exist_ok=True)

bind_app(app)
app.jinja_env.globals["csrf_token"] = get_csrf_token


@app.context_processor
def inject_seo_globals():
    return {
        "asset_version": ASSET_VERSION,
        "base_url": get_base_url(),
        "canonical_url": build_canonical_url(),
        "google_site_verification": os.environ.get("GOOGLE_SITE_VERIFICATION", "").strip(),
        "json_ld_dumps": json_ld_dumps,
        "slugify_text": slugify_text,
        "salt_slug": salt_slug,
        "shop_canonical_path": shop_canonical_path,
    }


def _is_cross_origin_header(raw_url, req_host):
    if not raw_url or not req_host:
        return False
    parsed = urlparse(raw_url)
    return bool(parsed.netloc and parsed.netloc.lower() != req_host.lower())


@app.before_request
def enforce_request_integrity():
    if request.method in ("GET", "HEAD"):
        req_path = request.path or "/"
        if req_path in ("/index.html", "/home", "/index.htm"):
            kept = {k: v for k, v in request.args.items() if k in ("q", "city") and v}
            dest = f"/?{urlencode(kept)}" if kept else "/"
            return redirect(dest, code=301)
        if req_path != "/" and req_path.endswith("/"):
            trimmed = req_path.rstrip("/")
            if trimmed in SINGLE_HOP_TRAILING_SLASH_PATHS:
                return redirect(trimmed, code=301)
            if trimmed.startswith("/salt/"):
                raw_salt = trimmed[len("/salt/"):]
                return redirect(f"/salt/{slugify_text(raw_salt)}", code=301)
            if trimmed.startswith("/pharmacy/"):
                raw_shop = trimmed[len("/pharmacy/"):]
                m = re.match(r"^(\d+)", raw_shop)
                if m:
                    sid = int(m.group(1))
                    row = get_db().execute("SELECT name, status FROM shops WHERE id = ?", (sid,)).fetchone()
                    if row and row["status"] == "Verified":
                        return redirect(shop_canonical_path(sid, row["name"]), code=301)
                return redirect(trimmed, code=301)
        return None

    if request.method not in ("POST", "PUT", "PATCH", "DELETE"):
        return None

    # 1. Reject cross-origin state-mutating requests via Origin or fallback Referer
    req_host = (request.host or "").split(",")[0].strip()
    origin = request.headers.get("Origin", "").strip()
    referer = request.headers.get("Referer", "").strip()
    if (origin and _is_cross_origin_header(origin, req_host)) or (
        not origin and referer and _is_cross_origin_header(referer, req_host)
    ):
        if request.path.startswith("/api/"):
            return jsonify({"success": False, "error": "Cross-origin request blocked."}), 403
        return Response("Forbidden: Cross-origin request blocked.", status=403)

    # 2. Validate explicit CSRF token in constant time when provided via form or X-CSRF-Token header
    submitted_token = (
        request.headers.get("X-CSRF-Token")
        or request.form.get("_csrf_token")
        or ""
    ).strip()
    expected_token = session.get("_csrf_token", "")
    if submitted_token and expected_token and not hmac.compare_digest(submitted_token, expected_token):
        if request.path.startswith("/api/"):
            return jsonify({"success": False, "error": "Invalid or expired security token. Please refresh."}), 403
        return Response("Forbidden: Invalid CSRF token.", status=403)

    return None


@app.after_request
def apply_iframe_and_freshness_headers(response):
    """Ensure proxied HTTPS preview iframes receive working cookies, security headers, and fast gzip delivery."""
    if request.is_secure or request.headers.get("X-Forwarded-Proto", "").startswith("https"):
        cookies = response.headers.getlist("Set-Cookie")
        if cookies:
            response.headers.pop("Set-Cookie", None)
            for cookie in cookies:
                if "SameSite=" in cookie:
                    cookie = (
                        cookie.replace("SameSite=Lax", "SameSite=None")
                        .replace("SameSite=Strict", "SameSite=None")
                    )
                else:
                    cookie = f"{cookie}; SameSite=None"
                if "; Secure" not in cookie:
                    cookie = f"{cookie}; Secure"
                response.headers.add("Set-Cookie", cookie)

    response.headers.setdefault("X-Content-Type-Options", "nosniff")
    response.headers.setdefault("Referrer-Policy", "strict-origin-when-cross-origin")

    if "noindex" in (response.headers.get("X-Robots-Tag") or "").lower():
        response.headers.pop("X-Robots-Tag", None)

    path = request.path or "/"
    if path.startswith(("/static/images/", "/static/icons/", "/static/vendor/")):
        response.headers["Cache-Control"] = "public, max-age=604800"
    elif (
        path.startswith("/api/")
        or path.startswith("/static/js/")
        or path.startswith("/static/css/")
        or response.mimetype == "text/html"
    ):
        response.headers["Cache-Control"] = "no-store, no-cache, must-revalidate, max-age=0"

    accept_enc = request.headers.get("Accept-Encoding", "")
    if (
        "gzip" in accept_enc.lower()
        and response.status_code in (200, 404)
        and "Content-Encoding" not in response.headers
        and (response.mimetype or "") in COMPRESSIBLE_MIMETYPES
        and request.method != "HEAD"
    ):
        if response.direct_passthrough:
            response.make_sequence()
        raw_body = response.get_data()
        if len(raw_body) >= 512:
            compressed = gzip.compress(raw_body, compresslevel=5)
            if len(compressed) < len(raw_body):
                response.set_data(compressed)
                response.headers["Content-Encoding"] = "gzip"
                response.headers["Content-Length"] = str(len(compressed))
                vary = response.headers.get("Vary", "")
                if "Accept-Encoding" not in vary:
                    response.headers["Vary"] = f"{vary}, Accept-Encoding".strip(", ")

    return response


@app.errorhandler(404)
def handle_404_error(_err):
    return render_not_found()


@app.errorhandler(405)
def handle_405_error(_err):
    if request.path.startswith("/api/"):
        return jsonify({"success": False, "error": "HTTP method not allowed for this endpoint."}), 405
    return Response("Method Not Allowed", status=405)


@app.errorhandler(413)
def handle_413_error(_err):
    if request.path.startswith("/api/"):
        return jsonify({"success": False, "error": "Uploaded payload exceeds the 16 MB limit."}), 413
    return Response("Payload Too Large: Uploaded files must be 16 MB or smaller.", status=413)


@app.errorhandler(500)
def handle_500_error(_err):
    if request.path.startswith("/api/"):
        return jsonify({"success": False, "error": "Internal server error. Please try again."}), 500
    return (
        render_template(
            "404.html",
            error_message="An unexpected server error occurred. Please try again in a moment.",
            canonical_url=build_canonical_url(request.path),
        ),
        500,
    )


register_blueprints(app)
init_db()

__all__ = [
    "ADMIN_USERNAME",
    "DEFAULT_DB_PATH",
    "UPLOAD_FOLDER",
    "_initialized_dbs",
    "_translate_sql_for_postgres",
    "analyze_medication_safety",
    "app",
    "calculate_haversine",
    "get_db",
    "infer_rx_required",
    "init_db",
]


if __name__ == "__main__":
    debug_enabled = os.environ.get("FLASK_DEBUG", "0").lower() in ("1", "true", "yes")
    app.run(host="0.0.0.0", port=int(os.environ.get("PORT", 5000)), debug=debug_enabled)
