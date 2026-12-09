"""
Réglages de gunicorn, le serveur web du backend en production. Gunicorn lit
ce fichier tout seul au démarrage (il est dans le dossier de travail).

Les deux valeurs utiles se règlent dans le .env, sans reconstruire l'image.
"""

import os

bind = "0.0.0.0:8000"

# Nombre de processus qui traitent les requêtes en parallèle. La règle
# habituelle est 2 × cœurs + 1 ; 3 suffit pour un petit serveur.
workers = int(os.getenv("GUNICORN_WORKERS", "3"))

# Une requête qui dépasse ce délai est coupée. Les exports PDF (WeasyPrint)
# peuvent prendre plusieurs secondes : on laisse de la marge.
timeout = int(os.getenv("GUNICORN_TIMEOUT", "120"))

# Journal des requêtes sur la sortie standard, comme le reste des logs
accesslog = "-"
