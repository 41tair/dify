"""Short-lived dispatch transactions shared by app generation runtimes."""

import logging
from collections.abc import Callable, Mapping

from sqlalchemy.orm import Session, sessionmaker

from runtime_contracts.generation import GenerationResponse

logger = logging.getLogger(__name__)


def run_generation(
    sessions: sessionmaker[Session], generate: Callable[[Session], GenerationResponse]
) -> GenerationResponse:
    """Commit a prepared response before returning it. Close a live stream if commit or session exit fails."""

    # Legacy generators still own their internal database and external I/O.
    response: GenerationResponse | None = None
    try:
        with sessions(expire_on_commit=False) as session:
            generated_response = generate(session)
            response = generated_response
            session.commit()
    except BaseException:
        if response is not None and not isinstance(response, Mapping):
            try:
                response.close()
            except BaseException:
                logger.exception("Failed to close the generation response after an error")
        raise

    return generated_response
