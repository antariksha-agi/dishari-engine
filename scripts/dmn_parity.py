"""Parity check: Dishari's evaluate() against an independent DMN engine (Camunda 7) on the exported table.

    docker run -d --name camunda7 -p 8080:8080 camunda/camunda-bpm-platform:run-latest
    python scripts/dmn_parity.py

It talks only to the local engine at http://localhost:8080 (proxies are bypassed), using only the
standard library. Steps:

  1. export rules/FIN-04.json (APY) with dishari.dmn.to_dmn and deploy it
     (POST /engine-rest/deployment/create, multipart built by hand);
  2. build applicants: the 3 APY demo applicants (demo_apy.py), then boundary probes from
     dishari/boundary.py (value-1, value, value+1 on each numeric bound; each exclusion
     triggered and not), each applied to the first eligible demo applicant so every other fact
     stays complete;
  3. evaluate each through POST /engine-rest/decision-definition/key/{key}/evaluate and through
     Dishari's evaluate(), and write results/dmn_parity.csv.

The table is two-valued: when a fact is missing, Dishari answers insufficient_data and the table
answers not_eligible. That pair is reported as a "contract" match, not an exact one; any other
difference is a mismatch. Exit status is 1 on any mismatch.
"""

import csv
import json
import sys
import urllib.error
import urllib.request
import xml.etree.ElementTree as ET
from datetime import date
from pathlib import Path
from urllib.parse import quote

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from demo_apy import APPLICANTS, EVALUATION_DATE  # noqa: E402
from dishari import boundary, registry  # noqa: E402
from dishari.dmn import DMN_NS, dmn_variable, to_dmn  # noqa: E402
from dishari.evaluate import evaluate  # noqa: E402

ENGINE = "http://localhost:8080/engine-rest"
RULE_PATH = ROOT / "rules" / "FIN-04.json"
OUTPUT = ROOT / "results" / "dmn_parity.csv"
_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))  # localhost only, never a proxy


# --- engine -------------------------------------------------------------------------

def _request(method: str, path: str, body: bytes | None = None, content_type: str | None = None):
    request = urllib.request.Request(ENGINE + path, data=body, method=method)
    if content_type:
        request.add_header("Content-Type", content_type)
    request.add_header("Accept", "application/json")
    try:
        with _OPENER.open(request, timeout=30) as response:
            return json.loads(response.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", "replace")
        raise SystemExit(f"Engine returned {exc.code} for {method} {path}: {detail}") from None
    except urllib.error.URLError as exc:
        raise SystemExit(f"No DMN engine at {ENGINE} ({exc.reason}). Start the container first; see README.") from None


def _multipart(fields: dict[str, str], filename: str, content: bytes) -> tuple[bytes, str]:
    boundary_text = "----dishari-dmn-parity-7f3a9c"
    parts = []
    for name, value in fields.items():
        parts.append(f'--{boundary_text}\r\nContent-Disposition: form-data; name="{name}"\r\n\r\n{value}\r\n'
                     .encode("utf-8"))
    parts.append(f'--{boundary_text}\r\nContent-Disposition: form-data; name="data"; filename="{filename}"\r\n'
                 f"Content-Type: application/xml\r\n\r\n".encode("utf-8") + content + b"\r\n")
    parts.append(f"--{boundary_text}--\r\n".encode("utf-8"))
    return b"".join(parts), f"multipart/form-data; boundary={boundary_text}"


def deploy(xml: str, filename: str) -> None:
    body, content_type = _multipart(
        {"deployment-name": "dishari-dmn-parity", "deployment-source": "dishari", "enable-duplicate-filtering": "true"},
        filename, xml.encode("utf-8"))
    _request("POST", "/deployment/create", body, content_type)


def _typed(value) -> dict:
    if value is None:
        return {"value": None, "type": "Null"}
    if type(value) is bool:
        return {"value": value, "type": "Boolean"}
    if type(value) is int:
        return {"value": value, "type": "Integer" if -2**31 <= value < 2**31 else "Long"}
    if type(value) is float:
        return {"value": value, "type": "Double"}
    return {"value": value, "type": "String"}


def engine_verdict(key: str, variables: dict) -> str:
    body = json.dumps({"variables": {name: _typed(value) for name, value in variables.items()}}).encode("utf-8")
    results = _request("POST", f"/decision-definition/key/{quote(key, safe='')}/evaluate", body, "application/json")
    if len(results) != 1 or "verdict" not in results[0]:
        raise SystemExit(f"Unexpected engine result: {results}")
    return results[0]["verdict"]["value"]


# --- applicants ---------------------------------------------------------------------

def age_on(dob: str, on: str) -> int:
    """Whole years, exactly as Dishari computes age from dob."""
    born, day = date.fromisoformat(dob), date.fromisoformat(on)
    return day.year - born.year - ((day.month, day.day) < (born.month, born.day))


def table_inputs(xml: str) -> tuple[str, list[str]]:
    root = ET.fromstring(xml.encode("utf-8"))
    names = {"d": DMN_NS}
    decision = root.find("d:decision", names)
    variables = [text.text for text in decision.findall("d:decisionTable/d:input/d:inputExpression/d:text", names)]
    return decision.get("id"), list(dict.fromkeys(variables))


def dmn_variables(facts: dict, envelope: dict, inputs: list[str]) -> dict:
    """Every table input: the fact, age computed from dob, or an explicit null when missing."""
    on = envelope.get("reference_date") or EVALUATION_DATE
    supplied = {dmn_variable(name): value for name, value in facts.items() if name != "dob"}
    if "dob" in facts:
        supplied["age"] = age_on(facts["dob"], on)
    return {name: supplied.get(name) for name in inputs}


def applicants(envelope: dict) -> list[tuple[str, str, dict]]:
    found = [(f"demo {name}", "demo", facts) for name, facts in APPLICANTS.items()]
    base = next((facts for _, _, facts in found if evaluate(facts, envelope, EVALUATION_DATE)["verdict"] == "eligible"),
                None)
    if base is None:
        return found
    on = date.fromisoformat(envelope.get("reference_date") or EVALUATION_DATE)
    leaves = []
    boundary._leaves(envelope["rule"], "rule", 0, leaves)
    for path, leaf, depth in leaves:
        if boundary._numeric_bound(leaf):
            bounds = leaf["value"] if leaf["op"] == "between" else [leaf["value"]]
            for bound in bounds:
                for step in (-1, 0, 1):
                    probe = bound + step
                    facts = boundary._facts_for(leaf, probe, on)
                    if facts is not None:
                        found.append((f"{path} {leaf['field']}={probe}", "bound", {**base, **facts}))
        elif depth % 2 == 1 or leaf["op"] == "not_in":
            pair = boundary._trigger_pair(leaf)
            if pair is None:
                continue
            for value, label in zip(pair, ("on", "off")):
                facts = boundary._facts_for(leaf, value, on)
                if facts is not None:
                    found.append((f"{path} {leaf['field']} exclusion {label}", "exclusion", {**base, **facts}))
    return found


# --- main ---------------------------------------------------------------------------

def main(rule_path: Path = RULE_PATH, output: Path = OUTPUT) -> dict:
    envelope = json.loads(rule_path.read_text(encoding="utf-8"))
    xml = to_dmn(envelope, registry.load())
    key, inputs = table_inputs(xml)
    deploy(xml, f"{envelope.get('scheme_id', 'scheme')}.dmn")

    rows, exact, contract = [], 0, 0
    for name, kind, facts in applicants(envelope):
        dishari = evaluate(facts, envelope, EVALUATION_DATE)["verdict"]
        variables = dmn_variables(facts, envelope, inputs)
        engine = engine_verdict(key, variables)
        if engine == dishari:
            match, exact = "exact", exact + 1
        elif dishari == "insufficient_data" and engine == "not_eligible":
            match, contract = "contract (missing input)", contract + 1
        else:
            match = "MISMATCH"
        rows.append({"applicant": name, "kind": kind, "facts": json.dumps(facts, sort_keys=True),
                     "dmn_inputs": json.dumps(variables, sort_keys=True), "dishari": dishari,
                     "engine": engine, "match": match})

    output.parent.mkdir(parents=True, exist_ok=True)
    with output.open("w", newline="", encoding="utf-8") as handle:
        writer = csv.DictWriter(handle, fieldnames=list(rows[0]))
        writer.writeheader()
        writer.writerows(rows)
    mismatches = len(rows) - exact - contract
    print(f"{exact}/{len(rows)} exact matches, {contract} contract matches (missing input), "
          f"{mismatches} mismatches. Written to {output.relative_to(ROOT) if output.is_relative_to(ROOT) else output}")
    for row in rows:
        if row["match"] == "MISMATCH":
            print(f"  MISMATCH {row['applicant']}: dishari={row['dishari']} engine={row['engine']}")
    return {"total": len(rows), "exact": exact, "contract": contract, "mismatches": mismatches}


if __name__ == "__main__":
    sys.exit(1 if main()["mismatches"] else 0)
