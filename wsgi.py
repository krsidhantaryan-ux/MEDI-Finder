"""Root WSGI entrypoint for running MEDI-Finder from the repository root.

Examples:
    python wsgi.py
    gunicorn --bind 0.0.0.0:5000 --workers 2 wsgi:app
"""

import os

from MediFinder.app import app

if __name__ == "__main__":
    debug_enabled = os.environ.get("FLASK_DEBUG", "0").lower() in ("1", "true", "yes")
    app.run(host="0.0.0.0", port=int(os.environ.get("PORT", 5000)), debug=debug_enabled)
