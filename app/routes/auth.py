from typing import Annotated

from fastapi import APIRouter, BackgroundTasks, Body, Depends, HTTPException, Request, status
from fastapi.security import OAuth2PasswordRequestForm
from jose import JWTError
from pymongo.errors import DuplicateKeyError

from app.auth.auth import (
    create_token,
    create_token_pair,
    decode_token,
    get_current_user,
    get_password_hash,
    password_fingerprint,
    user_from_refresh_token,
    verify_password,
)
from app.auth.schemas import (
    ChangePasswordRequest,
    EmailRequest,
    ResetPasswordRequest,
    Token,
    UserCreate,
)
from app.database import user_collection
from app.models.user import UserInDB
from app.services.ws_manager import ws_manager
from app.services.resend_service import (
    send_reset_password_email,
    send_verification_email,
)
from app.utils.exceptions import conflict_exception, credentials_exception
from app.utils.rate_limit import RateLimiter, client_ip, too_many_requests

router = APIRouter()

VERIFICATION_EXPIRE_MINUTES = 30
RESET_EXPIRE_MINUTES = 15

# Only failed logins count, per account and address
login_failures = RateLimiter(limit=10, window_seconds=300)
# Emails we send on request, per recipient
email_requests = RateLimiter(limit=3, window_seconds=900)
# Emails of any kind, per address they are requested from. Generous, as people
# can share an address, but it stops scripts from using up the mail quota.
emails_by_ip = RateLimiter(limit=20, window_seconds=3600)


def count_email(request: Request, key: str | None = None):
    """Refuse to send yet another email for this address or recipient."""
    ip = client_ip(request)
    if (key and email_requests.is_limited(key)) or emails_by_ip.is_limited(ip):
        raise too_many_requests("Too many emails requested. Try again later.")
    if key:
        email_requests.hit(key)
    emails_by_ip.hit(ip)


async def find_user_by_email(email: str) -> dict | None:
    # Addresses are stored in lowercase now, but older accounts kept their case
    return await user_collection.find_one({"email": {"$in": [email, email.lower()]}})


def queue_verification_email(background_tasks: BackgroundTasks, user: dict):
    token = create_token(
        {"sub": user["email"], "type": "verification"}, VERIFICATION_EXPIRE_MINUTES
    )
    background_tasks.add_task(
        send_verification_email, user["email"], user["username"], token
    )


async def set_password(
    user_id, username: str, previous_hash: str, new_password: str, **changes
):
    """Store a new password and sign out every existing session."""
    result = await user_collection.update_one(
        {"_id": user_id, "hashed_password": previous_hash},
        {
            "$set": {
                "hashed_password": await get_password_hash(new_password),
                **changes,
            },
            "$inc": {"token_version": 1},
        },
    )
    if not result.matched_count:
        raise conflict_exception("The password has already changed. Please sign in again.")
    await ws_manager.revoke(username)


@router.post("/signup", status_code=status.HTTP_201_CREATED)
async def create_user(
    user: UserCreate, request: Request, background_tasks: BackgroundTasks
):
    # Check if user exists
    if await user_collection.find_one({"username": user.username}):
        raise conflict_exception("Username already registered")
    if await find_user_by_email(user.email):
        raise conflict_exception("Email already registered")
    count_email(request)

    # Create user with is_verified = False
    user_dict = UserInDB(
        username=user.username,
        email=user.email.lower(),
        hashed_password=await get_password_hash(user.password),
        is_verified=False,
    ).model_dump(by_alias=True, exclude={"id"})
    try:
        await user_collection.insert_one(user_dict)
    except DuplicateKeyError:  # Two signups at the same moment
        raise conflict_exception("Username or email already registered")

    queue_verification_email(background_tasks, user_dict)
    return {
        "message": "Registration successful! Please check your email to verify your account."
    }


# --- VERIFY EMAIL ---
@router.get("/verify-email")
async def verify_email(token: str):
    try:
        email = decode_token(token, "verification")["sub"]
    except JWTError:
        raise HTTPException(status_code=400, detail="Invalid or expired token")

    user = await user_collection.find_one({"email": email})
    if not user:
        raise HTTPException(status_code=404, detail="User not found")

    if user.get("is_verified"):
        return {"message": "Email already verified. You can login now."}

    # Verify the user
    await user_collection.update_one(
        {"_id": user["_id"]}, {"$set": {"is_verified": True}}
    )
    return {"message": "Email verified successfully! You may now login."}


# --- RESEND VERIFICATION ---
@router.post("/resend-verification")
async def resend_verification(
    body: EmailRequest, request: Request, background_tasks: BackgroundTasks
):
    """
    Sends a fresh verification link. The first one only lasts 30 minutes, and
    without this an account that missed it could never be used.
    Always returns 200 to prevent email enumeration.
    """
    count_email(request, f"verify:{body.email.lower()}")

    user = await find_user_by_email(body.email)
    if user and not user.get("is_verified"):
        queue_verification_email(background_tasks, user)
    return {"message": "If that account needs verifying, a new link has been sent."}


# --- LOGIN & TOKEN GENERATION ---
@router.post("/token", response_model=Token)
async def login_for_access_token(
    request: Request,
    form_data: Annotated[OAuth2PasswordRequestForm, Depends()],
):
    key = f"{form_data.username}|{client_ip(request)}"
    if login_failures.is_limited(key):
        raise too_many_requests("Too many failed attempts. Try again in 5 minutes.")

    user = await user_collection.find_one({"username": form_data.username})

    # Validate Password
    if not user or not await verify_password(
        form_data.password, user["hashed_password"]
    ):
        login_failures.hit(key)
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Incorrect username or password",
        )
    login_failures.reset(key)

    # Validate Verification Status
    if not user.get("is_verified", False):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Email not verified. Please check your inbox.",
        )

    return create_token_pair(user)


@router.post("/refresh_token", response_model=Token)
async def refresh_access_token(refresh_token: Annotated[str, Body(embed=True)]):
    return create_token_pair(await user_from_refresh_token(refresh_token))


# --- FORGOT PASSWORD ---
@router.post("/forgot-password", status_code=status.HTTP_200_OK)
async def forgot_password(
    body: EmailRequest, request: Request, background_tasks: BackgroundTasks
):
    """
    Initiates the password reset process.
    Always returns 200 to prevent email enumeration.
    """
    count_email(request, f"reset:{body.email.lower()}")

    user = await find_user_by_email(body.email)
    if user:
        token = create_token(
            {
                "sub": user["email"],
                "type": "reset",
                "pwd": password_fingerprint(user["hashed_password"]),
            },
            RESET_EXPIRE_MINUTES,
        )
        background_tasks.add_task(
            send_reset_password_email, user["email"], user["username"], token
        )

    return {"message": "If that email exists, a password reset link has been sent."}


# --- RESET PASSWORD ---
@router.post("/reset-password", status_code=status.HTTP_200_OK)
async def reset_password(request: ResetPasswordRequest):
    """
    Verifies the token and updates the user's password.
    """
    try:
        payload = decode_token(request.token, "reset")
    except JWTError:
        raise HTTPException(status_code=400, detail="Invalid or expired token")

    user = await user_collection.find_one({"email": payload["sub"]})
    # The fingerprint stops matching once the password changes, so a link that
    # leaks from an inbox or browser history can't be used a second time.
    if not user or payload.get("pwd") != password_fingerprint(user["hashed_password"]):
        raise HTTPException(status_code=400, detail="Invalid or expired token")

    await set_password(
        user["_id"],
        user["username"],
        user["hashed_password"],
        request.new_password,
        is_verified=True,  # The link arrived, so the address is theirs
    )
    return {"message": "Password has been reset successfully. You can now login."}


# --- CHANGE PASSWORD ---
@router.post("/change-password", response_model=Token)
async def change_password(
    request: ChangePasswordRequest,
    current_user: Annotated[UserInDB, Depends(get_current_user)],
):
    """Changes the password and returns new tokens; other sessions are signed out."""
    key = f"change|{current_user.id}"
    if login_failures.is_limited(key):
        raise too_many_requests("Too many failed attempts. Try again in 5 minutes.")
    if not await verify_password(
        request.current_password, current_user.hashed_password
    ):
        login_failures.hit(key)
        raise HTTPException(status_code=400, detail="Your current password is wrong")
    await set_password(current_user.id, current_user.username, current_user.hashed_password, request.new_password)
    user = await user_collection.find_one({"_id": current_user.id})
    if user is None:
        raise credentials_exception
    return create_token_pair(user)
