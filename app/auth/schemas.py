from typing import Annotated

from pydantic import BaseModel, EmailStr, Field

NewPassword = Annotated[str, Field(min_length=8, max_length=128)]


class UserCreate(BaseModel):
    username: Annotated[
        str, Field(min_length=3, max_length=32, pattern=r"^[A-Za-z0-9_.-]+$")
    ]
    email: EmailStr
    password: NewPassword


class UserLogin(BaseModel):
    username: str
    password: str


class Token(BaseModel):
    access_token: str
    refresh_token: str
    token_type: str


class EmailRequest(BaseModel):
    email: EmailStr


class ResetPasswordRequest(BaseModel):
    token: str
    new_password: NewPassword


class ChangePasswordRequest(BaseModel):
    current_password: str
    new_password: NewPassword
