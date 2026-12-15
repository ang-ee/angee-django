"""Compact failure diagnostics stored with workflow attempts."""

from angee.base.exceptions import exception_chain, exception_text


def failure_diagnostic(error: BaseException) -> str:
    """Summarize exception types and messages along the chain."""

    return "; caused by ".join(
        f"{type(link).__name__}: {exception_text(link)}" for link in exception_chain(error)
    )
