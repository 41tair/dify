import pytest

from adapters.evaluation.evaluation_manager import EvaluationFrameworkConfigMap, EvaluationManager
from adapters.evaluation.frameworks.deepeval.deepeval_evaluator import DeepEvalEvaluator
from adapters.evaluation.frameworks.ragas.ragas_evaluator import RagasEvaluator
from domain.evaluation.config_entity import EvaluationFrameworkEnum
from domain.evaluation.evaluation_entity import EvaluationCategory


def test_framework_selection_ignores_legacy_environment_variable(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("EVALUATION_FRAMEWORK", "none")

    assert isinstance(EvaluationManager.get_evaluation_instance(EvaluationFrameworkEnum.RAGAS), RagasEvaluator)
    assert isinstance(EvaluationManager.get_evaluation_instance(EvaluationFrameworkEnum.DEEPEVAL), DeepEvalEvaluator)
    assert isinstance(EvaluationManager.get_evaluation_instance(), RagasEvaluator)


def test_disabled_framework_has_no_evaluator_or_metrics() -> None:
    assert EvaluationManager.get_evaluation_instance(EvaluationFrameworkEnum.NONE) is None
    assert EvaluationManager.get_supported_metrics(EvaluationCategory.LLM, EvaluationFrameworkEnum.NONE) == []
    with pytest.raises(ValueError, match="Unknown evaluation framework"):
        EvaluationFrameworkConfigMap()[EvaluationFrameworkEnum.NONE]
