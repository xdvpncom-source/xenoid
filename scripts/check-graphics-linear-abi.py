#!/usr/bin/env python3
"""Check an extracted graphics release before packaging; no runtime operations."""
import argparse
import json
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from xenoid.graphics_abi import GraphicsAbiError, check_headers, read_header, validate_payload


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--payload", type=Path, required=True)
    parser.add_argument("--producer-header", type=Path, required=True)
    parser.add_argument("--consumer-header", type=Path, required=True)
    args = parser.parse_args()
    try:
        header_sha = check_headers(read_header(args.producer_header), read_header(args.consumer_header))
        result = validate_payload(args.payload)
    except (GraphicsAbiError, OSError) as error:
        code = str(error) if isinstance(error, GraphicsAbiError) else "graphics_linear_abi_input_unavailable"
        print(json.dumps({"ok": False, "error": code}, sort_keys=True))
        return 1
    print(json.dumps({"ok": True, "sourceHeaderSha256": header_sha, **result}, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
