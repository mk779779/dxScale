"""Explicit immutable package capabilities; unknown requests fail publication."""

COMPLETED_TURN_HISTORY = "completed-turn-history-v1"
KNOWN_CAPABILITIES = frozenset({COMPLETED_TURN_HISTORY})


def validate_capabilities(value) -> list[str]:
    if (
        not isinstance(value, list)
        or any(not isinstance(item, str) or item not in KNOWN_CAPABILITIES for item in value)
        or len(set(value)) != len(value)
    ):
        raise ValueError("Capabilities must be a unique list of supported names")
    return list(value)
