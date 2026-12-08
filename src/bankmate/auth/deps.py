"""FastAPI-зависимости: текущий пользователь, проверка роли, ограничение попыток входа."""

from collections.abc import Callable
from typing import Annotated

from fastapi import Depends, HTTPException
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer

from bankmate.agent.memory import get_memory
from bankmate.auth.security import InvalidTokenError, Role, User, read_token

_bearer = HTTPBearer(auto_error=False)

MAX_LOGIN_ATTEMPTS = 5
LOGIN_WINDOW_SECONDS = 300

ROLE_NAMES = {"analyst": "аналитик", "operator": "операционист", "supervisor": "супервайзер"}


def current_user(
    creds: Annotated[HTTPAuthorizationCredentials | None, Depends(_bearer)],
) -> User:
    if creds is None:
        raise HTTPException(401, "Нужен вход", headers={"WWW-Authenticate": "Bearer"})
    try:
        return read_token(creds.credentials)
    except InvalidTokenError as e:
        raise HTTPException(401, "Сессия истекла, войдите заново",
                            headers={"WWW-Authenticate": "Bearer"}) from e  # fmt: skip


def require(role: Role) -> Callable[..., User]:
    def check(user: Annotated[User, Depends(current_user)]) -> User:
        if not user.can(role):
            raise HTTPException(403, f"Нужна роль «{ROLE_NAMES[role]}» или выше")
        return user

    return check


# Аннотации для эндпоинтов: `user: Operator` — вошедший сотрудник с ролью не ниже operator
CurrentUser = Annotated[User, Depends(current_user)]
Operator = Annotated[User, Depends(require("operator"))]
Supervisor = Annotated[User, Depends(require("supervisor"))]


def check_login_rate(username: str) -> None:
    """Не больше 5 неудачных попыток на логин за 5 минут — защита от перебора паролей."""
    r = get_memory().r
    if int(r.get(f"bankmate:login-fail:{username}") or 0) >= MAX_LOGIN_ATTEMPTS:
        raise HTTPException(429, "Слишком много попыток входа, попробуйте через 5 минут")


def record_login_failure(username: str) -> None:
    r = get_memory().r
    key = f"bankmate:login-fail:{username}"
    pipe = r.pipeline()
    pipe.incr(key)
    pipe.expire(key, LOGIN_WINDOW_SECONDS)
    pipe.execute()


def reset_login_failures(username: str) -> None:
    get_memory().r.delete(f"bankmate:login-fail:{username}")


def own_session(session_id: str, user: User) -> None:
    """Диалог принадлежит тому, кто его начал; чужой — 404 (не раскрываем, что он существует)."""
    if not get_memory().claim(session_id, user.username):
        raise HTTPException(404, "Диалог не найден")
