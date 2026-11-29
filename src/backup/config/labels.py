"""Container labels as a layer of settings."""

from collections.abc import Mapping

from backup.config.keys import LABEL_PREFIX, Layer, parse_key
from backup.errors import ConfigError


def layer_from_labels(labels: Mapping[str, str], problems: list[str]) -> Layer:
    """Every `backup.*` label is a setting. Unknown ones are problems, so a typo doesn't silently do nothing."""
    layer = Layer()
    for label in sorted(labels):
        if not label.startswith(LABEL_PREFIX):
            continue
        try:
            layer.set(parse_key(label[len(LABEL_PREFIX) :]), labels[label], f"label {label}")
        except ConfigError as error:
            problems.append(f"label {label}: {error}")
    return layer
