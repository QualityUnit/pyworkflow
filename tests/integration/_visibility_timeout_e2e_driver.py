"""Start a run of one of the visibility-timeout E2E workflows and print its run id."""

import asyncio
import sys

import _visibility_timeout_e2e_app as e2e_app

import pyworkflow


async def _main(workflow_name: str, tag: str) -> None:
    run_id = await pyworkflow.start(getattr(e2e_app, workflow_name), tag)
    print(f"RUN_ID {run_id}")


if __name__ == "__main__":
    asyncio.run(_main(sys.argv[1], sys.argv[2]))
