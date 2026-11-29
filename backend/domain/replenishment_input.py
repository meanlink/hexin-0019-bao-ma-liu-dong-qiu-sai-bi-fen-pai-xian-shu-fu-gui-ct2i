from pydantic import BaseModel, ConfigDict, Field, field_validator


class ReplenishmentSignInput(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True)

    request_key: str = Field(min_length=8, max_length=64, pattern=r"^[A-Za-z0-9_-]+$")


class ReceiptInput(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True)

    serials: list[str] = Field(min_length=1, max_length=200)

    @field_validator("serials")
    @classmethod
    def valid_serials(cls, values):
        cleaned = [value.strip() for value in values]
        if any(not (3 <= len(value) <= 30) for value in cleaned):
            raise ValueError("each serial must be between 3 and 30 characters")
        if len(set(cleaned)) != len(cleaned):
            raise ValueError("serial list contains duplicates")
        return cleaned
