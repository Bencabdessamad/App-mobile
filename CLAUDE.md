# CLAUDE.md — App-mobile

## Profil
**Abdessamad Bencheraik** — Ingénieur Logiciel, basé à Rabat (Maroc).

Expertise :
- Appian BPM
- Intégration API / SAP Gateway
- Microsoft Entra ID
- Java 21 / Spring Boot
- Python / FastAPI
- IA appliquée

Langue de travail : français (code, identifiants et commits en anglais ou français, mais cohérents au sein d'un même fichier).

## Architecture (monorepo)

```
App-mobile/
├── CLAUDE.md
├── .gitignore
├── backend/            # Python FastAPI + SQLite + APScheduler
│   ├── data/
│   │   └── master_cv.json   # Source de vérité des CV (adaptation dynamique)
│   └── output/              # PDF générés (ignorés par Git)
└── mobile/             # React Native Expo + TypeScript + NativeWind
```

- **/backend** : API FastAPI, persistance SQLite, tâches planifiées via APScheduler.
- **/mobile** : application Expo (React Native) en TypeScript, stylée avec NativeWind (Tailwind).
- `backend/data/master_cv.json` est la source unique pour générer des CV adaptés à chaque offre : ne jamais dupliquer son contenu ailleurs.

## Règles de code

1. **Typage strict**
   - Python : annotations de type partout, `mypy --strict` (ou équivalent) ; modèles Pydantic pour toute entrée/sortie d'API.
   - TypeScript : `"strict": true`, pas de `any` implicite, pas de `@ts-ignore` sans justification.
2. **Secrets**
   - Tous les secrets (clés API, tokens, identifiants Gmail/OAuth, etc.) vivent dans des fichiers `.env`, **jamais commités**.
   - Fournir un `.env.example` sans valeurs réelles pour documenter les variables.
   - Ne jamais afficher ni journaliser un secret.
3. **Commits Git**
   - Un commit clair à chaque étape validée, message impératif et descriptif (ex. `feat(backend): add CV adaptation endpoint`).
   - Préfixes conseillés : `feat`, `fix`, `refactor`, `docs`, `chore`, `test`.
   - Commits atomiques ; pas de fichiers générés ni de secrets.
