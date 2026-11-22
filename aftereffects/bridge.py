"""Standalone After Effects bridge CLI supporting all R1 and R2 operations."""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

_ROOT = Path(__file__).resolve().parents[1]
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

from aftereffects.validation import validate_ae_operation
from core.bridge import DEFAULT_PORTS, ROOT, BridgeServer, Broker, ValidationError, load_token, number, text
from core.client import BridgeClient


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--port", type=int)
    parser.add_argument("--clear-unknown", action="store_true", help="Clear a wedged outcome_unknown job after inspecting After Effects.")
    parser.add_argument("--job-id", default=None, help="Optional job ID to verify when clearing outcome_unknown.")
    options = parser.parse_args(argv)
    if options.job_id is not None and not options.clear_unknown:
        parser.error("--job-id requires --clear-unknown.")
    if options.clear_unknown:
        try:
            load_token("aftereffects")
            port = DEFAULT_PORTS["aftereffects"] if options.port is None else options.port
            number(port, "port", 1, 65535, integer=True)
            if options.job_id is not None:
                text(options.job_id, "job_id")
            result = BridgeClient("aftereffects", port, validate_fn=validate_ae_operation).clear_unknown(options.job_id)
            if (
                not result.get("success")
                and result.get("error", {}).get("code") == "disconnected"
                and result.get("outcome_unknown") is False
            ):
                state_path = ROOT / ".runtime" / "aftereffects-state.json"
                result = Broker("aftereffects", state_path, validate_fn=validate_ae_operation).clear_unknown(options.job_id)
            print(json.dumps(result, ensure_ascii=False), flush=True)
            return 0 if result.get("success") else 1
        except (OSError, ValidationError) as exc:
            print(f"Error: {exc}", file=sys.stderr)
            return 2
    try:
        server = BridgeServer("aftereffects", options.port, validate_fn=validate_ae_operation)
    except (OSError, ValidationError) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 2
    print(f"aftereffects bridge listening on 127.0.0.1:{server.server_port}", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
