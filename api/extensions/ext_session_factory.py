from flask import Flask

from extensions.ext_database import db
from libs.session_factory import configure_session_factory


def init_app(app: Flask):
    with app.app_context():
        configure_session_factory(db.engine)
