"""One error type for problems the caller must fix: bad input, config or repository state (exit 2)."""


class DelegateError(Exception):
    """Invalid input, configuration or repository state; the message is shown to the user as is."""
