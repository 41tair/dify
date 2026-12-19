from controllers.openapi._audit import personal_audit_targets


def test_personal_audit_targets_exclude_unreviewed_fields_even_with_uuid_values() -> None:
    value = "00000000-0000-4000-8000-000000000001"
    assert personal_audit_targets(
        {
            "app_id": value,
            "workspace_id": value,
            "run_id": value,
            "future_secret_id": value,
            "form_token": value,
            "secret": value,
            "task_id": "not-a-uuid",
            "import_id": None,
        }
    ) == {"app_id": value, "workspace_id": value, "run_id": value}
