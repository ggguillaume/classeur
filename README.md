# tri-pdf-mails

Workflow Mistral qui balaie une boîte Gmail, extrait le texte des PDF joints,
en déduit le nom du client et du cheval (appel modèle, JSON strict), classe chaque
PDF dans `<Client>/<Cheval>/` sur un dossier réseau, et archive le mail traité.
Les PDF illisibles ou à faible confiance partent dans `A-verifier/`.

## Prérequis

- **Source `gmail`** : un credential **gmail** partagé au niveau **workspace** dans
  Mistral Studio (le schedule tourne en tant que déploiement, jamais en OBO).
- **Source `imap`** : aucune configuration Studio requise — le worker se connecte
  directement en IMAP (SSL, port 993) avec `IMAP_HOST`, `IMAP_USER`,
  `IMAP_PASSWORD` (mot de passe d'application recommandé) dans `.env`.
  Choisir la source avec `MAIL_SOURCE=imap` (ou `gmail`) dans `.env`.
  En IMAP, les mails traités sont déplacés vers le dossier `Traites`
  (`IMAP_PROCESSED_FOLDER`) ; seuls les mails **non lus** de `INBOX` sont balayés.
- **Âge maximal des mails** : `MAIL_MAX_AGE_DAYS=30` dans `.env` — seuls les mails
  de moins de 30 jours sont explorés (paramètre `max_age_days` de l'entrée du
  workflow ; en Gmail : `newer_than:30d`, en IMAP : `SINCE <date>`).
- Un **secret de workspace** (ou variable d'environnement) `MISTRAL_API_KEY`.
- Le chemin du partage réseau dans `NETWORK_SHARE_ROOT`
  (ex. `\\serveur\partage\PDF` sous Windows, `/mnt/partage/PDF` sous Linux),
  lisible/écrivable par le compte qui lance le worker.
- Python 3.12+ et `uv` (Windows 11, macOS ou Linux). Le worker se lance
  directement avec `uv run python`, aucun CLI supplémentaire requis.

## Installation

```bash
cp .env.example .env   # puis renseigner MISTRAL_API_KEY, DEPLOYMENT_NAME, NETWORK_SHARE_ROOT
uv sync
```

Sous Windows 11 (PowerShell) :

```powershell
Copy-Item .env.example .env   # puis éditer .env : MISTRAL_API_KEY, DEPLOYMENT_NAME, NETWORK_SHARE_ROOT=\\serveur\partage\PDF
uv sync
```

Le fichier `.env` est lu automatiquement par `worker.py` au démarrage
(chargé dans l'environnement, y compris pour les processus des activities).

## Lancement du worker (sur le poste qui voit le partage réseau)

```bash
cd apps/worker/src
uv run python -m worker.entrypoints.worker
```

Sous Windows 11 (PowerShell) :

```powershell
cd apps\worker\src
uv run python -m worker.entrypoints.worker
```

Sous Windows 11, `DEPLOYMENT_NAME` doit être défini (dans `.env` ou via
`$env:DEPLOYMENT_NAME="tri-pdf-mails"`). Le worker enregistre le workflow
`tri-pdf-mails` et attend les exécutions. Le laisser tourner en permanence
(ex. tâche planifiée au démarrage de session).

## Planification (toutes les 15 minutes)

```bash
uv run python scripts/create_schedule.py
```

(Le script lit lui-même le `.env` à la racine du projet. Note : la valeur de
`NETWORK_SHARE_ROOT` doit être **entre guillemets** dans `.env`, ex.
`NETWORK_SHARE_ROOT="\\serveur\partage\PDF"`.)

Le schedule déclenche `tri-pdf-mails` avec
`{"max_messages": 20, "confidence_threshold": 0.8}` toutes les `PT15M`.

## Test manuel

```bash
curl -X POST https://api.mistral.ai/v1/workflows/tri-pdf-mails/execute \
  -H "Authorization: Bearer $MISTRAL_API_KEY" \
  -H "Content-Type: application/json" \
  -d '{"input": {"max_messages": 5}, "wait_for_result": true}'
```

## Tests

```bash
uv run pytest
```

## Dossiers clients : regrouper les noms proches

Le nom du client extrait est normalisé (minuscules, sans accents, mots
juridiques retirés, mots réordonnés) : « Fabrice Chappet », « Mr Ecurie
Chappet Fabrice » produisent la même clé et sont **regroupés dans le même
dossier** (le dossier existant est réutilisé).

- Alias explicites (cas litigieux) : fichier JSON pointé par
  `CLIENT_ALIASES_FILE` dans `.env`, ex. `clients_aliases.json` :
  `{"Mr Ecurie Chappet Fabrice": "Chappet Fabrice"}`
- Fusionner les dossiers déjà créés en doublon :
  ```powershell
  uv run python scripts/merge_duplicate_clients.py --root "\\192.168.0.100\travaux\PDF" --dry-run
  uv run python scripts/merge_duplicate_clients.py --root "\\192.168.0.100\travaux\PDF"
  ```

## Client vs vétérinaire

L'extraction distingue désormais les rôles : `client` = propriétaire du
cheval, `veterinaire` = praticien émetteur (champ `veterinaire`, jamais utilisé
pour le classement). Un « client » qui ressemble à un vétérinaire (Dr, clinique…)
est automatiquement envoyé en `A-verifier/`. Le type de document
(`facture`, `analyse de laboratoire`, `compte-rendu vétérinaire`…) est aussi
extrait et journalisé dans le résumé du run.

## Limites

- Charge utile d'une activity limitée à 2 Mo : en IMAP, chaque pièce jointe est
  téléchargée individuellement (BODYSTRUCTURE), donc un mail avec beaucoup de PJ
  fonctionne ; en revanche, **une seule PJ de plus de ~1,5 Mo peut échouer**.
  Un mail en erreur ne bloque pas les autres (erreur consignée, mail non
  déplacé, retenté au passage suivant).
- Un mail n'est archivé que si tous ses PDF ont été traités (classés ou en
  `A-verifier/`) ; en cas d'erreur API, le mail reste en boîte de réception et
  sera retenté au passage suivant.
- Si un fichier du même nom existe déjà, le nouveau est suffixé `-doublon`.
