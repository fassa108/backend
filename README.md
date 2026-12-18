# EduHub : backend

API de la plateforme EduHub, un SaaS de suivi pédagogique pour les organismes de formation : briefs, livrables, évaluation par compétences, progression des apprenants, révision et rapports assistés par IA.

Le backend est écrit en Django et Django REST Framework. Les traitements longs (emails, aperçus de documents, appels au service IA) passent par Celery. Le frontend Vue (`synapse_frontend`) et le service IA FastAPI (`eduhub_fastapi`) vivent dans deux dépôts voisins.

## Sommaire

- [Pile technique](#pile-technique)
- [Démarrer en local](#démarrer-en-local)
- [Commandes courantes](#commandes-courantes)
- [Organisation du code](#organisation-du-code)
- [Règles métier à connaître](#règles-métier-à-connaître)
- [Tâches de fond](#tâches-de-fond)
- [Configuration](#configuration)
- [Mise en production](#mise-en-production)
- [Dépannage](#dépannage)

## Pile technique

| Rôle | Outil |
|---|---|
| Langage | Python 3.14, dépendances gérées avec [uv](https://docs.astral.sh/uv/) |
| API | Django 6.1, Django REST Framework, documentation OpenAPI avec drf-spectacular |
| Authentification | JWT (simplejwt) : accès 15 minutes, rafraîchissement 7 jours avec rotation et liste noire |
| Base de données | PostgreSQL 16 |
| Tâches de fond | Celery 5 (worker + beat), Redis 7 protégé par mot de passe |
| Emails | Brevo, via django-anymail |
| Aperçu des fichiers Office | Gotenberg (LibreOffice), isolé sur un réseau sans internet |
| Exports | WeasyPrint pour les PDF, openpyxl pour les fichiers Excel |
| Paiement | PayDunya (abonnement mensuel des organismes) |
| Production | Gunicorn, WhiteNoise pour les fichiers statiques |

Tout tourne dans Docker Compose : `db`, `redis`, `backend`, `celery`, `celery-beat`, `gotenberg` et `ia` (le service IA, construit depuis `../eduhub_fastapi`).

## Démarrer en local

Il faut Docker Desktop, et les trois dépôts côte à côte dans le même dossier, parce que `docker-compose.yml` construit le service IA depuis `../eduhub_fastapi` :

```
synapse/
├── backend/            ce dépôt
├── eduhub_fastapi/     service IA
└── synapse_frontend/   interface Vue
```

1. Préparer les fichiers d'environnement :

   ```bash
   cp .env.example .env
   cp ../eduhub_fastapi/.env.example ../eduhub_fastapi/.env
   ```

   Dans `backend/.env`, remplir au minimum :

   - `DJANGO_SECRET_KEY` et `REDIS_PASSWORD` : deux valeurs aléatoires, générées avec `python -c "import secrets; print(secrets.token_urlsafe(50))"` ;
   - `DJANGO_DEBUG=1` ;
   - `DB_NAME`, `DB_USER`, `DB_PASSWORD` : ce que vous voulez, la base est créée au premier démarrage ;
   - `DJANGO_SUPERUSER_EMAIL` et `DJANGO_SUPERUSER_PASSWORD` : le compte de l'administrateur SaaS ;
   - `IA_SERVICE_TOKEN`, avec la même valeur que `SERVICE_TOKEN` dans `eduhub_fastapi/.env`.

   Sans clé Brevo, l'application fonctionne mais aucun email ne part. Sans clé Gemini (`LLM_API_KEY` côté service IA), les fonctions d'IA répondent qu'elles sont indisponibles. Sans clés PayDunya, l'inscription payante d'un organisme échoue au moment du paiement.

2. Lancer la pile :

   ```bash
   docker compose up -d --build
   ```

   En local, Docker lit aussi `docker-compose.override.yml`. Le backend tourne alors avec `runserver`, qui recharge le code à chaque modification. Le code est monté depuis la machine, et la base (port 5433) et Redis (port 6379) sont joignables depuis l'extérieur des conteneurs.

   Au démarrage, le conteneur `backend` applique les migrations et crée l'administrateur SaaS s'il n'existe pas encore.

3. Vérifier :

   - API et documentation ReDoc : http://localhost:8000/
   - Swagger : http://localhost:8000/api/docs/
   - Administration Django : http://localhost:8000/admin/, avec le compte de l'administrateur SaaS

L'interface est servie par le conteneur `frontend` sur http://localhost:5173. Elle est construite à partir du dépôt voisin `synapse_frontend`, qui doit donc se trouver à côté de ce dossier. Pour la modifier avec rechargement à chaud, voir le README de `synapse_frontend`.

## Commandes courantes

Toutes se lancent depuis ce dossier, pile démarrée.

```bash
# Journaux d'un service
docker compose logs -f backend
docker compose logs -f celery

# Tests (environ 650, une minute)
docker compose exec backend uv run python manage.py test

# Tests d'une seule application
docker compose exec backend uv run python manage.py test accounts

# Migrations après une modification de modèle
docker compose exec backend uv run python manage.py makemigrations
docker compose exec backend uv run python manage.py migrate

# Shell Django
docker compose exec backend uv run python manage.py shell

# Ajouter une dépendance (met à jour pyproject.toml et uv.lock)
uv add nom-du-paquet
docker compose up -d --build
```

Les tests utilisent une base PostgreSQL de test, créée puis supprimée à chaque lancement. Ils n'appellent ni Brevo, ni Gemini, ni PayDunya : ces appels sont simulés.

## Organisation du code

Le code est découpé en applications Django, une par domaine.

| Application | Contenu |
|---|---|
| `config` | Réglages, routes principales, configuration de Celery, mise en page commune des emails (`emails.py`) |
| `accounts` | Comptes (connexion par email), appartenance aux organismes avec un rôle, activation, mot de passe oublié, invitations à rejoindre un organisme |
| `tenants` | Organismes, demandes d'inscription, paiement PayDunya, abonnements, middleware de suspension |
| `pedagogie` | Formations, modules, compétences et niveaux, promotions, inscriptions des apprenants, groupes, formateurs d'une promotion |
| `activites` | Ressources, briefs et leurs catégories, assignations, livrables, évaluations par compétence, commentaires entre pairs, aperçus, progression, tableaux de bord, détection du décrochage |
| `revision` | Supports de révision générés par l'IA (quiz et fiches) et tentatives des apprenants |
| `notifications` | Notifications dans l'application et par email, rappels d'échéance, alertes quotidiennes |
| `assistant` | Assistant de l'apprenant : questions sur sa formation, limitées à 30 par jour |
| `rapports` | Rapports de promotion et bilans individuels rédigés par l'IA, exports PDF et Excel |

Dans chaque application, on retrouve les fichiers classiques de Django (`models.py`, `serializers.py`, `views.py`, `urls.py`, `permissions.py`, `tests.py`). La logique qui dépasse une seule requête est rangée à part : `services.py` dans `accounts`, `tasks.py` pour Celery, et dans `activites` des modules dédiés (`progression.py`, `decrochage.py`, `rappels.py`, `apercus.py`).

Les routes sont toutes sous `/api/`. Celles d'un organisme portent son identifiant, par exemple `/api/tenants/<id>/promotions/`. La documentation Swagger les liste toutes avec leurs paramètres.

### Rôles

Un même compte peut appartenir à plusieurs organismes, avec un rôle différent dans chacun (`MembreTenant`) :

- **Administrateur SaaS** : gère la plateforme (organismes, demandes d'inscription, finances). Il n'est membre d'aucun organisme.
- **Administrateur d'organisme** : gère les membres, le référentiel (formations, modules, compétences) et les promotions.
- **Formateur** : crée les briefs, évalue les livrables, suit la progression et le décrochage.
- **Apprenant** : rend ses livrables, consulte sa progression, révise avec l'IA, pose ses questions à l'assistant.

Chaque requête est filtrée par organisme : un membre ne voit que les données des organismes auxquels il appartient, et seulement ce que son rôle autorise.

## Règles métier à connaître

Ces règles sont vérifiées côté serveur et couvertes par les tests. Elles expliquent la plupart des erreurs 400 qu'on peut rencontrer.

- **Ajout d'un membre.** Une adresse inconnue crée un compte inactif, qui reçoit un lien d'activation valable 72 heures. Un compte jamais activé est rattaché directement, avec un nouveau lien. Un compte déjà actif ailleurs reçoit une invitation à accepter, valable 7 jours : il n'a aucun accès à l'organisme tant qu'il n'a pas accepté, et l'administrateur ne voit que son adresse.
- **Dernier administrateur.** Un organisme garde toujours au moins un administrateur actif : on ne peut ni suspendre le dernier, ni lui retirer son rôle.
- **Inscription.** Un apprenant n'a qu'une inscription active à la fois.
- **Compétences d'un brief.** Dans une même promotion, une compétence à un niveau donné n'est visée que par un seul brief. Deux promotions différentes peuvent viser la même compétence.
- **Assignation.** Un brief est assigné à un apprenant ou à un groupe, jamais aux deux sur la même ligne. La base le garantit par une contrainte.
- **Suspension.** Un organisme suspendu, par l'administrateur SaaS ou pour impayé, et un membre dont l'accès est suspendu reçoivent une réponse 403 avec un code (`organisme_suspendu`, `membre_suspendu` ou `abonnement_expire`). Le frontend affiche alors la page qui correspond.
- **Mot de passe.** Le réinitialiser déconnecte toutes les sessions ouvertes. Une demande sur un compte jamais activé renvoie le lien d'activation à la place.
- **Données envoyées à l'IA.** Elles sont anonymisées par Django avant l'envoi : les apprenants deviennent « Apprenant 1 », « Apprenant 2 », sans nom ni email.

## Tâches de fond

Le worker `celery` exécute les tâches envoyées par l'API : emails, aperçus, génération de quiz, de fiches et de rapports, réponses de l'assistant. Un email refusé par Brevo est réessayé trois fois, avec un délai qui s'allonge à chaque essai.

Le service `celery-beat` déclenche les tâches planifiées. Les heures sont en UTC, la même heure qu'à Dakar.

| Tâche | Fréquence | Rôle |
|---|---|---|
| `envoyer_rappels` | toutes les heures | Rappels d'échéance des briefs. La nuit, l'email attend le matin. |
| `verifier_alertes` | tous les jours à 7 h | Alertes de décrochage aux formateurs, rappels et suspensions d'abonnement, purge des notifications lues |
| `expirer_*` | toutes les 10 minutes | Passe en échec les traitements IA bloqués après un arrêt du worker, pour qu'on puisse les relancer |

## Configuration

Tout se règle dans `.env`. Le fichier `.env.example` décrit chaque variable. Les plus importantes :

| Variable | Rôle |
|---|---|
| `DJANGO_SECRET_KEY` | Obligatoire. Le backend refuse de démarrer sans elle. |
| `DJANGO_DEBUG` | `1` en local, `0` sur un serveur. À `0`, Django active le HTTPS obligatoire, les cookies sécurisés et HSTS. |
| `DJANGO_ALLOWED_HOSTS`, `DJANGO_CSRF_TRUSTED_ORIGINS` | Domaines servis par le backend |
| `CORS_ALLOWED_ORIGINS` | Adresses du frontend autorisées à appeler l'API |
| `FRONTEND_URL` | Base des liens envoyés par email (activation, invitation, mot de passe) |
| `BACKEND_URL` | Adresse publique du backend, à laquelle PayDunya renvoie le résultat du paiement |
| `REDIS_PASSWORD` | Obligatoire. Partagé par Redis, le backend et Celery. |
| `BREVO_API_KEY`, `DEFAULT_FROM_EMAIL` | Envoi des emails. L'adresse d'expéditeur doit être validée dans Brevo. |
| `IA_SERVICE_TOKEN` | Jeton partagé avec le service IA |
| `TAILLE_MAX_FICHIER_MO` | Taille maximale d'un fichier déposé. Également transmise au service IA. |
| `PAYDUNYA_*`, `PRIX_ABONNEMENT_FCFA` | Paiement : `test` pour le bac à sable, `live` en production |

Le fichier `.env` n'est jamais versionné.

Le fichier `requirements.txt` est ancien et ne sert plus. La référence, c'est `pyproject.toml` avec `uv.lock`.

## Mise en production

`docker-compose.yml` seul décrit la production : Gunicorn, aucun port de base ou de Redis ouvert, le backend écoute seulement sur `127.0.0.1:8000`, et les conteneurs redémarrent seuls.

```bash
docker compose -f docker-compose.yml up -d --build
```

L'option `-f` est indispensable. Sans elle, Docker lit aussi `docker-compose.override.yml` et repasse en mode développement.

Avant la mise en ligne :

1. Dans le `.env` du serveur : `DJANGO_DEBUG=0`, une clé secrète propre au serveur, les vrais domaines dans `DJANGO_ALLOWED_HOSTS`, `DJANGO_CSRF_TRUSTED_ORIGINS`, `CORS_ALLOWED_ORIGINS`, `FRONTEND_URL` et `BACKEND_URL`.
2. Placer un serveur web devant le backend (nginx, ou celui de l'hébergeur). Il assure le HTTPS, transmet l'en-tête `X-Forwarded-Proto`, et limite la taille des envois un peu au-dessus de `TAILLE_MAX_FICHIER_MO` (avec nginx, `client_max_body_size`).
3. Vérifier la configuration :

   ```bash
   docker compose -f docker-compose.yml exec backend python manage.py check --deploy
   ```

4. Une fois le HTTPS confirmé, passer `DJANGO_HSTS_SECONDS` de 3600 à 31536000.
5. Autoriser l'adresse IP du serveur dans Brevo (voir [Dépannage](#dépannage)). Passer PayDunya en `live` avec les clés de production.
6. Prévoir la sauvegarde des volumes `postgres_data` (la base) et `media_data` (les fichiers déposés).

Le conteneur tourne sous un utilisateur sans droits d'administration (`eduhub`). Les fichiers statiques de l'administration Django sont servis par WhiteNoise.

## Dépannage

**Les emails ne partent plus.** Regarder `docker compose logs celery`. Si on y lit `Brevo API response 401` avec « unrecognised IP address », la clé est bonne mais l'adresse IP de la connexion n'est pas autorisée dans Brevo. Il faut l'ajouter sur https://app.brevo.com/security/authorised_ips. Sur une box internet, cette adresse change de temps en temps.

**« DJANGO_SECRET_KEY manque dans le .env » au démarrage.** Le `.env` est absent, ou la variable est vide.

**« REDIS_PASSWORD manque dans le .env ».** Même cause, pour Redis.

**Un quiz, une fiche ou un rapport reste « en cours ».** Le worker s'est probablement arrêté pendant le traitement. Au bout de quelques minutes, la tâche `expirer_*` le passe en échec et on peut relancer. Vérifier aussi que le service `ia` tourne (`docker compose ps`) et que les deux jetons sont identiques.

**Les aperçus de documents Word ou PowerPoint ne s'affichent pas.** Vérifier que `gotenberg` tourne et que `APERCU_OFFICE_ACTIF=1`.

**Dépendances Python désynchronisées en local** après un `git pull` qui modifie `pyproject.toml` : `docker compose up -d --build`.
