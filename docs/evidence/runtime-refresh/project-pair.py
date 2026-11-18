"""Print the observation for one certified ForwardDiff checkpoint pair."""

import argparse
import json
from pathlib import Path
import runpy

DIRECTORY = Path(__file__).resolve().parent
SCORER = runpy.run_path(str(DIRECTORY / "score-anvil.py"))
RELEASE = ("uuid", "name", "registry_uuid", "version", "tree")


def release(request):
    return tuple(request[key] for key in RELEASE)


def planned(row, plan_name):
    plan = json.loads((DIRECTORY / plan_name).read_bytes())
    request = row["request"]
    return row["generation"] == plan["generation"] and any(
        release(request) == release(candidate)
        and request.get("dependency_pins") == candidate.get("dependency_pins")
        for candidate in plan["rows"]
    )


def project_pair(baseline, measured):
    if (release(baseline["request"]) != release(measured["request"])
            or baseline["sha256"] == measured["sha256"]
            or not planned(baseline, "anvil-baseline.json")
            or not planned(measured, "anvil-plan.json")):
        raise ValueError("pair does not bind the same release to the checkpoint's exact plan pins")
    if any(row["warm_status"] != "verified" or not row["load"]
           or row["load"]["status"] != "verified" for row in (baseline, measured)):
        return None
    return SCORER["regression"](baseline, measured)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("baseline", type=Path)
    parser.add_argument("measured", type=Path)
    args = parser.parse_args()
    pair = [SCORER["certify"](path) for path in (args.baseline, args.measured)]
    event = project_pair(*pair)
    print(json.dumps([event] if event else [], indent=2))


if __name__ == "__main__":
    main()
