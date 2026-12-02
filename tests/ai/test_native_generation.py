import pytest

from fasteranything.ai import CandidateRequest, FixtureModelProvider


@pytest.mark.parametrize(("language", "expected"), [("Go", "range xs"), ("C++", "xs")])
def test_fixture_sources_match_requested_language_and_remain_synthetic(language, expected):
    request = CandidateRequest("sum_half_floor", "def sum_half_floor(xs): ...", "candidate(xs)",
                               language=language)
    candidate = FixtureModelProvider().generate(request)
    assert expected in candidate.body and candidate.fixture and candidate.tokens_used == 0
