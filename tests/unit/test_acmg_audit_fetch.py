"""An audit fallback must independently match the requested version and rule sets."""

import json
from pathlib import Path
import runpy

import pytest
import requests

fetch = runpy.run_path(
    str(Path(__file__).parents[2] / "scripts/fetch_released_cspec.py")
)["fetch"]


@pytest.mark.parametrize("version,rule", [("1.0", "42"), ("2.0", "42"), ("1.0", "43")])
def test_only_identical_current_page_can_substitute_for_500(tmp_path, version, rule):
    def get(url, timeout):
        response = requests.Response()
        response.url = url
        response.status_code = 200
        if url.endswith("/svis"):
            response._content = json.dumps(
                {
                    "data": [
                        {
                            "@id": "/GN900",
                            "status": "Released",
                            "version": "1.0",
                            "ruleSets": [{"@id": "/42"}],
                        },
                        {"status": "Draft"},
                    ]
                }
            ).encode()
        elif "?version=" in url:
            response.status_code = 500
        else:
            response._content = f"""<div data-cspec-id="GN900" id="ruleSet-{rule}">
                <div class="prop-value version"><span class="value">{version}</span></div></div>""".encode()
        return response

    if version != "1.0" or rule != "42":
        with pytest.raises(ValueError, match="identity mismatch"):
            fetch(tmp_path, get)
        assert not list((tmp_path / "pages").iterdir())
        return
    fetch(tmp_path, get)
    (doc,) = json.loads((tmp_path / "manifest.json").read_text())
    assert doc["source"].endswith("/GN900")
    assert doc["requested"] == doc["source"] + "?version=1.0"
