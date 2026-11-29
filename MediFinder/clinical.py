"""Clinical safety engine, Schedule H compliance, IST schedule parser, Haversine geospatial math & WebP file storage."""

from datetime import datetime, timezone
import io
import math
import os
import random
import re
import uuid

from flask import current_app
from werkzeug.security import check_password_hash
from werkzeug.utils import secure_filename

from MediFinder.config import (
    ALLOWED_EXTENSIONS,
    INTERACTION_RULES,
    IST_OFFSET,
    SALT_SYNONYMS,
    SCHEDULE_H_SALT_KEYWORDS,
)


def normalize_phone_digits(phone):
    digits = "".join(ch for ch in str(phone or "") if ch.isdigit())
    if len(digits) > 10 and digits.startswith("91"):
        return digits[-10:]
    return digits


def generate_pickup_code(db):
    for _ in range(16):
        candidate = f"MF-{random.randint(1000, 9999)}"
        clash = db.execute(
            "SELECT id FROM reservations WHERE pickup_code = ? AND status = 'Pending'",
            (candidate,),
        ).fetchone()
        if not clash:
            return candidate
    return f"MF-{random.randint(1000, 9999)}"


def infer_rx_required(med_name, salt_composition, explicit_flag=0):
    try:
        if int(explicit_flag or 0) == 1:
            return True
    except (TypeError, ValueError):
        pass
    haystack = f"{med_name or ''} {salt_composition or ''}".lower()
    return any(kw in haystack for kw in SCHEDULE_H_SALT_KEYWORDS)


def is_batch_expired(expiry_date_str):
    raw = str(expiry_date_str or "").strip()
    if not raw:
        return False
    today_iso = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    if re.match(r"^\d{4}-\d{2}-\d{2}$", raw):
        return raw < today_iso
    if re.match(r"^\d{4}-\d{2}$", raw):
        return raw < today_iso[:7]
    return False


def _parse_clock_minutes(token):
    m = re.match(r"^\s*(\d{1,2})(?::(\d{2}))?\s*(am|pm)?\s*$", token.strip(), re.IGNORECASE)
    if not m:
        return None
    hour = int(m.group(1))
    minute = int(m.group(2) or 0)
    meridiem = (m.group(3) or "").lower()
    if meridiem == "pm" and hour < 12:
        hour += 12
    elif meridiem == "am" and hour == 12:
        hour = 0
    if 0 <= hour <= 23 and 0 <= minute <= 59:
        return hour * 60 + minute
    return None


def evaluate_shop_open_status(opening_hours, now_ist=None):
    """Return (is_24x7, is_open_now) for a pharmacy opening_hours string."""
    raw = str(opening_hours or "").strip()
    if not raw:
        return False, False

    lower = raw.lower()
    if any(tag in lower for tag in ("24x7", "24/7", "24*7", "24 hours", "24 hrs", "always open")):
        return True, True
    if "closed" in lower and "-" not in lower:
        return False, False

    parts = re.split(r"\s*(?:-|–|—|to)\s*", raw, maxsplit=1, flags=re.IGNORECASE)
    if len(parts) == 2:
        start_m = _parse_clock_minutes(parts[0])
        end_m = _parse_clock_minutes(parts[1])
        if start_m is not None and end_m is not None:
            current = now_ist or datetime.now(IST_OFFSET)
            cur_m = current.hour * 60 + current.minute
            if start_m <= end_m:
                return False, (start_m <= cur_m <= end_m)
            return False, (cur_m >= start_m or cur_m <= end_m)

    return False, True


def extract_normalized_salts(med_name="", salt_composition=""):
    source = str(salt_composition or "").strip()
    if not source:
        lower_name = str(med_name or "").lower()
        for candidate in (*SCHEDULE_H_SALT_KEYWORDS, "paracetamol", "aspirin", "ibuprofen", "diclofenac", "cetirizine"):
            if candidate in lower_name:
                source = candidate
                break
        if any(tag in lower_name for tag in ("dolo", "crocin", "calpol", "pcm")):
            source = "paracetamol"
        elif "ecosprin" in lower_name:
            source = "aspirin"
        elif "augmentin" in lower_name:
            source = "amoxicillin + clavulanic acid"

    tokens = re.split(r"\s*(?:\+|/|&|,|\band\b)\s*", source.lower())
    salts = []
    for tok in tokens:
        cleaned = re.sub(r"\b\d+(?:\.\d+)?\s*(?:mg|mcg|g|ml|iu|%)\b", "", tok)
        cleaned = re.sub(r"\([^)]*\)", "", cleaned)
        cleaned = re.sub(r"\s+", " ", cleaned).strip(" .-_")
        if not cleaned:
            continue
        canonical = SALT_SYNONYMS.get(cleaned, cleaned)
        if canonical and canonical not in salts:
            salts.append(canonical)
    return salts


def analyze_medication_safety(med_items):
    """
    Inspect a list of medicines [{'med_name': ..., 'salt_composition': ...}] for:
      1) Duplicate active salts across distinct brands/entries
      2) Clinically significant drug-class interactions
    """
    normalized_entries = []
    for raw in med_items or []:
        if isinstance(raw, str):
            med_name = raw.strip()
            salt_comp = ""
        elif isinstance(raw, dict):
            med_name = str(raw.get("med_name") or raw.get("name") or "").strip()
            salt_comp = str(raw.get("salt_composition") or raw.get("salt") or "").strip()
        else:
            continue
        if not med_name and not salt_comp:
            continue
        salts = extract_normalized_salts(med_name, salt_comp)
        normalized_entries.append({
            "med_name": med_name or salt_comp.title(),
            "salt_composition": salt_comp,
            "salts": salts,
        })

    warnings = []
    salt_to_meds = {}
    for entry in normalized_entries:
        for salt in entry["salts"]:
            salt_to_meds.setdefault(salt, [])
            if entry["med_name"] not in salt_to_meds[salt]:
                salt_to_meds[salt].append(entry["med_name"])

    for salt, meds in salt_to_meds.items():
        if len(meds) >= 2:
            extra_note = (
                " Combining multiple Paracetamol brands risks accidental liver overdose (max adult daily limit: 4,000 mg)."
                if salt == "paracetamol"
                else " Taking duplicate medicines with the same active ingredient risks accidental double-dosing."
            )
            warnings.append({
                "type": "duplicate_salt",
                "severity": "High",
                "salt": salt.title(),
                "medicines": meds,
                "message": f"Duplicate Active Salt ({salt.title()}): present in {', '.join(meds)}.{extra_note}",
            })

    seen_rule_keys = set()
    for i in range(len(normalized_entries)):
        for j in range(i + 1, len(normalized_entries)):
            a = normalized_entries[i]
            b = normalized_entries[j]
            salts_a = set(a["salts"])
            salts_b = set(b["salts"])
            for group_1, group_2, severity, advice in INTERACTION_RULES:
                matched = (bool(salts_a & group_1) and bool(salts_b & group_2)) or (
                    bool(salts_a & group_2) and bool(salts_b & group_1)
                )
                if not matched:
                    continue
                if group_1 == group_2 and (salts_a & group_1) == (salts_b & group_2):
                    continue
                pair_names = sorted([a["med_name"], b["med_name"]])
                rule_key = (tuple(pair_names), advice)
                if rule_key not in seen_rule_keys:
                    seen_rule_keys.add(rule_key)
                    warnings.append({
                        "type": "interaction",
                        "severity": severity,
                        "medicines": pair_names,
                        "message": f"{pair_names[0]} + {pair_names[1]}: {advice}",
                    })

    return warnings


def expire_stale_reservations(db):
    db.execute("""
        UPDATE reservations
        SET status = 'Expired'
        WHERE status = 'Pending'
          AND (
              (expires_at IS NOT NULL AND expires_at != '' AND datetime(expires_at) <= datetime('now'))
              OR ((expires_at IS NULL OR expires_at = '') AND created_at IS NOT NULL AND datetime(created_at, '+2 hours') <= datetime('now'))
          )
    """)
    db.commit()


def compute_seconds_remaining(expires_at_val):
    raw = str(expires_at_val or "").strip()
    if not raw:
        return 0
    cleaned = raw.replace("T", " ").split(".")[0].replace("Z", "")
    try:
        exp_dt = datetime.strptime(cleaned, "%Y-%m-%d %H:%M:%S").replace(tzinfo=timezone.utc)
        now_dt = datetime.now(timezone.utc)
        return max(0, int((exp_dt - now_dt).total_seconds()))
    except ValueError:
        return 0


def calculate_haversine(lat1, lon1, lat2, lon2):
    if None in (lat1, lon1, lat2, lon2):
        return None
    try:
        lat1, lon1, lat2, lon2 = float(lat1), float(lon1), float(lat2), float(lon2)
    except (TypeError, ValueError):
        return None
    radius_km = 6371.0
    dlat, dlon = math.radians(lat2 - lat1), math.radians(lon2 - lon1)
    a = (
        math.sin(dlat / 2) ** 2
        + math.cos(math.radians(lat1)) * math.cos(math.radians(lat2)) * math.sin(dlon / 2) ** 2
    )
    return round(radius_km * (2 * math.atan2(math.sqrt(a), math.sqrt(1 - a))), 2)


def is_allowed_file(filename):
    return "." in filename and filename.rsplit(".", 1)[1].lower() in ALLOWED_EXTENSIONS


def save_file(file_obj):
    if not file_obj or not file_obj.filename:
        return None
    safe_name = secure_filename(file_obj.filename)
    if not safe_name or not is_allowed_file(safe_name):
        return None
    upload_dir = current_app.config["UPLOAD_FOLDER"]
    os.makedirs(upload_dir, exist_ok=True)
    stem, ext = os.path.splitext(safe_name)
    ext_lower = ext.lower().lstrip(".")
    prefix = uuid.uuid4().hex[:10]

    if ext_lower in ("png", "jpg", "jpeg", "gif"):
        try:
            from PIL import Image

            raw_bytes = file_obj.read()
            with Image.open(io.BytesIO(raw_bytes)) as img:
                webp_name = f"{prefix}_{stem}.webp"
                webp_path = os.path.join(upload_dir, webp_name)
                if img.mode not in ("RGB", "RGBA"):
                    img = img.convert("RGBA" if "A" in img.getbands() else "RGB")
                img.save(webp_path, "WEBP", quality=84, method=4)
                return webp_name
        except Exception:
            try:
                file_obj.stream.seek(0)
            except Exception:
                pass

    unique_name = f"{prefix}_{safe_name}"
    filepath = os.path.join(upload_dir, unique_name)
    file_obj.save(filepath)
    return unique_name


def verify_shop_password(stored_password, candidate_password):
    """Verify hashed or legacy plaintext passwords. Returns (matched, needs_rehash)."""
    if not stored_password or not candidate_password:
        return False, False
    looks_hashed = stored_password.startswith(("scrypt:", "pbkdf2:"))
    try:
        if check_password_hash(stored_password, candidate_password):
            return True, False
    except ValueError:
        pass
    if not looks_hashed and stored_password == candidate_password:
        return True, True
    return False, False
