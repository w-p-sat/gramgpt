"""Цільові тести verify_recipient_consent (синтетичні записи, без Telegram і бази)."""
import unittest
from datetime import datetime
from types import SimpleNamespace

from priming_consent import verify_recipient_consent


def record(username="owner_one", revoked_at=None):
    return SimpleNamespace(username=username, revoked_at=revoked_at)


class VerifyRecipientConsent(unittest.TestCase):
    def test_valid_confirmation(self):
        self.assertIs(verify_recipient_consent(record(), "owner_one"), True)

    def test_missing_confirmation(self):
        self.assertIs(verify_recipient_consent(None, "owner_one"), False)

    def test_revoked_confirmation(self):
        self.assertIs(verify_recipient_consent(record(revoked_at=datetime(2026, 12, 1)), "owner_one"), False)

    def test_username_changed_after_confirmation(self):
        self.assertIs(verify_recipient_consent(record("renamed"), "owner_one"), False)
        self.assertIs(verify_recipient_consent(record(None), "owner_one"), False)

    def test_empty_username(self):
        self.assertIs(verify_recipient_consent(record(None), None), False)
        self.assertIs(verify_recipient_consent(record(""), ""), False)


if __name__ == "__main__":
    unittest.main()
