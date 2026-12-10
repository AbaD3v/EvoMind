import json


ACTION_FIELDS = {
    "ANSWER": {"text": str},
    "SEARCH_TOOL": {"query": str},
    "CREATE_TOOL": {"name": str, "description": str, "input_schema": dict,
                    "output_schema": dict, "source": str},
    "REPAIR_TOOL": {"tool_id": str, "version": int, "source": str},
    "EXECUTE_TOOL": {"tool_id": str, "version": int, "arguments": dict},
    "SAVE_TOOL": {"tool_id": str, "version": int},
    "ABORT": {"reason": str},
}
JSON_TYPES = {str: "string", int: "integer", dict: "object"}


class GenerationTimeExceeded(TimeoutError):
    pass


class GenerationCancelled(Exception):
    pass


class ModelResponseError(ValueError):
    """A model failed to return a response that matches its action schema."""


class EventLog(list):
    def __init__(self, on_event=None):
        super().__init__()
        self.on_event = on_event

    def append(self, event):
        super().append(event)
        if self.on_event is not None:
            self.on_event(event.copy())


def plan_json(generate, messages, schema, events, *, quick=False):
    plan = getattr(generate, "quick_plan" if quick else "plan", None)
    if plan is None:
        return generate(messages, schema)
    event = {"actor": "runtime", "action": "THINKING"}
    if quick:
        event["quick"] = True
    events.append({**event, "status": "running"})
    raw = plan(messages, schema)
    events.append({**event, "status": "ok"})
    return raw


def compact(value):
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"), allow_nan=False)


def action_schema(action, **constraints):
    fields = ACTION_FIELDS[action]
    if constraints.keys() - fields.keys():
        raise ValueError(f"Unexpected constraints for {action}")
    properties = {"action": {"const": action}}
    for field, kind in fields.items():
        properties[field] = constraints.get(field, {"type": JSON_TYPES[kind]})
    return {"type": "object", "properties": properties, "required": list(properties),
            "additionalProperties": False}


def _unique_fields(pairs):
    values = {}
    for key, value in pairs:
        if key in values:
            raise ValueError(f"Repeated JSON field {key!r}")
        values[key] = value
    return values


def _reject_constant(raw):
    raise ValueError(f"Invalid JSON constant {raw}")


def parse(raw):
    return json.loads(raw, object_pairs_hook=_unique_fields, parse_constant=_reject_constant)
