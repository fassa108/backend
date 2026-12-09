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

    def test_demarrage_refuse_sans_cle_secrete(self):
        resultat = lancer_django("check", DJANGO_SECRET_KEY="")
        self.assertNotEqual(resultat.returncode, 0)
        self.assertIn("DJANGO_SECRET_KEY manque", resultat.stderr)
