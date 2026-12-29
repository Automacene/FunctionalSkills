"""The memory workflow's routing: which operation of the vectors service an action is, with what, and which text the
embedding service turns into its vector. Two operations (op), one before the embedding and one after:

    plan:   {action, namespace, id?, content?, encoding?, path?, mimeType?, embed?, attributes?, query?, k?, after?, limit?}
            -> {plan: {operation, params, embed: bool}, texts: [the text to embed, or none]}
    finish: {plan, embedding: the embedding service's reply}
            -> {operation, params}: the params with the vector and its model, when the action has one

Actions: create (fails as a conflict when the id is there), update (replaces it, or makes it), get, delete,
similar (query: the text to search by), models (which models' folders the namespace has), list (its ids).
A memory is searched by `embed`: the content itself when it is text, otherwise it must be given. An empty string
counts as not given.
"""
import json

SERVICE = "vectors"  # the alias the memory workflow gives sys/vectors
ACTIONS = ("create", "update", "get", "delete", "similar", "models", "list")


def handler(context, event):
    try:
        body = _body(event)
        op = _input(body, "op", str)
        if op not in OPS:
            raise FunctionalSkillError(f"unknown op {op!r}; one of {', '.join(sorted(OPS))}")
        result = OPS[op](body)
    except FunctionalSkillError as e:
        return _reply(context, e.body, e.status)
    except (ValueError, TypeError) as e:
        return _reply(context, {"error": str(e)}, 400)
    return _reply(context, result)


def op_plan(body):
    action = _input(body, "action", str)
    if action not in ACTIONS:
        raise FunctionalSkillError(f"unknown action {action!r}; one of {', '.join(ACTIONS)}")
    namespace = _input(body, "namespace", str)
    if action in ("create", "update"):
        content, path = _input(body, "content", str, None), _input(body, "path", str, None)
        if (content is None) == (path is None):
            raise FunctionalSkillError(f"{action}: give the memory's content or its path in object_store, one of them")
        encoding = _input(body, "encoding", str, "text")
        embed = _input(body, "embed", str, None)
        if embed is None:
            if content is None or encoding != "text":
                raise FunctionalSkillError(f"{action}: give `embed`, the text it is found by: its content is not text")
            embed = content
        params = {"namespace": namespace, "id": _input(body, "id", str), "embed": embed, "encoding": encoding,
                  "mimeType": _input(body, "mimeType", str, "text/plain"), "attributes": _input(body, "attributes", dict, {}),
                  "overwrite": action == "update"}
        params.update({"content": content} if content is not None else {"path": path})
        return _planned("put", params, embed)
    if action in ("get", "delete"):
        return _planned(action, {"namespace": namespace, "id": _input(body, "id", str)})
    if action == "similar":
        k = _input(body, "k", int, 5)
        return _planned("nearest", {"namespace": namespace, "k": k}, _input(body, "query", str))
    if action == "models":
        return _planned("models", {"namespace": namespace})
    params = {"namespace": namespace, "after": _input(body, "after", str, ""), "limit": _input(body, "limit", int, 1000)}
    return _planned("list", params)


def op_finish(body):
    plan = _input(body, "plan", dict)
    params = dict(_input(plan, "params", dict))
    if plan.get("embed"):
        reply = _input(body, "embedding", dict)
        vectors = reply.get("embeddings") or []
        if len(vectors) != 1 or not reply.get("model"):
            raise FunctionalSkillError(f"the embedding service answered {len(vectors)} vectors and model {reply.get('model')!r}")
        params.update({"embedding": vectors[0], "model": reply["model"]})
    return {"operation": _input(plan, "operation", str), "params": params}


def _planned(operation, params, embed=None):
    return {"plan": {"operation": f"{SERVICE}.{operation}", "params": params, "embed": embed is not None},
            "texts": [] if embed is None else [embed]}


OPS = {"plan": op_plan, "finish": op_finish}


class FunctionalSkillError(Exception):
    """This function's error, answered with `status` (400, a bad request, unless given) and {"error": message, ...extra}."""
    def __init__(self, message, status=400, **extra):
        super().__init__(message)
        self.status = status
        self.body = {"error": message, **extra}


_REQUIRED = object()


def _input(body, name, kind=None, default=_REQUIRED):
    """One input from the body: required unless a default is given, and of `kind` when one is given. An empty string
    is not given: a workflow's inputs cannot be left out, so the memory workflow's default to it."""
    if body.get(name) is None or body.get(name) == "":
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
