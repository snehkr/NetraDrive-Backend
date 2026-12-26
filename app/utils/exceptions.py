from fastapi import HTTPException, status


def http_exception(status_code: int, detail: str):
    return HTTPException(status_code=status_code, detail=detail)


credentials_exception = http_exception(
    status_code=status.HTTP_401_UNAUTHORIZED,
    detail="Could not validate credentials",
)


def not_found_exception(detail: str = "Item not found") -> HTTPException:
    return http_exception(status.HTTP_404_NOT_FOUND, detail)


def forbidden_exception(
    detail: str = "You do not have permission to access this resource",
) -> HTTPException:
    return http_exception(status.HTTP_403_FORBIDDEN, detail)


def conflict_exception(detail: str) -> HTTPException:
    return http_exception(status.HTTP_409_CONFLICT, detail)
