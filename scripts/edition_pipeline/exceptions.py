"""Errors raised by the edition pipeline."""


class EditionPipelineError(RuntimeError):
    """Base error for receipt, ledger and replay failures."""


class ReceiptError(EditionPipelineError):
    """A receipt cannot be created or read."""


class ReceiptVerificationError(ReceiptError):
    """A receipt does not attest to the live stage artifacts."""


class LedgerError(EditionPipelineError):
    """An editorial ledger operation failed."""


class LedgerIntegrityError(LedgerError):
    """A ledger entry or anchored head failed verification."""


class ReplayMismatchError(EditionPipelineError):
    """Replay could not reproduce a recorded checkpoint or the Stage 3 MEI."""

    def __init__(self, message, *, report=None, diffs=None):
        super().__init__(message)
        self.report = {} if report is None else report
        self.diffs = {} if diffs is None else diffs
