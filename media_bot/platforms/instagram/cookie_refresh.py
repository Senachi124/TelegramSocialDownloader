"""Compatibility entry point for retired Instagram cookie sign-in checks."""


def check(cookies, expected_user_id, *, detailed_limit=False):
    """Tell older callers that imported-cookie validation has been disabled."""
    return 'disabled', None
