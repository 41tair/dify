"""Run each trusted index operation with a single provider client and a single search budget."""

from contextlib import nullcontext

from configs import dify_config
from services.knowledge_fs.index_contracts import (
    IndexPendingError,
    IndexQuotaExceededError,
    IndexQuotaUnavailableError,
    IndexUnavailableError,
    TextIndexPendingError,
    TextPayload,
    TextResult,
    VectorCollectionPendingError,
    VectorRequest,
    VectorResult,
)
from services.knowledge_fs.search_deadline import SearchDeadline
from services.knowledge_fs.text_search_deadline import TextSearchDeadline
from services.knowledge_fs.text_store import configured_text_client, execute_text_request
from services.knowledge_fs.text_store_diagnostics import text_backend_diagnostics, text_backend_stage
from services.knowledge_fs.vector_store import admit_vector_request, configured_vector_client, execute_vector_request
from services.tidb_binding_service import TidbBindingPendingError
from services.vector_space_admission_service import VectorSpaceAdmissionError, VectorSpaceAdmissionUnavailableError


def run_text(payload: TextPayload, request_id: str, deadline_ms: int | None) -> TextResult:
    """Run a validated operation with bounded diagnostics and no provider details in public errors.

    Only upserts may provision. Searches share a deadline through client cleanup,
    using the server budget if the caller did not provide a shorter deadline.
    """
    with text_backend_diagnostics(request_id, payload, dify_config.VECTOR_STORE or "unconfigured") as diagnostics:
        try:
            with text_backend_stage("deadline"):
                deadline = TextSearchDeadline.from_epoch_ms(deadline_ms) if payload.operation == "search" else None
            with deadline.enforce() if deadline else nullcontext():
                with (
                    text_backend_stage("configure"),
                    configured_text_client(
                        payload.scope.tenant_id,
                        allow_create=payload.operation == "upsert",
                        **({"deadline": deadline} if deadline else {}),
                    ) as client,
                ):
                    return execute_text_request(client, payload, deadline)
        except (TidbBindingPendingError, TextIndexPendingError) as error:
            diagnostics.log_failure(error, outcome="pending")
            raise IndexPendingError from None
        except Exception as error:
            diagnostics.log_failure(error, outcome="failed")
            raise IndexUnavailableError from None


def run_vector(payload: VectorRequest, deadline_ms: int | None) -> VectorResult:
    """Admit a validated batch once before allocation, returning only complete authorized windows.

    An absent search deadline selects the server budget. Reads never provision.
    """
    try:
        admit_vector_request(payload)
        deadline = SearchDeadline.from_epoch_ms(deadline_ms) if payload.operation == "search" else None
        with deadline.enforce() if deadline else nullcontext():
            with configured_vector_client(
                payload.scope.tenant_id, allow_create=payload.operation == "upsert"
            ) as client:
                return execute_vector_request(client, payload, check_admission=False, deadline=deadline)
    except (TidbBindingPendingError, VectorCollectionPendingError):
        raise IndexPendingError from None
    except VectorSpaceAdmissionUnavailableError as error:
        raise IndexQuotaUnavailableError(str(error)) from None
    except VectorSpaceAdmissionError as error:
        raise IndexQuotaExceededError(str(error)) from None
    except Exception:
        raise IndexUnavailableError from None
