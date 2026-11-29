# MEDI-Finder

**Hyperlocal Real-Time Pharmacy Inventory, PMBJP Jan Aushadhi Generic Salt Comparison & 2-Hour Counter Hold Platform**

![Python 3.11+](https://img.shields.io/badge/Python-3.11%2B-0f766e?logo=python&logoColor=white)
![Flask 3.x](https://img.shields.io/badge/Flask-3.x-0369a1?logo=flask&logoColor=white)
![Database](https://img.shields.io/badge/Database-SQLite3%20%7C%20PostgreSQL%2017-15803d?logo=postgresql&logoColor=white)
![Catalog](https://img.shields.io/badge/Medicine%20Catalog-11%2C407%20Formulations-1d4ed8)
![Tests](https://img.shields.io/badge/Automated%20Tests-16%2F16%20Passing-16a34a)

**MEDI-Finder** connects walk-in patients directly with **Drug-License verified neighborhood pharmacies** during urgent prescriptions. Instead of calling store to store or waiting hours for courier delivery, patients can search by **brand name** or **active pharmaceutical salt**, compare live counter ₹ MRP against chemically identical **PMBJP Jan Aushadhi generic substitutes**, inspect turn-by-turn **OSRM road routes**, and lock stock for **2 hours** using a scannable **`MF-XXXX` Counter Pickup QR Pass**.

---

## Key Highlights & Verified Benchmarks

| Metric | Verified Value |
| :--- | :--- |
| **Standardized Medicine Catalog** | **`11,407`** formulations (`9,431` Indian Branded + `1,976` PMBJP Jan Aushadhi Generics) |
| **Branded vs. Generic Mean MRP** | **`₹427.45`** (Branded) vs. **`₹122.16`** (PMBJP Generic) — **`71.42%` lower average generic MRP** |
| **Counter Hold Mechanism** | **2-Hour atomic stock lock** (`MF-XXXX` code + ISO-18004 SVG QR verification pass, max `5` active/phone) |
| **Multi-Medicine Prescription Matcher** | Ranks nearby pharmacies by item coverage (up to **15 medicines**), total ₹ basket cost, and road distance |
| **Geospatial Discovery & Routing** | Live hardware GPS (`watchPosition`), **OSRM** road polylines, and **OpenStreetMap Overpass** (`4.5 km` scan) |
| **Database Engine** | Dual-adapter **SQLite3** (`MediFinder/database.db` out of the box) + **Supabase PostgreSQL 17** |
| **Automated Test Coverage** | **`16 / 16`** end-to-end unit, security, clinical safety, API, and technical SEO test suites |

---

## Core Platform Capabilities

### 1. Patient Search, Generic Salt Transparency & 2-Hour Holds
- **Brand & Active Salt Search (`/` & `/api/search`)**: Instant search and autocomplete across verified pharmacy inventory and the `11,407`-item Indian pharmaceutical catalog, with synonym normalization (`PCM` / `Acetaminophen` ↔ `Paracetamol`, `ASA` ↔ `Aspirin`).
- **Same-Salt Generic Substitutes (`/api/substitutes` & `/salt/<slug>`)**: Automatically surfaces lower-cost generic equivalents sharing the exact active salt composition with calculated `₹` and `%` savings.
- **1-Stop Prescription Matcher (`POST /api/prescription-match`)**: Evaluates multi-drug prescriptions against all verified local pharmacies to find the single store stocking the highest item count at the lowest combined bill.
- **2-Hour Counter Hold & Scannable QR Pass (`POST /api/reserve`, `/api/pickup-qr.svg`, `/verify-hold/<code>`)**: Reserves units against live stock for 120 minutes, generates an `MF-XXXX` pickup code + camera-scannable SVG QR pass, and auto-expires uncollected holds.

### 2. Clinical Safety & Regulatory Intelligence
- **Duplicate-Salt & Drug-Class Interaction Engine (`POST /api/safety-check`)**: Flags accidental duplicate active ingredients (e.g., two Paracetamol brands) and high/moderate-severity drug-class interactions (e.g., *Aspirin + NSAIDs*, *Antiplatelets + Anticoagulants*, *Macrolides + QT-prolonging antiemetics*).
- **CDSCO Schedule H Prescription Compliance**: Automatically detects Schedule H antibiotics, antidiabetics, antihypertensives, and sedatives, displaying upfront prescription reminders prior to counter pickup.
- **Live Clinical & Chemical Reference Modal (`#medInfoModal` & `/salt/<slug>`)**: Enriches every medicine with **NIH RxNorm** (`RxCUI`), **NIH RxClass** (`WHO ATC` therapeutic class), **NCBI PubChem** (`2D chemical structure`, molecular formula & weight), and **U.S. FDA openFDA** (indications, **FAERS** top reported adverse reactions, and ongoing recall checks).

### 3. Pharmacy Portal, OSM Claiming & Admin Compliance
- **Pharmacist Inventory Dashboard (`/dashboard`)**: KPI summary cards, 1-click `+`/`−` inline stock steppers, `11,407`-item catalog autocomplete with auto-filled salt/pack/MRP, batch expiry tracking (expired stock is automatically hidden from public search), CSV bulk import/export, and 15-second live hold polling with instant `MF-XXXX` filtering.
- **1-Click Local Pharmacy Claiming (`/register`)**: Unregistered neighborhood pharmacies discovered on the map via OpenStreetMap Overpass can click **Claim & Stock Real Meds**, pre-filling store name, locality, and GPS coordinates for Drug-License verification.
- **Admin Drug-License Verification Console (`/admin` & `/admin/dashboard`)**: Reviews uploaded state Drug License scans, GST certificates, and storefront photos before promoting stores from `Pending` to `Verified`.

### 4. Server-Side Rendering (SSR), PWA & Performance
- **Crawl-First SSR Architecture**: Server-rendered directory hubs (`/`, `/pharmacies`, `/pharmacy/<id>-<slug>`, `/medicines`, `/salt/<slug>`, `/about`), dynamic `/sitemap.xml`, `/robots.txt`, single-hop `301` canonical URLs, and `Schema.org` JSON-LD (`WebSite`, `Pharmacy`, `Drug`, `FAQPage`, `MedicalWebPage`, `BreadcrumbList`).
- **Fast Mobile Delivery & Installable PWA**: HTTP `gzip` response compression, automatic `.webp` image conversion on upload, zero-CLS layout reservation, `/manifest.json`, and network-first `/sw.js`.

---

## External Public APIs & Open Datasets

| Provider | Endpoint / Source | Role in MEDI-Finder |
| :--- | :--- | :--- |
| **NIH RxNorm** | `rxnav.nlm.nih.gov/REST/...` | Active ingredient (`RxCUI`) normalization & typo spelling recovery |
| **NIH RxClass** | `rxnav.nlm.nih.gov/REST/rxclass/...` | Automatic **WHO ATC** & **FDA EPC** therapeutic classification |
| **NCBI PubChem** | `pubchem.ncbi.nlm.nih.gov/rest/pug/...` | 2D molecular structure diagrams, chemical formulas & molecular weights |
| **openFDA Drug Labels** | `api.fda.gov/drug/label.json` | Clinical indications, administration guidance & storage warnings |
| **openFDA FAERS** | `api.fda.gov/drug/event.json` | Top post-market reported adverse drug reaction chips |
| **openFDA Enforcement** | `api.fda.gov/drug/enforcement.json` | Ongoing formulation & batch recall verification |
| **OSRM** | `router.project-osrm.org` | Turn-by-turn road polyline geometry, distance (`km`) & travel time |
| **OSM Overpass API** | `overpass-api.de/api/interpreter` | Live discovery of nearby local pharmacies within a `4.5 km` radius |
| **Nominatim / Photon / India Post** | `nominatim.openstreetmap.org` · `api.postalpincode.in` | Street-level reverse geocoding & 6-digit Indian PIN code resolution |
| **Open-Meteo** | `api.open-meteo.com` · `air-quality-api.open-meteo.com` | Real-time local temperature, humidity, AQI & medicine storage advisory |
| **Open Medicine Datasets** | `junioralive/Indian-Medicine-Dataset` · `Dev027-ai/GENERIC_SAATHI` | Source of `9,431` Indian branded packs & `1,976` PMBJP Jan Aushadhi generics |

---

## Repository Structure

```text
MEDI-Finder/
├── README.md                            # Project overview, architecture, setup & API reference
├── requirements.txt                     # Python dependencies (Flask, Gunicorn, Psycopg, Pillow, Segno)
├── wsgi.py                              # Root WSGI entrypoint (`python wsgi.py` or `gunicorn wsgi:app`)
├── Procfile                             # Cloud process definition (Render / Railway / Heroku)
├── .env.example                         # Environment configuration template
├── .gitignore                           # Git ignore rules
├── docs/                                # Academic deliverables, university templates & UI design system
│   ├── README.md                        # Index of project documents & design specifications
│   ├── deliverables/                    # Completed project synopsis (.docx) & defense slides (.pptx)
│   │   ├── MEDI_Finder_Project_Synopsis.docx
│   │   └── MEDI_Finder_Presentation.pptx
│   ├── guidelines/                      # Official AIIT Amity University Patna formatting templates
│   │   ├── 1_Title_Page.docx
│   │   ├── 2_Certificate.docx
│   │   ├── 3_Abstract_Table_of_Contents.docx
│   │   ├── 4_Chapters.docx
│   │   └── PPT_Guidelines.pptx
│   └── design-system/                   # Healthcare UI color tokens, typography & component specs
│       ├── MASTER.md
│       ├── tokens.css
│       ├── tokens.json
│       └── pages/dashboard.md
└── MediFinder/                          # Core Modular Flask Application Package
    ├── __init__.py                      # Lazy PEP 562 package export (`from MediFinder import app`)
    ├── app.py                           # Application factory wiring, security middleware, gzip & error handlers
    ├── config.py                        # Paths, security defaults, Schedule H rules, drug interactions & FAQs
    ├── db.py                            # Dual SQLite3 (WAL + atomic write locks) / PostgreSQL 17 engine & migrations
    ├── clinical.py                      # Schedule H inference, interaction checker, IST hours, Haversine & WebP saver
    ├── seo.py                           # Canonical URLs, JSON-LD serializer & TTL-cached SSR platform aggregations
    ├── routes/                          # Domain-separated Flask Blueprints
    │   ├── __init__.py                  # Blueprint registry (`public_bp`, `api_bp`, `portal_bp`, `admin_bp`)
    │   ├── public.py                    # Public SSR pages, dynamic sitemap.xml, robots.txt, PWA & SVG QR generator
    │   ├── api.py                       # REST JSON endpoints (`/api/search`, `/api/reserve`, `/api/substitutes`, etc.)
    │   ├── portal.py                    # Pharmacist auth, inventory CRUD, inline stock stepper, CSV & catalog sync
    │   └── admin.py                     # Drug-license compliance console & store verification actions
    ├── database.db                      # Pre-populated SQLite3 database (11,407 catalog drugs + stores)
    ├── requirements.txt                 # Delegates to root `../requirements.txt` (single source of truth)
    ├── scripts/                         # Data ingestion & cloud migration CLI tools
    │   ├── import_real_catalog.py       # Imports Indian Branded + PMBJP Jan Aushadhi datasets
    │   └── sync_supabase.py             # Migrates/syncs SQLite3 data to Supabase PostgreSQL 17
    ├── static/
    │   ├── css/style.css                # Neumorphic Liquid Glass Healthcare UI (Light & Dark, WCAG AA/AAA)
    │   ├── js/main.js                   # GPS watchPosition, Leaflet+OSRM, Overpass & cached Clinical APIs
    │   ├── icons/                       # Favicon (.ico) & vector PWA icons (.svg)
    │   ├── images/                      # Optimized WebP workflow charts, OG card & review emblem
    │   ├── uploads/                     # Deduplicated WebP pharmacy license & storefront uploads
    │   ├── vendor/leaflet/              # Self-hosted Leaflet 1.9.4 assets
    │   ├── manifest.json                # Installable mobile PWA manifest
    │   ├── sw.js                        # Network-first Service Worker
    │   └── sample_inventory_upload.csv  # Sample CSV template for pharmacist bulk upload
    ├── templates/
    │   ├── index.html                   # SSR Patient Search, Interactive Map, Modals & FAQ
    │   ├── pharmacies.html              # SSR Verified Pharmacies Directory
    │   ├── pharmacy_detail.html         # SSR Store Inventory Page (`Pharmacy` JSON-LD)
    │   ├── medicines.html               # SSR 11,407-Medicine & Jan Aushadhi Catalog Hub
    │   ├── salt_detail.html             # SSR Active Salt Guide, PubChem 2D Diagram & FAERS Profile
    │   ├── verify_hold.html             # SSR Scannable Counter Pickup Receipt (`MF-XXXX`)
    │   ├── about.html                   # SSR Editorial Policy, Author Bio & 71.42% Savings Study
    │   ├── login.html                   # Pharmacy Portal Sign-In
    │   ├── register.html                # Pharmacy Registration & 1-Click OSM Store Claiming
    │   ├── dashboard.html               # Pharmacist Inventory, CSV Sync & Live Hold Queue
    │   ├── admin.html                   # Admin Compliance Sign-In
    │   ├── admin_dashboard.html         # Drug-License Verification & Store Approval Console
    │   ├── _seo_footer.html             # Shared semantic navigation footer
    │   └── 404.html                     # Custom HTTP 404/500 recovery page
    └── tests/
        ├── __init__.py
        └── test_app.py                  # 17 end-to-end unit, concurrency, security, Neumorphic UI & SEO tests
```

---

## Quick Start

### 1. Clone & Install Dependencies

```bash
git clone https://github.com/krsidhantaryan-ux/MEDI-Finder.git
cd MEDI-Finder

python3 -m venv .venv
source .venv/bin/activate        # Windows: .venv\Scripts\activate
pip install -r requirements.txt
```

### 2. Run Locally (Zero-Config Embedded SQLite3)

Out of the box, MEDI-Finder uses `MediFinder/database.db` (pre-loaded with `11,407` real catalog medicines and verified sample stores):

```bash
# Development server from repository root
python wsgi.py

# Or production Gunicorn server
gunicorn --bind 0.0.0.0:5000 --workers 2 wsgi:app
```

Open **`http://localhost:5000`** in your browser:
- **Patient Search & Map**: `http://localhost:5000/`
- **Verified Pharmacies Directory**: `http://localhost:5000/pharmacies`
- **Medicine & Generic Salt Catalog**: `http://localhost:5000/medicines`
- **Pharmacy Portal**: `http://localhost:5000/login` (or register a new store at `/register`)
- **Admin Verification Console**: `http://localhost:5000/admin` (default dev credentials: `admin` / `admin123` — override via `.env`)

### 3. Optional: Connect to Supabase PostgreSQL 17

Copy `.env.example` to `.env` and set `SUPABASE_DB_URL` (or `DATABASE_URL`). `MediFinder/app.py` automatically switches its SQL dialect and connection pool to PostgreSQL:

```bash
cp .env.example .env
# Sync local SQLite3 catalog & stores into Supabase PostgreSQL:
SUPABASE_DB_URL="postgresql://postgres.<PROJECT_REF>:<PASSWORD>@aws-0-ap-northeast-1.pooler.supabase.com:5432/postgres" \
    python MediFinder/scripts/sync_supabase.py
```

---

## Environment Variables

| Variable | Default | Description |
| :--- | :--- | :--- |
| `SECRET_KEY` | *(dev fallback)* | Secret key signing Flask sessions & CSRF tokens |
| `ADMIN_USER` | `admin` | Administrator username for `/admin` Drug-License console |
| `ADMIN_PASS` | `admin123` | Administrator password (hashed at startup via Werkzeug) |
| `SUPABASE_DB_URL` / `DATABASE_URL` | *(unset → SQLite3)* | PostgreSQL connection URI for cloud persistence |
| `MEDIFINDER_DB_PATH` | `MediFinder/database.db` | Custom file path when running on SQLite3 |
| `MAX_ACTIVE_HOLDS_PER_PHONE` | `5` | Anti-spam cap on simultaneous active 2-hour holds per phone |
| `PUBLIC_BASE_URL` | *(auto-detected)* | Canonical domain origin (e.g., `https://medifinder.in`) for SEO & QR passes |
| `GOOGLE_SITE_VERIFICATION` | *(optional)* | Renders `<meta name="google-site-verification">` on public pages |

---

## Running the Automated Test Suite

Run all **16** end-to-end test suites covering inventory search, Haversine distance sorting, 2-hour hold expiration, `MF-XXXX` QR pass verification, prescription matching, clinical drug-interaction checks, CSRF/cross-origin security, PostgreSQL SQL translation, and technical SEO:

```bash
python -m unittest discover -s MediFinder/tests -v
```

---

## Medical Disclaimer

MEDI-Finder provides local pharmacy stock visibility, official MRP comparisons, and reference drug information sourced from public regulatory databases (CDSCO, PMBJP, NIH RxNorm, NCBI PubChem, and U.S. FDA openFDA). It does **not** provide medical diagnosis or treatment advice. Always consult a registered medical practitioner or licensed pharmacist before taking or substituting any medication.
