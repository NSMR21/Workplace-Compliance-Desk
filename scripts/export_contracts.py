"""Publish the data contracts (D1) as JSON Schema files generated from the enforcing models.

    python scripts/export_contracts.py      # writes docs/contracts/*.schema.json
"""
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "common"))

from cdesk.schemas import CONTRACT_VERSION, AdvisoryRequest, Feedback, RunStatus  # noqa: E402

out = ROOT / "docs" / "contracts"
out.mkdir(parents=True, exist_ok=True)
for name, model in [("advisory_request", AdvisoryRequest), ("run_status", RunStatus), ("feedback", Feedback)]:
    schema = model.model_json_schema()
    schema["$id"] = f"https://compliance-desk.local/contracts/{name}/{CONTRACT_VERSION}"
    schema["x-contract-version"] = CONTRACT_VERSION
    (out / f"{name}.schema.json").write_text(json.dumps(schema, indent=2))
    print("wrote", out / f"{name}.schema.json")
