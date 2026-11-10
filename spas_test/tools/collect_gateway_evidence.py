"""Join an experiment's client trace IDs to the existing Gateway's server audit."""

import argparse
import json
import subprocess
from pathlib import Path

SCRIPT = """
import json,sys,os
from pathlib import Path
from llm.gateway.core.audit import RequestLog
ids=set(json.load(sys.stdin))
log=RequestLog(Path(os.environ['SPAS_GATEWAY_STATE_DIR']))
rows=[row for row in log.recent(1000) if row.get('request_id') in ids]
log.close()
print(json.dumps(rows,ensure_ascii=False))
"""


def collect(folder, container):
    metrics = json.loads((folder / "metrics.json").read_text())
    ids = [
        call["gateway_request_id"]
        for call in metrics.get("model_calls", [])
        if call.get("gateway_request_id")
    ]
    response = subprocess.run(
        ["docker", "exec", "-i", container, "python", "-c", SCRIPT],
        input=json.dumps(ids),
        text=True,
        capture_output=True,
        check=True,
    )
    rows = json.loads(response.stdout)
    (folder / "gateway-audit.jsonl").write_text(
        "".join(json.dumps(row, ensure_ascii=False) + "\n" for row in rows)
    )
    verification = {
        "requested_ids": ids,
        "matched_completed_ids": [
            row["request_id"] for row in rows if row.get("status") == "completed"
        ],
        "all_client_calls_confirmed_by_gateway": bool(ids)
        and all(
            any(
                row.get("request_id") == request_id and row.get("status") == "completed"
                for row in rows
            )
            for request_id in ids
        ),
    }
    (folder / "gateway-evidence.json").write_text(
        json.dumps(verification, ensure_ascii=False, indent=2) + "\n"
    )
    print(json.dumps(verification, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("report", type=Path)
    parser.add_argument("--container", default="spas-gateway-1")
    args = parser.parse_args()
    collect(args.report, args.container)
