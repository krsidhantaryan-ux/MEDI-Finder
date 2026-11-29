"""Flask Blueprint registry for MEDI-Finder."""

from MediFinder.routes.admin import admin_bp
from MediFinder.routes.api import api_bp
from MediFinder.routes.portal import portal_bp
from MediFinder.routes.public import public_bp


def register_blueprints(flask_app):
    flask_app.register_blueprint(public_bp)
    flask_app.register_blueprint(api_bp)
    flask_app.register_blueprint(portal_bp)
    flask_app.register_blueprint(admin_bp)
