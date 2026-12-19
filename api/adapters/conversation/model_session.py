"""Isolate framework-scoped model preparation from the caller's SQLAlchemy session."""

from collections.abc import Generator
from contextlib import contextmanager

from flask import current_app

from extensions.ext_database import db


@contextmanager
def isolated_model_session() -> Generator[None]:
    """Give provider lookups, invocation and tracing an independent session lifecycle.

    A provider lookup may commit. Flask SQLAlchemy scopes by app context, so teardown
    of this nested context cannot commit or discard pending work in its caller.
    """
    with current_app.app_context():
        yield


def release_model_session() -> None:
    """Detach prepared data and clear a failed transaction before the next provider or trace operation."""
    db.session.remove()
