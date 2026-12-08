"""Errors that map straight to HTTP responses."""


class ApiError(Exception):
    status = 500
    code = "INTERNAL_ERROR"

    def __init__(self, code=None, message=None, status=None, details=None):
        self.code = code or self.code
        self.status = status or self.status
        self.message = message or self.code
        self.details = details
        super().__init__(self.message)

    def body(self):
        out = {"error": {"code": self.code, "message": self.message}}
        if self.details is not None:
            out["error"]["details"] = self.details
        return out


class BadRequest(ApiError):
    status, code = 400, "BAD_REQUEST"


class Unauthorized(ApiError):
    status, code = 401, "UNAUTHORIZED"


class Forbidden(ApiError):
    status, code = 403, "FORBIDDEN"


class NotFound(ApiError):
    status, code = 404, "NOT_FOUND"


class Conflict(ApiError):
    status, code = 409, "CONFLICT"


class ValidationFailed(ApiError):
    status, code = 422, "VALIDATION_FAILED"
