from __future__ import annotations

import re

from sqlalchemy.orm import Session

from app.models import User, UserRole

ROLE_RANK: dict[UserRole, int] = {
    UserRole.employee: 1,
    UserRole.manager: 2,
    UserRole.admin: 3,
}


def normalize_phone(phone: str) -> str:
    """Normalize a phone string into E.164 digits without '+' (7-15 digits)."""
    if not isinstance(phone, str):
        raise ValueError("Invalid E.164 phone number")
    raw = phone.strip()
    digits = re.sub(r"\D", "", raw)
    if raw.startswith("00"):
        digits = digits[2:]
    if not (7 <= len(digits) <= 15):
        raise ValueError("Invalid E.164 phone number")
    return digits


def get_active_user(db: Session, phone: str) -> User | None:
    """Look up an active user by normalized E.164 phone number."""
    try:
        normalized = normalize_phone(phone)
    except ValueError:
        return None
    return (
        db.query(User)
        .filter(User.phone_number == normalized, User.is_active.is_(True))
        .first()
    )


def has_role(user: User | None, min_role: UserRole) -> bool:
    """Return True iff user is active and holds at least min_role."""
    return bool(
        user is not None
        and user.is_active
        and ROLE_RANK[user.role] >= ROLE_RANK[min_role]
    )


def assert_role(user: User | None, min_role: UserRole) -> User:
    """Ensure user is active and holds at least min_role; raise PermissionError otherwise."""
    if not has_role(user, min_role):
        raise PermissionError(f"Requires role {min_role.value} or higher")
    assert user is not None
    return user


def get_active_managers_and_admins(db: Session) -> list[User]:
    """Return all active manager and admin users ordered by id ascending."""
    return (
        db.query(User)
        .filter(
            User.is_active.is_(True),
            User.role.in_([UserRole.manager, UserRole.admin]),
        )
        .order_by(User.id.asc())
        .all()
    )
