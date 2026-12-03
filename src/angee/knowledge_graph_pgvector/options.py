"""Import paths used by retained host migrations."""


def default_entity_kinds() -> list[str]:
    """Return the historical default for retired extraction vocabulary fields."""

    return ["concept", "event", "organization", "person", "place"]
