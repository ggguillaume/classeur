import argparse
import os
import shutil
import sys
from pathlib import Path

sys.path.insert(
    0, str(Path(__file__).resolve().parents[1] / "apps/worker/src")
)
from worker.workflows import rules


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Regroupe les dossiers clients de nom proche dans un dossier canonique."
    )
    parser.add_argument("--root", required=True, help="Racine du dossier PDF (UNC ou local)")
    parser.add_argument(
        "--aliases",
        default=os.environ.get("CLIENT_ALIASES_FILE", ""),
        help="Fichier JSON d'alias (variante -> nom canonique)",
    )
    parser.add_argument("--dry-run", action="store_true", help="N'affiche que les fusions prévues")
    args = parser.parse_args()

    root = Path(rules.normalize_unc_root(args.root))
    aliases = rules.load_aliases(args.aliases)
    groups: dict[str, list[str]] = {}
    for entry in sorted(os.listdir(root)):
        if (root / entry).is_dir():
            groups.setdefault(rules.normalize_client_key(entry), []).append(entry)

    for key, names in sorted(groups.items()):
        if not key or len(names) < 2:
            continue
        canonical = aliases.get(key, names[0])
        if canonical not in names:
            print(f"IGNORE {names} : canonique {canonical!r} absent du dossier")
            continue
        for other in names:
            if other == canonical:
                continue
            print(f"{'[dry-run] ' if args.dry_run else ''}fusion : {other} -> {canonical}")
            if args.dry_run:
                continue
            src = root / other
            for item in os.listdir(src):
                shutil.move(str(src / item), str(root / canonical / item))
            os.rmdir(src)


if __name__ == "__main__":
    main()
