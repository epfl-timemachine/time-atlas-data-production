"""Read existing RDE envelopes using the current Dataset and Map fields."""

import json
from functools import cache
from pathlib import Path


@cache
def _fields(kind):
    schema = Path(__file__).resolve().parents[1] / "validation" / "schemas" / f"{kind}.schema.json"
    return json.loads(schema.read_bytes())["properties"].keys()


def current_envelope(envelope):
    if not isinstance(envelope, dict) or envelope.get("type_in_file") not in (["dataset"], ["map"]):
        return envelope
    fields = _fields(envelope["type_in_file"][0])
    objects = [{k: v for k, v in obj.items() if k in fields} for obj in envelope["rde_objects"]]
    return {**envelope, "rde_objects": objects}


def read_envelope(path):
    with path.open(encoding="utf-8") as stream:
        return current_envelope(json.load(stream))
