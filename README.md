# Association Village — Backend API

API REST FastAPI pour la gestion digitale d'une association villageoise.

## Stack technique

| Composant | Technologie |
|---|---|
| Framework | FastAPI 0.115 + Python 3.12 |
| Base de données | PostgreSQL 16 (SQLAlchemy async) |
| Cache / Sessions | Redis 7 |
| Migrations | Alembic |
| Auth | JWT (access + refresh tokens) |
| SMS | AfricasTalking |
| Scheduler | APScheduler (cron jobs) |
| Tests | pytest + httpx |
| CI/CD | GitHub Actions (lint + tests) · déploiement Render |

## Démarrage rapide

### 1. Prérequis
```bash
python 3.12+
docker & docker compose
poetry
```

### 2. Installation
```bash
git clone <repo>
cd association-backend

# Copie et configure les variables d'environnement
cp .env.example .env
# Édite .env avec tes valeurs (DB, JWT secret, AfricasTalking...)

# Installe les dépendances
make install

# Active les hooks Git (refuse le push de tout fichier *.env)
make install-hooks
```

### 3. Lancer l'environnement complet
```bash
# Démarre PostgreSQL + Redis
make docker-up

# Applique les migrations
make migrate

# Crée le premier admin
python -m app.infrastructure.database.seed

# Lance l'API
make dev
```

L'API est accessible sur `http://localhost:8000`
Documentation Swagger : `http://localhost:8000/api/docs`

## Structure du projet

```
app/
├── main.py                    # Point d'entrée FastAPI
├── config.py                  # Settings (source unique de vérité)
├── dependencies.py            # Dépendances globales (auth, DB)
│
├── domains/                   # Domaines métier (1 dossier = 1 responsabilité)
│   ├── auth/                  # Login, refresh, register via invitation
│   ├── members/               # CRUD membres, organigramme, invitations
│   ├── projects/              # Gestion des projets
│   ├── treasury/              # Caisse : dépôts, dépenses, historique
│   ├── contributions/         # Cotisations mensuelles par membre
│   └── notifications/         # SMS + in-app, canal abstrait (OCP)
│
├── infrastructure/
│   ├── database/              # Modèles, session, migrations Alembic
│   ├── cache/                 # Client Redis
│   ├── scheduler/             # Cron jobs (rappels cotisation)
│   └── security/              # JWT, permissions par rôle
│
└── shared/                    # Exceptions, réponses, enums transversaux
```

## Endpoints principaux

### Auth
| Méthode | Route | Description |
|---|---|---|
| POST | `/api/v1/auth/login` | Connexion (téléphone ou email) |
| POST | `/api/v1/auth/refresh` | Renouveler le token |
| POST | `/api/v1/auth/logout` | Déconnexion |
| POST | `/api/v1/auth/register` | Créer compte depuis invitation |
| GET | `/api/v1/auth/me` | Profil connecté |

### Membres
| Méthode | Route | Rôle requis |
|---|---|---|
| GET | `/api/v1/members` | Tous |
| GET | `/api/v1/members/org-chart` | Tous |
| POST | `/api/v1/members/invite` | Admin |
| PATCH | `/api/v1/members/:id/role` | Admin |
| DELETE | `/api/v1/members/:id` | Admin |

### Caisse
| Méthode | Route | Rôle requis |
|---|---|---|
| GET | `/api/v1/treasury/balance` | Tous |
| POST | `/api/v1/treasury/init` | Comptable |
| POST | `/api/v1/treasury/deposit` | Comptable |
| POST | `/api/v1/treasury/expense` | Comptable |
| GET | `/api/v1/treasury/transactions` | Tous |

### Cotisations
| Méthode | Route | Rôle requis |
|---|---|---|
| POST | `/api/v1/contributions/declare` | Membre |
| GET | `/api/v1/contributions/status` | Tous |

### Projets
| Méthode | Route | Rôle requis |
|---|---|---|
| GET | `/api/v1/projects` | Tous |
| POST | `/api/v1/projects` | Gestionnaire |
| PATCH | `/api/v1/projects/:id` | Gestionnaire |
| DELETE | `/api/v1/projects/:id` | Gestionnaire |

## Tests

```bash
make test              # Tous les tests avec couverture
make test-unit         # Tests unitaires uniquement
make test-integration  # Tests d'intégration uniquement
```

## Commandes utiles

```bash
make lint              # Ruff + mypy
make format            # Formatage automatique
make migration MSG="description de la migration"
make migrate           # Applique les migrations
```

## Flux cotisation

```
Membre → "Déclarer cotisation" → App affiche numéro Wave + montant
→ Membre envoie Wave hors app
→ Comptable reçoit et clique "Confirmer" dans app
→ Caisse incrémentée + notification SMS au membre
→ Cotisation marquée "confirmée"
```

## Variables d'environnement importantes

| Variable | Description |
|---|---|
| `DATABASE_URL` | URL PostgreSQL async (asyncpg) |
| `DATABASE_URL_SYNC` | URL PostgreSQL sync (psycopg2 / Alembic) |
| `REDIS_URL` | URL Redis (`redis://` ou `rediss://`) |
| `JWT_SECRET_KEY` | Clé secrète JWT (≥ 16 chars) |
| `ENVIRONMENT` | `development` \| `staging` \| `production` \| `test` |
| `ALLOWED_ORIGINS` | Origines CORS séparées par des virgules |
| `FRONTEND_URL` | URL publique du frontend (liens emails) |
| `AWS_S3_ENDPOINT_URL` | Endpoint R2 (`https://<account>.r2.cloudflarestorage.com`) |
| `SMTP_HOST` / `SMTP_USER` / `SMTP_PASSWORD` | Relais SMTP Brevo |
| `FIRST_ADMIN_PHONE` / `FIRST_ADMIN_EMAIL` / `FIRST_ADMIN_PASSWORD` | Seed du premier admin |

> Liste exhaustive : voir `.env.example`.

## Déploiement

### Hébergement

Déploiement sur **Render** (workspace Hobby, tous les services dans la même région).

| Service Render | Plan | Rôle |
|---|---|---|
| Web Service (runtime Docker) | Starter | API FastAPI, construite depuis le `Dockerfile` à la racine (stage `production`, dernier stage, sélectionné par défaut). |
| Render Postgres | Basic-256mb | Base principale ; branchée via l'URL **interne** (pas de paramètre SSL). |
| Render Key Value | Free | Redis volatil (refresh tokens, codes OTP, invitations). URL interne. |

### Branche déployée

`development` (auto-deploy sur push). Les PR passent d'abord par `.github/workflows/ci.yml` (ruff + pytest).

### Configuration du Web Service

- **Dockerfile** : racine du repo, aucun `--target` à préciser (le stage `production` est le dernier).
- **Health Check Path** : `/health` (racine, pas sous `/api/v1`).
- **Pre-Deploy Command** : `alembic upgrade head` (défini dans le dashboard, pas dans le Dockerfile).
- **Variables d'environnement** : à renseigner dans Environment ; se référer au tableau ci-dessus et à `.env.example`. Les trois URL de services (`DATABASE_URL`, `DATABASE_URL_SYNC`, `REDIS_URL`) viennent des services Render liés (onglet « Connect », URL interne).
- **Scaling** : une seule instance, un seul worker uvicorn (`CMD … --workers 1`) : APScheduler démarre dans le lifespan, un second worker dupliquerait les rappels.
- **PORT** : fournie automatiquement par Render (10000), lue par le `CMD` via `${PORT:-8000}`. Ne pas la définir manuellement.

### Domaines

L'API est servie sur `api.fii-misside.org` (CNAME Cloudflare, en « DNS only » le temps de la vérification du certificat Render).
