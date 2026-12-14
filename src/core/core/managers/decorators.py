from functools import wraps

from flask import request
from flask_openapi import validate_request


def validate_json(f):
    @wraps(f)
    def decorated_function(*args, **kwargs):
        if not request.is_json:
            return {"error": "Missing JSON in request"}, 400

        return f(*args, **kwargs)

    return decorated_function


def validate_json_object(view):
    validated_view = validate_request()(view)

    @wraps(validated_view)
    def wrapper(*args, **kwargs):
        # shortcut: flask-openapi also parses JSON strings, remove this guard when it requires an object.
        if not isinstance(request.get_json(silent=True), dict):
            return {"error": "No data provided"}, 400
        return validated_view(*args, **kwargs)

    return wrapper


def extract_args(*keys):
    def decorator(f):
        @wraps(f)
        def decorated_function(*args, **kwargs):
            filter_args = {k: request.args[k] for k in keys if k in request.args}
            kwargs["filter_args"] = filter_args
            return f(*args, **kwargs)

        return decorated_function

    return decorator
