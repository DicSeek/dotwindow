"""Regenerate the test fixture from a local copy of the pinned OpenAPI snapshot."""
import argparse
import gzip
import hashlib
import json
from pathlib import Path

COMMIT = "a87fd4c77133a1d3142804403c8c277d9bfe85e4"
SHA256 = "86444d413be5a18dbd7e04c81cd476457c7230189f03fcc546a53328864bc8d7"
ROOTS = ("Response", "ResponseStreamEvent", "CreateChatCompletionResponse", "CreateChatCompletionStreamResponse")


def references(obj):
    if isinstance(obj, dict):
        for k, v in obj.items():
            if k == "$ref":
                assert isinstance(v, str) and v.startswith("#/components/schemas/")
                yield v.split("/")[-1]
            else:
                yield from references(v)
    elif isinstance(obj, list):
        for v in obj:
            yield from references(v)


def build(raw):
    if hashlib.sha256(raw).hexdigest() != SHA256:
        raise ValueError("Input is not the reviewed OpenAPI snapshot")
    source = json.loads(raw)
    all_schemas = source["components"]["schemas"]
    components, todo = {}, list(ROOTS)
    while todo:
        key = todo.pop()
        if key not in components:
            components[key] = all_schemas[key]
            todo.extend(references(components[key]))
    return {"openapi": source["openapi"], "spec_version": source["info"]["version"],
            "source_commit": COMMIT, "source_sha256": SHA256, "roots": list(ROOTS),
            "components": {"schemas": components}}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("snapshot", type=Path)
    args = parser.parse_args()
    data = json.dumps(build(args.snapshot.read_bytes()), sort_keys=True, separators=(",", ":")).encode()
    Path(__file__).with_name("m0-openapi.json.gz").write_bytes(gzip.compress(data, compresslevel=9, mtime=0))
