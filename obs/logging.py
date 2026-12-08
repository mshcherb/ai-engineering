"""PII-safe logging (HW4 B1, plan §2.8 (c), §1.1): PiiFilter masks every log record (guardrails.pii).

install() puts the masking in two places, so it covers every record of every logger (uvicorn, arq, the worker,
libraries), whatever handler ends up writing it:
  - a LogRecordFactory: a record is masked when it is created, before any handler (also handlers added later,
    e.g. pytest's caplog) or filter sees it; a filter on the root LOGGER alone would not see records of child
    loggers, which propagate to the root's handlers without passing the root logger's filters;
  - PiiFilter on the root logger and its current handlers (records made by a foreign factory, if any).
Masked: the message, each str argument (other arguments that render PII are replaced by their masked str; ints,
floats, None stay, so "%d" and uvicorn's access-log tuple still work), the exception text and stack_info.
install() is idempotent; api.app.create_app and api.worker.startup call it.
"""
import logging

from guardrails.pii import detect, mask_text

_installed = False


def _mask_arg(arg):
    if isinstance(arg, str):
        return mask_text(arg)
    if arg is None or isinstance(arg, (bool, int, float)):
        return arg
    try:
        text = str(arg)
    except Exception:                           # noqa: BLE001 - an unprintable arg cannot leak either
        return arg
    return mask_text(text) if detect(text) else arg


class PiiFilter(logging.Filter):
    """Masks PII in a record in place; never drops a record."""

    def filter(self, record: logging.LogRecord) -> bool:
        if getattr(record, "_pii_masked", False):
            return True
        if isinstance(record.msg, str):
            record.msg = mask_text(record.msg)
        elif record.msg is not None and detect(str(record.msg)):
            record.msg = mask_text(str(record.msg))
        if isinstance(record.args, tuple):
            record.args = tuple(_mask_arg(a) for a in record.args)
        elif isinstance(record.args, dict):
            record.args = {k: _mask_arg(v) for k, v in record.args.items()}
        if record.exc_info and not record.exc_text:
            record.exc_text = logging.Formatter().formatException(record.exc_info)
        if record.exc_text:
            record.exc_text = mask_text(record.exc_text)
        if record.stack_info:
            record.stack_info = mask_text(record.stack_info)
        record._pii_masked = True
        return True


def install() -> None:
    """Mask every log record of the process (idempotent)."""
    global _installed
    root = logging.getLogger()
    pf = next((f for f in root.filters if isinstance(f, PiiFilter)), None) or PiiFilter()
    if pf not in root.filters:
        root.addFilter(pf)
    for h in root.handlers:
        if not any(isinstance(f, PiiFilter) for f in h.filters):
            h.addFilter(pf)
    if _installed:
        return
    base = logging.getLogRecordFactory()

    def factory(*args, **kwargs):
        record = base(*args, **kwargs)
        pf.filter(record)
        return record
    logging.setLogRecordFactory(factory)
    _installed = True

