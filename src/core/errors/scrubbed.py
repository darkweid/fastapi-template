class ScrubbedError(Exception):
    """Stands in for an exception whose message echoes user data.

    It carries a summary built from safe fields and the original traceback, and no
    chain.
    """


class NotRetryableError(ScrubbedError):
    """A task failure that every further run would meet again."""


def scrubbed(summary: str, original: BaseException) -> ScrubbedError:
    return ScrubbedError(summary).with_traceback(original.__traceback__)
