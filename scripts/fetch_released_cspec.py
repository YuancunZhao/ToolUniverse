"""Freeze current Released pages for offline auditing, never for clinical receipts."""

import hashlib
import json
from pathlib import Path
import re
import sys

import requests
from bs4 import BeautifulSoup

ROOT = "https://cspec.genome.network/cspec"


def fetch(directory, get=requests.get):
    pages = directory / "pages"
    pages.mkdir(parents=True, exist_ok=False)
    index = get(f"{ROOT}/api/svis", timeout=60)
    index.raise_for_status()
    (directory / "index.json").write_bytes(index.content)
    manifest = []
    for record in index.json()["data"]:
        if record["status"] != "Released":
            continue
        spec = record["@id"].split("/")[-1]
        version = record["version"]
        if not re.fullmatch(r"GN\d+", spec) or not re.fullmatch(
            r"\d+(\.\d+)*", version
        ):
            raise ValueError((spec, version))
        url = f"{ROOT}/ui/svi/doc/{spec}"
        requested = f"{url}?version={version}"
        page = get(requested, timeout=60)
        if page.status_code == 500:
            # Audit only. Require explicit identity including version below.
            page = get(url, timeout=60)
        page.raise_for_status()
        dom = BeautifulSoup(page.content.decode("utf-8"), "html.parser")
        sets = [item["@id"].split("/")[-1] for item in record["ruleSets"]]
        found = [
            node["id"][8:] for node in dom.find_all(id=re.compile(r"^ruleSet-\d+$"))
        ]
        versions = {
            node.get_text(strip=True)
            for node in dom.select(".prop-value.version .value")
        }
        if (
            page.url not in (url, requested)
            or {node["data-cspec-id"] for node in dom.select("[data-cspec-id]")}
            != {spec}
            or versions != {version}
            or not sets
            or sorted(found) != sorted(sets)
        ):
            raise ValueError(f"Page identity mismatch for {requested}")
        path = pages / f"{spec}-{version}.html"
        with path.open("xb") as stream:
            stream.write(page.content)
        manifest.append(
            dict(
                id=spec,
                version=version,
                rule_sets=sets,
                source=page.url,
                requested=requested,
                sha256=hashlib.sha256(page.content).hexdigest(),
            )
        )
    if not manifest:
        raise ValueError("Empty Released catalog")
    (directory / "manifest.json").write_text(json.dumps(manifest, indent=2))


if __name__ == "__main__":
    fetch(Path(sys.argv[1]))
