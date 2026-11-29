"""Centralized configuration, security defaults, and clinical reference constants for MEDI-Finder."""

import os
from datetime import timedelta, timezone
from werkzeug.security import generate_password_hash

PACKAGE_DIR = os.path.dirname(os.path.abspath(__file__))
UPLOAD_FOLDER = os.path.join(PACKAGE_DIR, "static", "uploads")
DEFAULT_DB_PATH = os.environ.get("MEDIFINDER_DB_PATH") or os.path.join(PACKAGE_DIR, "database.db")

ASSET_VERSION = "20261128-neu-glass"

ALLOWED_EXTENSIONS = frozenset({"png", "jpg", "jpeg", "webp", "gif", "pdf"})

ADMIN_USERNAME = os.environ.get("ADMIN_USER") or os.environ.get("MEDIFINDER_ADMIN_USERNAME") or "admin"
ADMIN_PASSWORD_HASH = generate_password_hash(
    os.environ.get("ADMIN_PASS") or os.environ.get("MEDIFINDER_ADMIN_PASSWORD") or "admin123"
)

IST_OFFSET = timezone(timedelta(hours=5, minutes=30))

SINGLE_HOP_TRAILING_SLASH_PATHS = frozenset({
    "/pharmacies",
    "/medicines",
    "/about",
    "/login",
    "/register",
    "/admin",
})

COMPRESSIBLE_MIMETYPES = frozenset({
    "text/html",
    "text/css",
    "text/plain",
    "text/javascript",
    "application/javascript",
    "application/json",
    "application/xml",
    "text/xml",
    "image/svg+xml",
    "application/manifest+json",
})

SCHEDULE_H_SALT_KEYWORDS = frozenset({
    "azithromycin",
    "amoxicillin",
    "clavulanic",
    "ciprofloxacin",
    "ofloxacin",
    "cefixime",
    "cefuroxime",
    "cephalexin",
    "doxycycline",
    "metronidazole",
    "linezolid",
    "gliclazide",
    "metformin",
    "glimepiride",
    "sitagliptin",
    "vildagliptin",
    "dapagliflozin",
    "empagliflozin",
    "insulin",
    "amlodipine",
    "telmisartan",
    "losartan",
    "olmesartan",
    "atenolol",
    "metoprolol",
    "bisoprolol",
    "atorvastatin",
    "rosuvastatin",
    "clopidogrel",
    "warfarin",
    "apixaban",
    "rivaroxaban",
    "alprazolam",
    "clonazepam",
    "lorazepam",
    "zolpidem",
    "escitalopram",
    "sertraline",
    "prednisolone",
    "methylprednisolone",
    "dexamethasone",
    "montelukast",
    "levocetirizine",
    "pantoprazole",
    "rabeprazole",
    "esomeprazole",
    "ondansetron",
    "thyroxine",
    "levothyroxine",
    "tramadol",
})

SALT_SYNONYMS = {
    "acetaminophen": "paracetamol",
    "pcm": "paracetamol",
    "acetylsalicylic acid": "aspirin",
    "asa": "aspirin",
    "amoxycillin": "amoxicillin",
    "clavulanate": "clavulanic acid",
    "potassium clavulanate": "clavulanic acid",
}

INTERACTION_RULES = (
    (
        frozenset({"aspirin"}),
        frozenset({"ibuprofen", "diclofenac", "naproxen", "aceclofenac", "ketorolac", "mefenamic acid"}),
        "High",
        "Combining Aspirin with an NSAID painkiller increases stomach bleeding risk and can reduce Aspirin's heart-protective effect.",
    ),
    (
        frozenset({"aspirin", "clopidogrel"}),
        frozenset({"warfarin", "apixaban", "rivaroxaban", "dabigatran"}),
        "High",
        "Combining antiplatelets (Aspirin/Clopidogrel) with anticoagulants significantly elevates bleeding risk. Confirm with your physician.",
    ),
    (
        frozenset({"ibuprofen", "diclofenac", "naproxen", "aceclofenac"}),
        frozenset({"ibuprofen", "diclofenac", "naproxen", "aceclofenac", "ketorolac"}),
        "High",
        "Taking two NSAID anti-inflammatory painkillers together increases gastric ulcer and kidney injury risk without extra pain relief.",
    ),
    (
        frozenset({"azithromycin", "ciprofloxacin", "ofloxacin"}),
        frozenset({"ondansetron", "domperidone"}),
        "Moderate",
        "Macrolide/fluoroquinolone antibiotics combined with Ondansetron or Domperidone may prolong heart QT rhythm in susceptible patients.",
    ),
    (
        frozenset({"gliclazide", "glimepiride", "metformin"}),
        frozenset({"ciprofloxacin", "ofloxacin", "levofloxacin"}),
        "Moderate",
        "Fluoroquinolone antibiotics taken alongside diabetes medicines can cause sudden blood-sugar swings (hypoglycemia or hyperglycemia).",
    ),
    (
        frozenset({"cetirizine", "levocetirizine", "chlorpheniramine"}),
        frozenset({"alprazolam", "clonazepam", "zolpidem", "tramadol"}),
        "Moderate",
        "Combining antihistamines with sedatives or opioid analgesics increases drowsiness and slows alertness. Avoid driving.",
    ),
    (
        frozenset({"pantoprazole", "omeprazole", "rabeprazole", "esomeprazole"}),
        frozenset({"cefixime", "cefuroxime", "iron", "ferrous ascorbate", "ketoconazole"}),
        "Low",
        "Acid-suppressing PPIs (e.g. Pantoprazole) can alter stomach-acid absorption of certain oral iron supplements and antifungals.",
    ),
)

HOME_FAQS = [
    {
        "question": "How does a 2-hour pharmacy stock hold work on MEDI-Finder?",
        "answer": "Select an in-stock medicine at a Drug-License verified pharmacy, enter your 10-digit mobile number, and choose a quantity. MEDI-Finder locks those units against live store stock for 120 minutes and issues a 4-digit pickup code (MF-XXXX). Show the code at the pharmacy counter and pay the store directly at pickup.",
    },
    {
        "question": "Are PMBJP Jan Aushadhi generic substitutes chemically identical to branded medicines?",
        "answer": "Yes. Generic formulations distributed under the Pradhan Mantri Bhartiya Janaushadhi Pariyojana (PMBJP) contain the exact same active pharmaceutical salt and strength tested in NABL-accredited laboratories. Across MEDI-Finder's 11,407-item catalog, PMBJP generics average Rs. 122.16 per pack compared to Rs. 427.45 for branded equivalents (71.42% lower average MRP).",
    },
    {
        "question": "Do I need a doctor's prescription to pick up Schedule H medicines?",
        "answer": "Yes. Under India's Drugs and Cosmetics Rules (CDSCO), antibiotics, antidiabetics, antihypertensives, and other Schedule H medications require a valid prescription from a registered medical practitioner. MEDI-Finder flags Schedule H medicines upfront so you bring your prescription to the licensed pharmacist at counter pickup.",
    },
    {
        "question": "How does MEDI-Finder calculate pharmacy distance and travel time?",
        "answer": "Initial search results sort nearby pharmacies using Haversine coordinates from your GPS pin or typed PIN/street, and clicking Directions draws the turn-by-turn road route and estimated drive time via Open Source Routing Machine (OSRM) on the interactive map.",
    },
    {
        "question": "Can I match an entire multi-medicine prescription to one nearby store?",
        "answer": "Yes. Open the 1-Stop Prescription Matcher, add up to 15 medicines or active salts, and MEDI-Finder ranks verified local stores by how many items they have in stock right now, total estimated Rs. bill, and distance, while checking for duplicate salts or clinically significant drug interactions.",
    },
    {
        "question": "How are local pharmacies verified before their stock appears publicly?",
        "answer": "Every pharmacy submits its state Drug License number, license document scan, and store-front photograph during registration. Stores remain in Pending status and are hidden from public search until an administrator verifies their Drug License credentials.",
    },
]

COMMON_CLINICAL_SALTS = {
    "paracetamol": {
        "display_name": "Paracetamol (Acetaminophen)",
        "therapeutic_class": "Analgesic & Antipyretic",
        "rx_required": False,
        "summary": "Used to relieve mild-to-moderate fever, headache, toothache, and musculoskeletal pain. Standard adult tablet strengths in India include 500 mg and 650 mg.",
        "safety_note": "Avoid combining multiple fever or cold combinations containing Paracetamol/PCM; adult daily intake should not exceed 4,000 mg in 24 hours without physician supervision.",
    },
    "aspirin": {
        "display_name": "Aspirin (Acetylsalicylic Acid)",
        "therapeutic_class": "Antiplatelet & Salicylate Analgesic",
        "rx_required": False,
        "summary": "Low-dose enteric-coated tablets (75 mg / 150 mg) are prescribed for cardiovascular antiplatelet protection; higher strengths relieve acute inflammation and pain.",
        "safety_note": "Combining Aspirin with NSAID painkillers (such as Ibuprofen or Diclofenac) or anticoagulants elevates gastrointestinal bleeding risk.",
    },
    "azithromycin": {
        "display_name": "Azithromycin",
        "therapeutic_class": "Macrolide Antibiotic (Schedule H)",
        "rx_required": True,
        "summary": "Broad-spectrum macrolide antibiotic (commonly 250 mg or 500 mg) indicated for bacterial respiratory, ear, throat, and skin infections.",
        "safety_note": "Schedule H prescription antibiotic. Complete the full prescribed course even if symptoms improve early; ineffective against viral colds or flu.",
    },
    "metformin": {
        "display_name": "Metformin Hydrochloride",
        "therapeutic_class": "Biguanide Antidiabetic (Schedule H)",
        "rx_required": True,
        "summary": "First-line oral blood-glucose-lowering therapy for Type 2 diabetes mellitus, available in immediate-release and sustained-release (SR) 500 mg / 1000 mg tablets.",
        "safety_note": "Schedule H prescription medicine. Typically taken with meals to minimize gastrointestinal discomfort.",
    },
    "amoxicillin": {
        "display_name": "Amoxicillin",
        "therapeutic_class": "Penicillin-Class Antibiotic (Schedule H)",
        "rx_required": True,
        "summary": "Beta-lactam antibacterial agent used alone or combined with Clavulanic Acid for bacterial ENT, dental, urinary, and lower respiratory infections.",
        "safety_note": "Contraindicated in patients with known penicillin or cephalosporin hypersensitivity. Valid doctor's prescription required at pickup.",
    },
    "pantoprazole": {
        "display_name": "Pantoprazole",
        "therapeutic_class": "Proton Pump Inhibitor (Schedule H)",
        "rx_required": True,
        "summary": "Gastric acid suppressant (40 mg enteric-coated tablet or capsule) prescribed for gastroesophageal reflux disease (GERD), peptic ulcers, and NSAID gastroprotection.",
        "safety_note": "Swallow enteric-coated tablets whole 30 minutes before breakfast unless directed otherwise by your physician.",
    },
    "atorvastatin": {
        "display_name": "Atorvastatin",
        "therapeutic_class": "HMG-CoA Reductase Inhibitor / Statin (Schedule H)",
        "rx_required": True,
        "summary": "Lipid-lowering statin (10 mg, 20 mg, 40 mg) prescribed to lower LDL cholesterol, triglycerides, and long-term cardiovascular risk.",
        "safety_note": "Report unexplained persistent muscle pain or weakness to your physician. Requires a valid prescription.",
    },
    "cetirizine": {
        "display_name": "Cetirizine Hydrochloride",
        "therapeutic_class": "Second-Generation Antihistamine",
        "rx_required": False,
        "summary": "Antihistamine (10 mg tablet or 5 mg/5 ml syrup) used for seasonal allergic rhinitis, sneezing, watery eyes, and urticaria (hives).",
        "safety_note": "May cause mild drowsiness in sensitive individuals; avoid combining with sedatives or alcohol before driving.",
    },
    "amlodipine": {
        "display_name": "Amlodipine Besylate",
        "therapeutic_class": "Calcium Channel Blocker Antihypertensive (Schedule H)",
        "rx_required": True,
        "summary": "Once-daily antihypertensive and antianginal tablet (2.5 mg, 5 mg, 10 mg) used to manage high blood pressure and chronic stable angina.",
        "safety_note": "Do not stop blood-pressure medication abruptly without consulting your prescribing physician.",
    },
    "ibuprofen": {
        "display_name": "Ibuprofen",
        "therapeutic_class": "Non-Steroidal Anti-Inflammatory Drug (NSAID)",
        "rx_required": False,
        "summary": "Anti-inflammatory analgesic (200 mg / 400 mg) used for dental pain, dysmenorrhea, fever, and joint inflammation.",
        "safety_note": "Take with food or milk to protect the stomach lining; avoid combining with other NSAIDs or low-dose Aspirin.",
    },
}
