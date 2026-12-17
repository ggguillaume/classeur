import asyncio
import os

import mistralai.workflows as workflows
from mistralai.client import Mistral


async def main() -> None:
    async with Mistral(api_key=os.environ["MISTRAL_API_KEY"]) as client:
        workflow_classes = workflows.discover_all_workflows_in_package(
            "worker.workflows"
        )
        await client.run_worker(workflow_classes)


if __name__ == "__main__":
    asyncio.run(main())
