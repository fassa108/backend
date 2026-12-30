# Mettre EduHub en ligne sur Oracle Cloud

Le serveur utilise les fichiers `docker-compose.yml` et `docker-compose.prod.yml`. Une seule adresse, par exemple `eduhub.duckdns.org`, sert l'application et l'API.

```
Navigateur ──HTTPS──> caddy ──/api/…──> backend ──> db, redis
                        └────le reste──> frontend
```

Seul `caddy` est ouvert sur internet (ports 80 et 443). Il obtient et renouvelle seul le certificat HTTPS.

## 1. Créer le serveur

Dans la console Oracle Cloud, créer une instance :

- image : Ubuntu, version LTS ;
- forme : `VM.Standard.A1.Flex` (processeur ARM), 2 OCPU et 12 Go de mémoire ;
- disque de démarrage : 100 Go ;
- clé SSH : télécharger la clé privée et la garder, elle seule permet de se connecter ;
- adresse IP publique : réservée, pour qu'elle ne change pas.

## 2. Ouvrir les ports 80 et 443

Il y a deux pare-feu, et il faut ouvrir les deux.

**Chez Oracle**, dans la liste de sécurité (*security list*) du sous-réseau de l'instance, ajouter deux règles entrantes (*ingress*) : source `0.0.0.0/0`, protocole TCP, ports de destination 80 et 443. Ne pas ouvrir d'autre port : le 22 (SSH) l'est déjà.

**Sur le serveur**, connecté en SSH, avant d'installer Docker :

```bash
sudo iptables -I INPUT 1 -p tcp -m multiport --dports 80,443 -j ACCEPT
sudo netfilter-persistent save
```

## 3. Relier l'adresse

Sur https://www.duckdns.org, créer un sous-domaine et lui donner l'adresse IP publique du serveur. Vérifier depuis l'ordinateur, qui doit afficher cette adresse IP :

```bash
nslookup eduhub.duckdns.org
```

À faire avant le premier démarrage : sans cela, le certificat HTTPS ne peut pas être créé.

## 4. Installer Docker et récupérer le code

Installer Docker Engine et le plugin Compose en suivant https://docs.docker.com/engine/install/ubuntu/, puis :

```bash
sudo usermod -aG docker $USER   # se déconnecter puis se reconnecter ensuite
mkdir eduhub && cd eduhub
git clone https://github.com/fassa108/backend.git
git clone https://github.com/fassa108/eduhub_fastapi.git
git clone https://github.com/fassa108/synapse_frontend.git
```

Les trois dossiers doivent rester côte à côte.

## 5. Remplir les deux fichiers .env

```bash
cd backend
cp .env.production.example .env
cp ../eduhub_fastapi/.env.example ../eduhub_fastapi/.env
chmod 600 .env ../eduhub_fastapi/.env
nano .env
nano ../eduhub_fastapi/.env
```

- Dans `backend/.env` : `DOMAINE`, puis toutes les lignes vides. Les valeurs « à générer » viennent de `openssl rand -hex 32`, une différente à chaque fois.
- Dans `eduhub_fastapi/.env` : `SERVICE_TOKEN` (la même valeur que `IA_SERVICE_TOKEN`) et `LLM_API_KEY`.

Ne pas recopier le `.env` de l'ordinateur : il est réglé pour le développement.

## 6. Démarrer

```bash
docker compose up -d --build
docker compose ps
```

La première construction prend plusieurs minutes. Le backend met ensuite environ une minute à répondre. Tous les services doivent afficher « Up ».

`COMPOSE_FILE`, dans le `.env`, choisit la configuration de production. Ne pas ajouter d'option `-f`.

## 7. Vérifier

1. Ouvrir `https://DOMAINE` : le cadenas doit s'afficher.
2. Se connecter avec le compte administrateur du `.env`.
3. Créer un organisme, déposer un fichier, l'ouvrir.
4. Demander un « mot de passe oublié » et vérifier que l'email arrive. L'adresse IP du serveur doit être autorisée dans Brevo : https://app.brevo.com/security/authorised_ips
5. Une fois le HTTPS confirmé, passer `DJANGO_HSTS_SECONDS` à `31536000`, puis `docker compose up -d`.

## Mettre à jour

GitHub ne met pas le serveur à jour tout seul. Après chaque fusion :

```bash
cd ~/eduhub
for d in backend eduhub_fastapi synapse_frontend; do git -C $d pull; done
cd backend && docker compose up -d --build
```

## Sauvegarder

Les données sont dans deux volumes Docker : `postgres_data` (la base) et `media_data` (les fichiers déposés). **Ne jamais lancer `docker compose down -v`** : l'option `-v` les efface.

Depuis `backend`, avec les services démarrés :

```bash
mkdir -p ~/sauvegardes && chmod 700 ~/sauvegardes
docker compose exec -T db sh -c 'pg_dump -U "$POSTGRES_USER" -Fc "$POSTGRES_DB"' > ~/sauvegardes/base-$(date +%F).dump
docker compose exec -T backend tar -czf - -C /app media > ~/sauvegardes/fichiers-$(date +%F).tar.gz
```

Copier ensuite ces fichiers ailleurs que sur le serveur, par exemple sur l'ordinateur avec `scp`.

## En cas de problème

| Ce qu'on voit | Où regarder |
|---|---|
| Le site ne répond pas du tout | Les deux pare-feu de l'étape 2 |
| Pas de cadenas, erreur de certificat | L'adresse de l'étape 3, puis `docker compose logs caddy` |
| La page s'affiche mais la connexion échoue | `docker compose logs backend --tail 50` |
| Les emails ne partent pas | `docker compose logs celery --tail 50` |
| Changement de `DOMAINE` sans effet | Relancer `docker compose up -d --build` : l'adresse est figée dans l'application |
