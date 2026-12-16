"""Unit tests for the generic Pre-Approval Accuracy Gate."""
from app.services.accuracy_gate import (
    _sane_duration_months,
    _valid_ielts_num,
    _value_in_text,
    exception_key,
)


def test_sanity_duration_rules_per_level():
    assert _sane_duration_months(3, "Year", "Computer Science BSc", "Bachelor's")[0] is True
    assert _sane_duration_months(18, "Month", "Education MA", "Master's")[0] is True
    assert _sane_duration_months(11, "Year", "Primary Education BA", "Bachelor's")[0] is False
    assert _sane_duration_months(12, "Month", "Computer Science BSc", "Bachelor's")[0] is False
    assert _sane_duration_months(12, "Month", "Business Top-up BA", "Bachelor's")[0] is True


def test_valid_ielts_num_and_value_grounding():
    assert _valid_ielts_num(6.5) is True
    assert _valid_ielts_num(5.5) is True
    assert _valid_ielts_num(3.5) is False
    assert _valid_ielts_num(6.3) is False
    assert _value_in_text("international_fee", 18900.0, "The fee is £18,900 per year.") is True
    assert _value_in_text("international_fee", 18900.0, "The fee is £14,000 per year.") is False
    assert _value_in_text("ielts_overall", 6.5, "IELTS level 6.5 or equivalent") is True
    assert _value_in_text("study_mode", "On Campus", "All modules must be attended in person.") is True


def test_exception_key_is_stable():
    k1 = exception_key("no_false_tbc", 61388, "ielts_overall", "published")
    k2 = exception_key("no_false_tbc", 61388, "ielts_overall", "published")
    assert k1 == k2 and len(k1) == 16
