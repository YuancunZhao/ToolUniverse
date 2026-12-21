"""Build the small, deterministic lookup index for one official v4.1 BGZF."""

import argparse
import hashlib
import json
import tempfile
from pathlib import Path

from tooluniverse.gnomad_range import GENERATIONS, OBJECTS, build_index, index_name


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("callset", choices=OBJECTS)
    parser.add_argument("object", type=Path)
    parser.add_argument("output_dir", type=Path)
    args = parser.parse_args()
    spec = OBJECTS[args.callset]
    with args.object.open("rb") as stream:
        index, digest = build_index(stream, spec)
    args.output_dir.mkdir(exist_ok=True, parents=True)
    target = args.output_dir / index_name(args.callset)
    with tempfile.TemporaryDirectory(dir=args.output_dir) as tmp:
        staged = Path(tmp) / target.name
        staged.write_bytes(index)
        staged.replace(target)
    print(
        json.dumps(
            dict(
                callset=args.callset,
                generation=GENERATIONS[args.callset],
                object_sha256=digest,
                index=str(target),
                bytes=len(index),
                index_sha256=hashlib.sha256(index).hexdigest(),
            )
        )
    )


if __name__ == "__main__":
    main()
