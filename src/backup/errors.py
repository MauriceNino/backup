class ConfigError(Exception):
    """An invalid setting. The message says what is wrong, callers add where it was set."""


class ConfigProblems(Exception):  # noqa: N818
    """All problems found while reading the configuration, so users can fix them in one go."""

    def __init__(self, problems: list[str]) -> None:
        super().__init__("\n".join(problems))
        self.problems = problems
