"""Does what its input asks, to check how a caller reads each kind of reply: echo, sleep, raise, text or status."""
import json
import time


def handler(context, event):
    try:
        body = _body(event)
        mode = _input(body, "mode", str, "echo")
        if mode == "sleep":
            seconds = _input(body, "seconds", (int, float), 1)
            time.sleep(seconds)
            return _reply(context, {"slept": seconds})
        if mode == "raise":
            raise RuntimeError("probe was asked to fail")  # a crash on purpose: not FunctionalSkillError, so it is a 500
        if mode == "text":
            return context.Response(body="plain words", content_type="text/plain", status_code=200)
        if mode == "status":
            code = _input(body, "code", int, 500)
            return _reply(context, {"error": f"asked for {code}"}, code)
        result = {"echo": body}
    except FunctionalSkillError as e:
        return _reply(context, e.body, e.status)
    except (ValueError, TypeError, KeyError, IndexError) as e:
        return _reply(context, {"error": str(e)}, 400)
    return _reply(context, result)


class FunctionalSkillError(Exception):
    """This function's error, answered with `status` (400, a bad request, unless given) and {"error": message, ...extra}."""
    def __init__(self, message, status=400, **extra):
        super().__init__(message)
        self.status = status
        self.body = {"error": message, **extra}


_REQUIRED = object()


def _input(body, name, kind=None, default=_REQUIRED):
    """One input from the body: required unless a default is given, and of `kind` when one is given."""
    if body.get(name) is None:
        if default is _REQUIRED:
            raise FunctionalSkillError(f"'{name}' is required")
        return default
    value = body[name]
    if kind is not None and not isinstance(value, kind):
        raise FunctionalSkillError(f"'{name}' must be {_KINDS.get(kind, kind)}, not {type(value).__name__}")
    return value


_KINDS = {str: "a string", list: "a list", dict: "an object", int: "an integer", bool: "a boolean",
          (int, float): "a number"}


def _body(event):
    """The request's JSON body, which must be an object."""
    body = event.body
    if not isinstance(body, dict):
        try:
            body = json.loads(body or b"")
        except ValueError as e:
            raise FunctionalSkillError(f"expected a JSON body: {e}")
    if not isinstance(body, dict):
        raise FunctionalSkillError("expected a JSON object")
    return body


def _reply(context, body, status=200):
    return context.Response(body=json.dumps(body), content_type="application/json", status_code=status)
