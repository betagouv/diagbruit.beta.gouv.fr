"""Run a Dagster job to completion, in-process, against the configured instance.

    uv run python run_job.py <job_name> [partition_key]

Unlike ci_ingest.py (which uses an ephemeral instance), this records the run to
the DAGSTER_HOME-configured storage (the metadata Postgres addon) so it appears
in the web UI. Blocks until the run finishes and exits non-zero on failure, so
it is safe to invoke from a one-off `scalingo run` container:

    scalingo --app diag-bruit-dagster run \
        -e DB_HOST=<target> -e DB_NAME=<target> ... \
        python run_job.py agglo_ingest_job 033

`--op-config '<json>'` passes the same config to every op of the job (for
single-op jobs, that op's config), e.g.:

    python run_job.py noisezone_alerts_promote_job --op-config '{"dry_run": false}'

For relaunching a whole domain (or everything) end-to-end including dbt, prefer
run_pipelines.py — this script runs a single named job for one partition.
"""

import argparse
import json
import os
from pathlib import Path

from dotenv import load_dotenv

load_dotenv(Path(__file__).parent / ".env", override=False)

from dagster import DagsterInstance  

import dagster_project.definitions as definitions_module 


def main() -> int:
    parser = argparse.ArgumentParser(description="Run a Dagster job in-process.")
    parser.add_argument("job_name")
    parser.add_argument("partition_key", nargs="?", default=None)
    parser.add_argument(
        "--op-config",
        default=None,
        help="JSON object given as config to every op of the job",
    )
    args = parser.parse_args()

    job_name = args.job_name
    partition_key = args.partition_key

    op_config = None
    if args.op_config is not None:
        try:
            op_config = json.loads(args.op_config)
        except json.JSONDecodeError as err:
            print(f"--op-config is not valid JSON: {err}")
            return 2
        if not isinstance(op_config, dict):
            print("--op-config must be a JSON object")
            return 2

    if not os.getenv("DAGSTER_HOME"):
        print(
            "DAGSTER_HOME is not set: set it in dagster/.env to the absolute path "
            "of the dagster/ folder (it holds dagster.yaml), or export it."
        )
        return 2

    defs = definitions_module.defs
    defs = defs() if callable(defs) else defs
    job = defs.resolve_job_def(job_name)

    run_config = None
    if op_config is not None:
        run_config = {
            "ops": {node.name: {"config": op_config} for node in job.graph.nodes}
        }

    print(f"→ Executing job '{job_name}'"
          + (f" for partition '{partition_key}'" if partition_key else "")
          + " in-process…")
    result = job.execute_in_process(
        run_config=run_config,
        partition_key=partition_key,
        instance=DagsterInstance.get(),
        raise_on_error=False,
    )

    if not result.success:
        print("❌ Run failed. Failed steps:")
        for event in result.get_step_failure_events():
            error = getattr(event.event_specific_data, "error", None)
            message = error.to_string() if error is not None else "<no error info>"
            print(f"  • {event.step_key}:\n{message}")
        return 1

    print("✅ Run success.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
