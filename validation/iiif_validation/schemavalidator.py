"""Validate IIIF Presentation documents before their local IDs become public URLs."""

import json
import argparse
from functools import lru_cache
from pathlib import Path

from jsonschema import Draft7Validator, validators
from jsonschema.exceptions import best_match


def _local_id_pattern(validator, pattern, instance, schema):
    # TimeAtlas assigns HTTP URLs to local identifiers during publication.
    if pattern != "^http.*$":
        yield from Draft7Validator.VALIDATORS["pattern"](validator, pattern, instance, schema)


@lru_cache(maxsize=1)
def _validator():
    with Path(__file__).with_name("iiif_3_0.json").open(encoding="utf-8") as stream:
        schema = json.load(stream)
    return validators.extend(Draft7Validator, {"pattern": _local_id_pattern})(schema)


def validate(data: str):
    validator = _validator()
    document = json.loads(data)
    errors = []
    for error in validator.iter_errors(document):
        error = best_match([error])
        if error.validator in {"oneOf", "anyOf"}:
            message = "Value does not match the permitted IIIF schema alternatives"
        else:
            message = error.message[:240]
        errors.append({"path": error.json_path, "description": message, "title": message,
                       "detail": error.schema.get("description", "") if isinstance(error.schema, dict) else "",
                       "context": error.instance, "error": error})

    return {"okay": int(not errors), "warnings": [], "error": "", "errorList": errors}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("manifest", type=Path)
    result = validate(parser.parse_args().manifest.read_text(encoding="utf-8"))
    for issue in result["errorList"]:
        print(f"{issue['path']}: {issue['title']}")
    raise SystemExit(0 if result["okay"] else 1)
