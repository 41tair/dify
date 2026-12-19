from libs.name_generator import generate_incremental_name


def test_generate_incremental_name_uses_next_highest_suffix() -> None:
    names = ["API KEY 1", "API KEY 3", "API KEY 2", "other", "", "API KEY x"]

    assert generate_incremental_name(names, "API KEY") == "API KEY 4"


def test_generate_incremental_name_returns_default_when_no_matches() -> None:
    assert generate_incremental_name(["custom", "  ", ""], "AUTH") == "AUTH 1"


def test_incremental_names_preserve_literal_patterns_and_intentional_leading_space() -> None:
    assert generate_incremental_name(["a+b 4", "aab 9"], "a+b") == "a+b 5"
    assert generate_incremental_name([" name 3 ", "name 8"], " name") == " name 4"
