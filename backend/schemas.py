
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator


AccountRole = Literal["monitoring", "recruiting"]


class AccountRoleUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    role: AccountRole | None
    expected_role: AccountRole | None = None


AccountId = Annotated[int, Field(strict=True, gt=0, le=2**63 - 1)]


class BulkAccountRoleUpdate(AccountRoleUpdate):
    account_ids: list[AccountId] = Field(min_length=1, max_length=500)

    @field_validator("account_ids")
    @classmethod
    def unique_account_ids(cls, account_ids: list[int]) -> list[int]:
        if len(set(account_ids)) != len(account_ids):
            raise ValueError("Account IDs must be unique")
        return account_ids


class AccountEnabledUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    enabled: bool = Field(strict=True)


class AccountRoleState(BaseModel):
    id: int
    role: AccountRole | None
    enabled: bool


class TelegramAccountCreate(BaseModel):
    name: str = Field(min_length=1, max_length=100)
    phone: str = Field(min_length=5, max_length=30)


class TelegramAccountResponse(BaseModel):
    id: int
    name: str
    phone: str
    status: str
    created_at: str
