from http import HTTPStatus
from uuid import UUID

from flask_restx import Resource
from pydantic import BaseModel, Field, field_validator

from controllers.common.rbac import PlainApp, RBACCheck
from controllers.common.schema import query_params_from_model, register_response_schema_models, register_schema_models
from controllers.console import console_ns
from controllers.console.app.error import AppNotFoundError
from controllers.console.app.statistic import read_statistic
from controllers.console.flask_admission import console_account_admission
from controllers.console.wraps import (
    RBACPermission,
    model_validate,
)
from fields.base import ResponseModel
from libs.external_api import error_responses
from libs.helper import dump_response
from machinery.context import RequestContext
from services.app_statistic_query import Statistic


class WorkflowStatisticQuery(BaseModel):
    start: str | None = Field(default=None, description="Start date and time (YYYY-MM-DD HH:MM)")
    end: str | None = Field(default=None, description="End date and time (YYYY-MM-DD HH:MM)")

    @field_validator("start", "end", mode="before")
    @classmethod
    def blank_to_none(cls, value: str | None) -> str | None:
        if value == "":
            return None
        return value


class WorkflowDailyRunsStatisticItem(ResponseModel):
    date: str
    runs: int


class WorkflowDailyRunsStatisticResponse(ResponseModel):
    data: list[WorkflowDailyRunsStatisticItem]


class WorkflowDailyTerminalsStatisticItem(ResponseModel):
    date: str
    terminal_count: int


class WorkflowDailyTerminalsStatisticResponse(ResponseModel):
    data: list[WorkflowDailyTerminalsStatisticItem]


class WorkflowDailyTokenCostStatisticItem(ResponseModel):
    date: str
    token_count: int


class WorkflowDailyTokenCostStatisticResponse(ResponseModel):
    data: list[WorkflowDailyTokenCostStatisticItem]


class WorkflowAverageAppInteractionStatisticItem(ResponseModel):
    date: str
    interactions: float


class WorkflowAverageAppInteractionStatisticResponse(ResponseModel):
    data: list[WorkflowAverageAppInteractionStatisticItem]


register_schema_models(console_ns, WorkflowStatisticQuery)
register_response_schema_models(
    console_ns,
    WorkflowDailyRunsStatisticResponse,
    WorkflowDailyTerminalsStatisticResponse,
    WorkflowDailyTokenCostStatisticResponse,
    WorkflowAverageAppInteractionStatisticResponse,
)


@console_ns.route("/apps/<uuid:app_id>/workflow/statistics/daily-conversations")
class WorkflowDailyRunsStatistic(Resource):
    @console_ns.doc("get_workflow_daily_runs_statistic")
    @console_ns.doc(description="Get workflow daily runs statistics")
    @console_ns.doc(params={"app_id": "Application ID"})
    @console_ns.doc(params=query_params_from_model(WorkflowStatisticQuery))
    @console_ns.response(
        HTTPStatus.OK,
        "Daily runs statistics retrieved successfully",
        console_ns.models[WorkflowDailyRunsStatisticResponse.__name__],
    )
    @error_responses(AppNotFoundError)
    @console_account_admission(
        rbac_checks=[RBACCheck(RBACPermission.APP_MONITOR, PlainApp())],
    )
    @model_validate(WorkflowStatisticQuery)
    def get(self, req_data: WorkflowStatisticQuery, request_context: RequestContext, app_id: UUID) -> dict[str, object]:
        response_data = read_statistic(
            request_context, app_id, Statistic.WORKFLOW_DAILY_RUNS, req_data.start, req_data.end
        )

        return dump_response(WorkflowDailyRunsStatisticResponse, {"data": response_data})


@console_ns.route("/apps/<uuid:app_id>/workflow/statistics/daily-terminals")
class WorkflowDailyTerminalsStatistic(Resource):
    @console_ns.doc("get_workflow_daily_terminals_statistic")
    @console_ns.doc(description="Get workflow daily terminals statistics")
    @console_ns.doc(params={"app_id": "Application ID"})
    @console_ns.doc(params=query_params_from_model(WorkflowStatisticQuery))
    @console_ns.response(
        HTTPStatus.OK,
        "Daily terminals statistics retrieved successfully",
        console_ns.models[WorkflowDailyTerminalsStatisticResponse.__name__],
    )
    @error_responses(AppNotFoundError)
    @console_account_admission(
        rbac_checks=[RBACCheck(RBACPermission.APP_MONITOR, PlainApp())],
    )
    @model_validate(WorkflowStatisticQuery)
    def get(self, req_data: WorkflowStatisticQuery, request_context: RequestContext, app_id: UUID) -> dict[str, object]:
        response_data = read_statistic(
            request_context, app_id, Statistic.WORKFLOW_DAILY_TERMINALS, req_data.start, req_data.end
        )

        return dump_response(WorkflowDailyTerminalsStatisticResponse, {"data": response_data})


@console_ns.route("/apps/<uuid:app_id>/workflow/statistics/token-costs")
class WorkflowDailyTokenCostStatistic(Resource):
    @console_ns.doc("get_workflow_daily_token_cost_statistic")
    @console_ns.doc(description="Get workflow daily token cost statistics")
    @console_ns.doc(params={"app_id": "Application ID"})
    @console_ns.doc(params=query_params_from_model(WorkflowStatisticQuery))
    @console_ns.response(
        HTTPStatus.OK,
        "Daily token cost statistics retrieved successfully",
        console_ns.models[WorkflowDailyTokenCostStatisticResponse.__name__],
    )
    @error_responses(AppNotFoundError)
    @console_account_admission(
        rbac_checks=[RBACCheck(RBACPermission.APP_MONITOR, PlainApp())],
    )
    @model_validate(WorkflowStatisticQuery)
    def get(self, req_data: WorkflowStatisticQuery, request_context: RequestContext, app_id: UUID) -> dict[str, object]:
        response_data = read_statistic(
            request_context, app_id, Statistic.WORKFLOW_DAILY_TOKEN_COSTS, req_data.start, req_data.end
        )

        return dump_response(WorkflowDailyTokenCostStatisticResponse, {"data": response_data})


@console_ns.route("/apps/<uuid:app_id>/workflow/statistics/average-app-interactions")
class WorkflowAverageAppInteractionStatistic(Resource):
    @console_ns.doc("get_workflow_average_app_interaction_statistic")
    @console_ns.doc(description="Get workflow average app interaction statistics")
    @console_ns.doc(params={"app_id": "Application ID"})
    @console_ns.doc(params=query_params_from_model(WorkflowStatisticQuery))
    @console_ns.response(
        HTTPStatus.OK,
        "Average app interaction statistics retrieved successfully",
        console_ns.models[WorkflowAverageAppInteractionStatisticResponse.__name__],
    )
    @error_responses(AppNotFoundError)
    @console_account_admission(
        rbac_checks=[RBACCheck(RBACPermission.APP_MONITOR, PlainApp())],
    )
    @model_validate(WorkflowStatisticQuery)
    def get(self, req_data: WorkflowStatisticQuery, request_context: RequestContext, app_id: UUID) -> dict[str, object]:
        response_data = read_statistic(
            request_context, app_id, Statistic.WORKFLOW_AVERAGE_APP_INTERACTIONS, req_data.start, req_data.end
        )

        return dump_response(WorkflowAverageAppInteractionStatisticResponse, {"data": response_data})
