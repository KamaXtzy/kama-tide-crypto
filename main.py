"""Sandbox entrypoint: copy PREDICTED.json to /output (offline, no secrets).

Validates that the payload parses as JSON and carries the expected
handle and receipt fields before copying its exact bytes, so a corrupt
or truncated submission fails loudly instead of being judged as-is.
"""
import json
import shutil
from pathlib import Path


def load_validated(src):
    raw = src.read_bytes()
    data = json.loads(raw.decode("utf-8"))
    if not isinstance(data, dict):
        raise ValueError("PREDICTED.json must contain a JSON object")
    for field in ("handle", "receipt"):
        if not data.get(field):
            raise ValueError(f"PREDICTED.json missing required field: {field}")
    return raw, data


def main():
    src = Path(__file__).with_name("PREDICTED.json")
    raw, data = load_validated(src)
    out = Path("/output")
    out.mkdir(parents=True, exist_ok=True)
    dest = out / "PREDICTED.json"
    # Atomic publish: write beside the destination, then rename over it,
    # so a reader never observes a partially written PREDICTED.json.
    tmp = out / ".PREDICTED.json.tmp"
    tmp.write_bytes(raw)
    tmp.replace(dest)
    print(f"wrote {dest} for handle {data['handle']}")
if __name__ == "__main__":
    main()
