"""
One error format for the whole API:

    {"error": {"status_code": 409, "message": "...", "details": {...}}}

Views catch DoesNotExist and IntegrityError explicitly; this handler is the
safety net so that nothing ever leaks a 500 stack trace for those two cases.
"""
from django.core.exceptions import ObjectDoesNotExist
from django.db import IntegrityError
from rest_framework import status
from rest_framework.exceptions import ValidationError
from rest_framework.response import Response
from rest_framework.views import exception_handler


def error_response(message, status_code, details=None):
    body = {"error": {"status_code": status_code, "message": message}}
    if details:
        body["error"]["details"] = details
    return Response(body, status=status_code)


def custom_exception_handler(exc, context):
    if isinstance(exc, ObjectDoesNotExist):
        return error_response(str(exc) or "Resource not found.", status.HTTP_404_NOT_FOUND)
    if isinstance(exc, IntegrityError):
        return error_response("This action conflicts with existing data.", status.HTTP_409_CONFLICT)

    response = exception_handler(exc, context)
    if response is None:
        return None

    if isinstance(exc, ValidationError):
        message, details = "Validation failed.", response.data
    else:
        data = response.data
        message = data.get("detail", str(exc)) if isinstance(data, dict) else str(exc)
        details = None
    return error_response(str(message), response.status_code, details)
