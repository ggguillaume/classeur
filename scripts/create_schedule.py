import asyncio
import os

from mistralai import models
from mistralai.client import Mistral


async def main() -> None:
    async with Mistral(api_key=os.environ["MISTRAL_API_KEY"]) as client:
        response = await client.workflows.schedules.schedule_workflow_async(
            workflow_identifier="tri-pdf-mails",
            deployment_name=os.environ.get("DEPLOYMENT_NAME", "tri-pdf-mails"),
            schedule=models.ScheduleDefinition(
                input={
                    "mail_source": os.environ.get("MAIL_SOURCE", "gmail"),
                    "max_messages": 20,
                    "max_age_days": int(os.environ.get("MAIL_MAX_AGE_DAYS", "30")),
                    "confidence_threshold": 0.8,
                },
                intervals=[models.ScheduleInterval(every="PT15M")],
            ),
        )
    print(response.schedule_id)


if __name__ == "__main__":
    asyncio.run(main())
