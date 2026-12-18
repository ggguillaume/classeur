import asyncio
import os
import sys
from pathlib import Path

SRC_DIR = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(SRC_DIR))


def find_project_root(start: Path) -> Path:
    for candidate in [start, *start.parents]:
        if (candidate / "pyproject.toml").exists():
            return candidate
    return start


PROJECT_ROOT = find_project_root(Path(__file__).resolve())


def load_dotenv(path: Path) -> None:
    if not path.exists():
        return
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        os.environ.setdefault(key.strip(), value.strip())


async def main() -> None:
    load_dotenv(PROJECT_ROOT / ".env")
    if not os.environ.get("MISTRAL_API_KEY"):
        raise SystemExit(
            "MISTRAL_API_KEY manquant : copiez .env.example en .env a la racine "
            "du projet, puis renseignez MISTRAL_API_KEY, DEPLOYMENT_NAME et "
            "NETWORK_SHARE_ROOT."
        )
    import mistralai.workflows as workflows
    from mistralai.client import Mistral

    async with Mistral(api_key=os.environ["MISTRAL_API_KEY"]) as client:
        workflow_classes = workflows.discover_all_workflows_in_package(
            "worker.workflows"
        )
        await client.run_worker(workflow_classes)


if __name__ == "__main__":
    asyncio.run(main())
