from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from supportsense.evaluation import run_agent_evaluation  # noqa: E402
from supportsense.language_model import language_model  # noqa: E402


def main() -> int:
    parser = argparse.ArgumentParser(description="Run SupportSense production gates.")
    parser.add_argument(
        "--output",
        default="outputs/production-eval-results.json",
        help="JSON output path",
    )
    parser.add_argument(
        "--live-model",
        action="store_true",
        help="Use the configured language model. Makes paid API calls.",
    )
    args = parser.parse_args()
    if args.live_model and not language_model.enabled:
        parser.error("--live-model needs GEMINI_API_KEY or ANTHROPIC_API_KEY")
    result = run_agent_evaluation(
        language_model=language_model if args.live_model else None
    )
    output = Path(args.output)
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text(json.dumps(result, indent=2) + "\n", encoding="utf-8")
    print(json.dumps(result["metrics"], indent=2))
    for item in result["results"]:
        if not item["passed"]:
            failed = [name for name, passed in item["checks"].items() if not passed]
            print(f"MISSED {item['case_id']}: {', '.join(failed)}")
    print(f"Evaluation {'passed' if result['passed'] else 'failed'}: {output}")
    return 0 if result["passed"] else 4


if __name__ == "__main__":
    raise SystemExit(main())
