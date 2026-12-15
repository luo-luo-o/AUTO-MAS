"""Authentication failures recognized by the RDP ActiveX viewer."""

_FAILURE_CODES = frozenset(
    {
        -1,  # ERROR_CODE_ACCESS_DENIED
        0,  # LOGON_FAILED_BAD_PASSWORD
        1,  # LOGON_FAILED_UPDATE_PASSWORD
        -1073741715,  # STATUS_LOGON_FAILURE
        -1073741714,  # STATUS_ACCOUNT_RESTRICTION
        -1073741276,  # STATUS_PASSWORD_MUST_CHANGE
        -1073741260,  # STATUS_ACCOUNT_LOCKED_OUT
    }
)


def is_logon_failure(code: int) -> bool:
    # OnLogonError also reports non-failures such as CONTINUE_LOGON and LOGON_WARNING.
    return code in _FAILURE_CODES
