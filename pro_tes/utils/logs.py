"""Redaction of log messages that other packages write.

proTES' own messages leave out signed URLs where they are written (cf.
:py:func:`pro_tes.utils.misc.error_text`). FOCA's plugin engine logs the
messages of errors of plugins, of which it removes user info only: the
queries of URLs in them (e.g., the signatures of presigned URLs) are
redacted by a filter on its loggers.
"""

import logging

from pro_tes.utils.misc import redact_urls

# Loggers of FOCA's modules that log the messages of errors of plugins (each
# by its own name, as filters of loggers don't apply to those below them)
FOCA_LOGGERS = ("foca.plugins.engine",)


class RedactUrlsFilter(logging.Filter):
    """Filter that redacts URLs in log messages, and lets all records pass.

    Tracebacks (`exc_info`) are kept as they are.
    """

    def filter(self, record: logging.LogRecord) -> bool:
        """Redact the URLs in the message of a record.

        Args:
            record: Log record; its message is replaced, with the arguments
                merged in, if it has something to redact.

        Returns:
            `True`, so that the record is logged.
        """
        try:
            message = record.getMessage()
        except Exception:
            # arguments that don't fit the message: reported by the handlers
            return True
        redacted = redact_urls(message)
        if redacted != message:
            record.msg, record.args = redacted, ()
        return True


REDACT_URLS = RedactUrlsFilter()
"""The filter of FOCA's loggers, one per process (so that it is added once)."""


def redact_foca_logs() -> None:
    """Redact URLs in the messages of plugin errors that FOCA logs.

    Independent of the log config (`log`), which sets handlers and levels, so
    that deployments that replace it keep the redaction.
    """
    for name in FOCA_LOGGERS:
        logging.getLogger(name).addFilter(REDACT_URLS)
