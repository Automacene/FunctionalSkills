"""DAEGON's stack built-ins: calls to DAEGON's own services and functions, in one function, as named operations (op):
fan_out (one Kafka request per item to a service) and op_on (one call per item to a nuclio function)."""
import json
import os
import time
import uuid

import requests

SOURCE = "stack_builtins"
FAILURES = "daegon-failures"  # where a service's link tells a requester its request failed (plain JSON)
# Where a nuclio function answers on the DAEGON network
FUNCTION_URL = os.getenv("NUCLIO_FUNCTION_URL", "http://nuclio-nuclio-{name}:8080")


def handler(context, event):
    try:
        body = _body(event)
        op = _input(body, "op", str)
        if op not in OPS:
            raise FunctionalSkillError(f"unknown op {op!r}; one of {', '.join(sorted(OPS))}")
        return _reply(context, OPS[op](body, context, event))
    except FunctionalSkillError as e:
        return _reply(context, e.body, e.status)
    except (ValueError, TypeError, KeyError, IndexError) as e:
        return _reply(context, {"error": str(e)}, 400)


def init_context(context):
    from confluent_kafka import Producer  # here, so the module imports where Kafka's client is not installed
    from confluent_kafka.schema_registry import SchemaRegistryClient
    context.user_data.bootstrap = os.environ["BOOTSTRAP_SERVERS"]
    context.user_data.registry = SchemaRegistryClient({"url": os.environ["SCHEMA_REGISTRY"]})
    context.user_data.producer = Producer({"bootstrap.servers": context.user_data.bootstrap})


def op_fan_out(body, context, event):
    """Send one request per item to a DAEGON service over Kafka and return the replies in item order."""
    topic, reply_topic = _input(body, "topic", str), _input(body, "replyTopic", str)
    target, items, shared = _input(body, "target", str), _input(body, "items", list), _input(body, "params", dict, {})
    delay = _input(body, "delayMs", (int, float), 0) / 1000
    timeout = _input(body, "timeoutSeconds", (int, float), 120)
    # The calling workflow's correlation id, so the service's logs join the request's; each item is its own call
    correlation_id = _header(event, "X-Daegon-Correlation-Id") or str(uuid.uuid4())
    results, missing = _fan_out(context.user_data, topic, reply_topic, target, items, shared, delay, timeout,
                                correlation_id)
    if missing:
        raise FunctionalSkillError(f"no reply for items {missing} within {timeout}s", 504, results=results)
    return {"results": results}


def _fan_out(data, topic, reply_topic, target, items, shared, delay, timeout, correlation_id):
    """Send every item, then collect replies by call id. Returns the replies in item order and the indexes with none."""
    from confluent_kafka import Consumer
    from confluent_kafka.schema_registry.json_schema import JSONSerializer
    from confluent_kafka.serialization import MessageField, SerializationContext
    # Every partition of the reply and failure topics (a failed item's service tells its requester there), each from
    # its end now: assigned, not subscribed, so there is no group to join (a new group waits for the broker's first
    # rebalance, seconds), and a reply sent from here on is read.
    subject = topic.replace("-", "_")  # DAEGON's convention: the subject of topic a-b-c is a_b_c
    serializer = JSONSerializer(data.registry.get_latest_version(subject).schema.schema_str, data.registry,
                                conf={"auto.register.schemas": False, "use.latest.version": True,
                                      "subject.name.strategy": lambda ctx, name: subject})
    # librdkafka wants a group.id even for a consumer that only assigns; it never joins it
    consumer = Consumer({"bootstrap.servers": data.bootstrap, "group.id": f"{SOURCE}_{uuid.uuid4().hex[:8]}",
                         "enable.auto.commit": False})
    waiting, results = {}, [None] * len(items)
    try:
        consumer.assign(_ends(consumer, [reply_topic, FAILURES]))
        for index, item in enumerate(items):
            call_id = str(uuid.uuid4())
            waiting[call_id] = index
            payload = {**shared, **(item if isinstance(item, dict) else {"item": item}),
                       "metadata": {"target": target, "source": SOURCE, "sourceType": "function",
                                    "timestamp": time.time(), "correlationId": correlation_id, "callId": call_id}}
            data.producer.produce(topic, serializer(payload, SerializationContext(topic, MessageField.VALUE)),
                                  headers=[("daegon-target", target)])  # lets other services pass it over unread
            if delay and index < len(items) - 1:
                time.sleep(delay)
        data.producer.flush()

        deadline = time.time() + timeout
        while waiting and time.time() < deadline:
            message = consumer.poll(1.0)
            if message is None or message.error():
                continue
            # A message these cannot read is someone else's (the topics are shared): it is passed over, and the
            # replies collected so far are kept
            if message.topic() == FAILURES:  # plain JSON, for every requester: only this call's matter
                failure = _json(message.value())
                index = waiting.pop(failure.get("callId"), None)
                if index is not None:
                    results[index] = {"error": {key: failure.get(key) for key in ("category", "message", "source")}}
                continue
            reply = _json(message.value()[5:])  # skip the schema registry's 5-byte header
            metadata = reply.get("metadata")
            index = waiting.pop(metadata.get("callId") if isinstance(metadata, dict) else None, None)
            if index is not None:
                results[index] = reply
    finally:
        consumer.close()
    return results, sorted(waiting.values())


def _json(value):
    """A message's JSON object; an empty one when it is not one."""
    try:
        read = json.loads(value)
    except (ValueError, TypeError):
        return {}
    return read if isinstance(read, dict) else {}


def _ends(consumer, topics):
    """Each partition of the topics, at its end."""
    from confluent_kafka import TopicPartition
    ends = []
    for topic, about in consumer.list_topics(timeout=10).topics.items():
        if topic in topics:
            for partition in about.partitions:
                ends.append(TopicPartition(topic, partition, consumer.get_watermark_offsets(
                    TopicPartition(topic, partition), timeout=10)[1]))
    missing = set(topics) - {tp.topic for tp in ends}
    if missing:
        raise FunctionalSkillError(f"no such topic: {', '.join(sorted(missing))}", 502)
    return ends


def op_op_on(body, context, event):
    """Call a nuclio function once per item and return its replies in order (null where a call failed)."""
    function, items = _input(body, "function", str), _input(body, "items", list)
    field, params = _input(body, "field", str, None), _input(body, "params", dict, {})
    timeout = _input(body, "timeoutSeconds", (int, float), 30)
    url = FUNCTION_URL.format(name=function)
    forwarded = {k: v for k, v in (event.headers or {}).items() if k.lower().startswith("x-daegon-")}
    results, errors = [], []
    for index, item in enumerate(items):
        request = {**params, field: item} if field else \
            {**params, **item} if isinstance(item, dict) else {**params, "item": item}
        try:
            response = requests.post(url, json=request, timeout=timeout, headers=forwarded)
            response.raise_for_status()
            results.append(response.json())
        except Exception as e:
            results.append(None)
            errors.append({"index": index, "error": f"{type(e).__name__}: {e}"})
    return {"results": results, "errors": errors}


def _header(event, name):
    """A request header, by name in any case."""
    return next((v for k, v in (event.headers or {}).items() if k.lower() == name.lower()), None)


OPS = {"fan_out": op_fan_out, "op_on": op_op_on}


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
