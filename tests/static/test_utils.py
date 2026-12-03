"""Tests for static analysis utilities."""

import pytest

from fasteranything.static.utils import (
    compute_evidence_id, calculate_coverage, CoverageDimension,
    utf8_offset_to_position, position_to_utf8_offset, Position,
)


class TestUtf8PositionConversion:
    """Test UTF-8 byte offset <-> (line, column) conversion."""

    def test_simple_ascii(self):
        """Test ASCII text position conversion."""
        source = "line1\nline2\nline3"

        # First character of line 1
        assert utf8_offset_to_position(source, 0) == Position(1, 1)

        # Character 'e' (index 4) in "line1"
        assert utf8_offset_to_position(source, 4) == Position(1, 5)

        # Newline after line 1
        assert utf8_offset_to_position(source, 5) == Position(1, 6)

        # First char of line 2
        assert utf8_offset_to_position(source, 6) == Position(2, 1)

    def test_korean_text(self):
        """Test Korean (multi-byte UTF-8) text position conversion."""
        source = "가나다\n라마바"

        # First character (가, 3 bytes in UTF-8)
        assert utf8_offset_to_position(source, 0) == Position(1, 1)

        # Second character (나)
        assert utf8_offset_to_position(source, 3) == Position(1, 2)

        # Third character (다)
        assert utf8_offset_to_position(source, 6) == Position(1, 3)

        # Newline
        assert utf8_offset_to_position(source, 9) == Position(1, 4)

        # First char of line 2 (라)
        assert utf8_offset_to_position(source, 10) == Position(2, 1)

    def test_mixed_text(self):
        """Test mixed ASCII and Korean."""
        source = "hello 가나\nworld 다라"

        # First ASCII char
        assert utf8_offset_to_position(source, 0) == Position(1, 1)

        # 'o' (index 4)
        assert utf8_offset_to_position(source, 4) == Position(1, 5)

        # Space (index 5)
        assert utf8_offset_to_position(source, 5) == Position(1, 6)

        # First Korean char (가, starts at byte 6)
        assert utf8_offset_to_position(source, 6) == Position(1, 7)

    def test_roundtrip_conversion(self):
        """Test that conversion is reversible (ASCII)."""
        # Test ASCII roundtrip
        source = "line1\nline2\nline3"

        # Test multiple positions in ASCII
        for offset in [0, 1, 5, 6, 12]:
            if offset <= len(source.encode("utf-8")):
                pos = utf8_offset_to_position(source, offset)
                recovered_offset = position_to_utf8_offset(source, pos.line, pos.column)
                assert recovered_offset == offset, f"Roundtrip failed for offset {offset}"

    def test_error_cases(self):
        """Test error handling."""
        source = "hello"

        # Negative offset
        with pytest.raises(IndexError):
            utf8_offset_to_position(source, -1)

        # Offset exceeds source
        with pytest.raises(IndexError):
            utf8_offset_to_position(source, 100)

        # Invalid position (0-indexed instead of 1-indexed)
        with pytest.raises(IndexError):
            position_to_utf8_offset(source, 0, 1)

        # Position exceeds line
        with pytest.raises(IndexError):
            position_to_utf8_offset(source, 1, 100)


class TestEvidenceId:
    """Test evidence ID generation."""

    def test_deterministic_generation(self):
        """Test that same inputs produce same ID."""
        id1 = compute_evidence_id(
            snapshot_hash="abc123",
            wrapper_hash="def456",
            contract_hash="ghi789",
            rule_version="1.0",
            relative_path="src/main.rs",
            location="main.rs:12:5",
            normalized_fact="truncated_division",
        )

        id2 = compute_evidence_id(
            snapshot_hash="abc123",
            wrapper_hash="def456",
            contract_hash="ghi789",
            rule_version="1.0",
            relative_path="src/main.rs",
            location="main.rs:12:5",
            normalized_fact="truncated_division",
        )

        assert id1 == id2
        assert len(id1) == 64  # SHA256 hex string length

    def test_different_inputs_different_id(self):
        """Test that different inputs produce different IDs."""
        base_id = compute_evidence_id(
            snapshot_hash="abc123",
            wrapper_hash="def456",
            contract_hash="ghi789",
            rule_version="1.0",
            relative_path="src/main.rs",
            location="main.rs:12:5",
            normalized_fact="truncated_division",
        )

        # Change rule version
        different_id = compute_evidence_id(
            snapshot_hash="abc123",
            wrapper_hash="def456",
            contract_hash="ghi789",
            rule_version="2.0",  # Different
            relative_path="src/main.rs",
            location="main.rs:12:5",
            normalized_fact="truncated_division",
        )

        assert base_id != different_id

    def test_independent_of_request_id(self):
        """Test that evidence_id is independent of request_id."""
        # Same fact, different request contexts -> same evidence_id
        id1 = compute_evidence_id(
            snapshot_hash="snap1",
            wrapper_hash="wrap1",
            contract_hash="cont1",
            rule_version="1.0",
            relative_path="src/main.rs",
            location="main.rs:10:1",
            normalized_fact="floor_div_error",
        )

        # (Imagine this was run with different request_id)
        id2 = compute_evidence_id(
            snapshot_hash="snap1",
            wrapper_hash="wrap1",
            contract_hash="cont1",
            rule_version="1.0",
            relative_path="src/main.rs",
            location="main.rs:10:1",
            normalized_fact="floor_div_error",
        )

        assert id1 == id2


class TestCoverageCalculation:
    """Test coverage metrics calculation."""

    def test_full_coverage_all_match(self):
        """Test full coverage when all dimensions match."""
        dimensions = [
            CoverageDimension("signature", "match"),
            CoverageDimension("return_type", "match"),
            CoverageDimension("exceptions", "match"),
            CoverageDimension("semantics", "match"),
            CoverageDimension("side_effects", "match"),
        ]

        result = calculate_coverage(dimensions)

        assert result["coverage"] == "5/5"
        assert result["similarity"] == 1.0
        assert result["matched"] == 5
        assert result["total"] == 5

    def test_partial_coverage(self):
        """Test partial coverage."""
        dimensions = [
            CoverageDimension("signature", "match"),
            CoverageDimension("return_type", "match"),
            CoverageDimension("exceptions", "difference"),
            CoverageDimension("semantics", "not_applicable"),
            CoverageDimension("side_effects", "not_applicable"),
        ]

        result = calculate_coverage(dimensions)

        assert result["coverage"] == "2/3"
        assert result["matched"] == 2
        assert result["total"] == 3
        assert result["similarity"] == 2/3

    def test_coverage_with_unknown(self):
        """Test that unknown dimensions result in null similarity."""
        dimensions = [
            CoverageDimension("signature", "match"),
            CoverageDimension("return_type", "match"),
            CoverageDimension("exceptions", "unknown"),
            CoverageDimension("semantics", "match"),
            CoverageDimension("side_effects", "not_applicable"),
        ]

        result = calculate_coverage(dimensions)

        assert result["coverage"] == "3/4"
        assert result["matched"] == 3
        assert result["total"] == 4
        assert result["similarity"] is None  # Partial analysis due to unknown

    def test_empty_coverage(self):
        """Test empty coverage."""
        dimensions = [
            CoverageDimension("signature", "not_applicable"),
            CoverageDimension("return_type", "not_applicable"),
        ]

        result = calculate_coverage(dimensions)

        assert result["coverage"] == "0/0"
        assert result["similarity"] is None
        assert result["total"] == 0
