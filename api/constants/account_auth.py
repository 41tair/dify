"""Account sign-in vocabulary shared by transport and application code."""

from datetime import timedelta
from enum import StrEnum

ACCOUNT_ACTIVITY_REFRESH_INTERVAL = timedelta(minutes=10)


class LoginMode(StrEnum):
    CONSOLE = "console"
    END_USER = "end_user"
