"""Utilities for static analysis: position conversion, evidence ID, coverage calculation."""

import hashlib
from typing import NamedTuple


class Position(NamedTuple):
    """Code position (1-indexed)."""
    line: int
    column: int


def utf8_offset_to_position(source: str, byte_offset: int) -> Position:
    """Convert UTF-8 byte offset to (line, column) position.

    Handles multi-byte UTF-8 characters (e.g., 한글).
    Both line and column are 1-indexed.

    Args:
        source: Full source code as string
        byte_offset: Byte offset in UTF-8 encoding

    Returns:
        Position(line, column) with both 1-indexed

    Raises:
        IndexError: If byte_offset exceeds source length
    """
    if byte_offset < 0:
        raise IndexError("byte_offset cannot be negative")

    source_bytes = source.encode("utf-8")
    if byte_offset > len(source_bytes):
        raise IndexError(f"byte_offset {byte_offset} exceeds source length {len(source_bytes)}")

    # Decode byte sequence up to offset
    byte_prefix = source_bytes[:byte_offset]
    char_prefix = byte_prefix.decode("utf-8", errors="ignore")

    # Count lines and column
    lines = char_prefix.split("\n")
    line_num = len(lines)  # 1-indexed
    col_num = len(lines[-1]) + 1  # 1-indexed, column of first char of this line is 1

    return Position(line=line_num, column=col_num)


def position_to_utf8_offset(source: str, line: int, column: int) -> int:
    """Convert (line, column) position to UTF-8 byte offset.

    Both line and column are 1-indexed.

    Args:
        source: Full source code as string
        line: Line number (1-indexed)
        column: Column number (1-indexed)

    Returns:
        Byte offset in UTF-8 encoding (0-indexed)

    Raises:
        IndexError: If position exceeds source bounds
    """
    if line < 1 or column < 1:
        raise IndexError("line and column must be 1-indexed")

    lines = source.split("\n")
    if line > len(lines):
        raise IndexError(f"line {line} exceeds source (max {len(lines)})")

    if column > len(lines[line - 1]) + 1:
        raise IndexError(
            f"column {column} exceeds line {line} length {len(lines[line - 1]) + 1}"
        )

    # Encode lines up to target line, minus 1
    byte_offset = 0
    for i in range(line - 1):
        byte_offset += len(lines[i].encode("utf-8")) + 1  # +1 for newline

    # Add column within target line
    target_line_prefix = lines[line - 1][:column - 1]
    byte_offset += len(target_line_prefix.encode("utf-8"))

    return byte_offset


def compute_evidence_id(
    snapshot_hash: str,
    wrapper_hash: str,
    contract_hash: str,
    rule_version: str,
    relative_path: str,
    location: str,  # "file:line:column" or "file:line:column:offset"
    normalized_fact: str,
) -> str:
    """Generate deterministic evidence ID from components.

    Same fact produces same ID regardless of request_id.
    Used to deduplicate findings across runs.

    Args:
        snapshot_hash: SHA256 of source snapshot
        wrapper_hash: SHA256 of wrapper artifact
        contract_hash: SHA256 of semantic contract
        rule_version: Rule version identifier
        relative_path: Relative path in workspace (e.g., "src/my_candidate.rs")
        location: Position identifier (e.g., "my_candidate.rs:12:5" or "my_candidate.rs:12:5:0x2a")
        normalized_fact: Normalized semantic fact (e.g., "truncated_division at x/2")

    Returns:
        SHA256 hex string (64 characters)
    """
    components = [
        snapshot_hash,
        wrapper_hash,
        contract_hash,
        rule_version,
        relative_path,
        location,
        normalized_fact,
    ]

    combined = "".join(components)
    return hashlib.sha256(combined.encode("utf-8")).hexdigest()


class CoverageDimension(NamedTuple):
    """Coverage for one analysis dimension."""
    dimension: str  # "signature", "return_type", "exceptions", "semantics", "side_effects"
    status: str  # "match", "difference", "unknown", "not_applicable"
    details: str = ""


def calculate_coverage(dimensions: list[CoverageDimension]) -> dict:
    """Calculate coverage metrics from analysis dimensions.

    Args:
        dimensions: List of CoverageDimension results

    Returns:
        Dict with:
            - coverage: "X/Y" (matched / applicable)
            - similarity: float (0-1) or null if partial analysis
            - coverage_by_dimension: breakdown
    """
    total = 0
    matched = 0
    has_unknown = False

    coverage_by_dim = {}
    for dim in dimensions:
        if dim.status != "not_applicable":
            total += 1
            if dim.status == "match":
                matched += 1
            elif dim.status == "unknown":
                has_unknown = True
        coverage_by_dim[dim.dimension] = dim.status

    coverage_str = f"{matched}/{total}" if total > 0 else "0/0"

    # Similarity is null if any dimension is unknown (partial analysis)
    similarity = None if has_unknown or total == 0 else (matched / total)

    return {
        "coverage": coverage_str,
        "similarity": similarity,
        "matched": matched,
        "total": total,
        "by_dimension": coverage_by_dim,
    }
