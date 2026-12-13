from decimal import Decimal

from core.service.token_usage import normalize_usage


def test_normalize_usage_maps_provider_formats_and_keeps_missing_values_null():
    chat_completions = {
        "prompt_tokens": 1200,
        "completion_tokens": 59,
        "prompt_tokens_details": {"cached_tokens": 1024, "cache_write_tokens": 0},
        "completion_tokens_details": {"reasoning_tokens": 55},
        "cost": 0.0000058,
    }
    responses = {
        "input_tokens": 1200,
        "output_tokens": 59,
        "input_tokens_details": {"cached_tokens": 1024},
        "output_tokens_details": {"reasoning_tokens": 55},
        "cost": 0.0000058,
    }
    expected = {
        "input_tokens": 1200,
        "cached_input_tokens": 1024,
        "output_tokens": 59,
        "reasoning_tokens": 55,
        "provider_cost": Decimal("0.0000058"),
    }

    assert normalize_usage(chat_completions, "chat_completions") == expected
    assert normalize_usage(responses, "responses") == expected
    # Decisions report Responses field names without details; unreported values stay NULL instead of 0.
    assert normalize_usage({"input_tokens": 80, "output_tokens": 3, "cost": 0.000001}, "systemone") == {
        "input_tokens": 80,
        "cached_input_tokens": None,
        "output_tokens": 3,
        "reasoning_tokens": None,
        "provider_cost": Decimal("0.000001"),
    }
    assert set(normalize_usage(None, "chat_completions").values()) == {None}
    assert normalize_usage({"prompt_tokens": -1, "completion_tokens": True}, "chat_completions")["input_tokens"] is None
    # Values beyond the Integer and Numeric(18, 10) columns are treated as unreported.
    assert normalize_usage({"input_tokens": 2**31, "output_tokens": 2**31 - 1, "cost": 1e8}, "responses") == {
        "input_tokens": None,
        "cached_input_tokens": None,
        "output_tokens": 2**31 - 1,
        "reasoning_tokens": None,
        "provider_cost": None,
    }
