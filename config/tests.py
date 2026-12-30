"""
Tests de la configuration de production (config/settings.py).

Les réglages dépendent du .env et sont lus au démarrage : on lance donc
Django dans un processus à part, avec les variables d'un serveur, plutôt
que de modifier les réglages du processus de test.
"""

import os
import secrets
import subprocess
import sys

from django.conf import settings
from django.test import SimpleTestCase


def lancer_django(*commande, **variables):
    env = {**os.environ, **variables}
    return subprocess.run(
        [sys.executable, "manage.py", *commande],
        cwd=settings.BASE_DIR, env=env, capture_output=True, text=True,
    )


class ProductionTests(SimpleTestCase):

    def test_reglages_de_securite_complets_sans_le_mode_debug(self):
        # « check --deploy » liste ce qui manque pour la production : HTTPS,
        # cookies, HSTS, clé secrète, mode debug… Le moindre avertissement
        # fait échouer le test, y compris si un réglage est retiré plus tard.
        resultat = lancer_django(
            "check", "--deploy", "--tag", "security", "--fail-level", "WARNING",
            DJANGO_DEBUG="0",
            DJANGO_SECRET_KEY=secrets.token_urlsafe(50),
            DJANGO_ALLOWED_HOSTS="eduhub.test",
        )
        self.assertEqual(resultat.returncode, 0, resultat.stdout + resultat.stderr)

    def test_compteurs_de_debit_partages_entre_les_processus(self):
        # Hors tests, le cache est dans Redis : un cache en mémoire serait
        # propre à chaque processus de gunicorn.
        resultat = lancer_django(
            "shell", "-c",
            "from django.conf import settings; print(settings.CACHES['default']['BACKEND'])",
            DJANGO_SECRET_KEY=secrets.token_urlsafe(50),
        )
        self.assertIn("RedisCache", resultat.stdout, resultat.stderr)

    def test_demarrage_refuse_sans_cle_secrete(self):
        resultat = lancer_django("check", DJANGO_SECRET_KEY="")
        self.assertNotEqual(resultat.returncode, 0)
        self.assertIn("DJANGO_SECRET_KEY manque", resultat.stderr)
