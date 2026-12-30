FROM python:3.14-slim

WORKDIR /app

ENV PYTHONDONTWRITEBYTECODE=1
ENV PYTHONUNBUFFERED=1
# Dépendances installées hors du dossier du projet : en développement, le code
# monté depuis la machine ne les masque pas. python, gunicorn et celery en viennent.
ENV UV_PROJECT_ENVIRONMENT=/opt/venv
ENV PATH="/opt/venv/bin:$PATH"

# Bibliothèques système de WeasyPrint (rapports PDF) et polices
RUN apt-get update && apt-get install -y --no-install-recommends \
    libpango-1.0-0 libpangoft2-1.0-0 libharfbuzz-subset0 fonts-dejavu-core \
    && rm -rf /var/lib/apt/lists/*

# Installation de uv
RUN pip install --no-cache-dir uv

# Dépendances d'abord : cette étape reste en cache tant qu'elles ne changent pas
COPY pyproject.toml uv.lock ./
RUN uv sync --frozen --no-dev

# Code du projet
COPY . .

# CSS et JS de /admin/, servis par WhiteNoise. La clé n'est utilisée que pour
# cette commande ; la vraie vient du .env au démarrage.
RUN DJANGO_SECRET_KEY=construction-de-l-image python manage.py collectstatic --noinput

COPY entrypoint.sh /entrypoint.sh
RUN chmod +x /entrypoint.sh

# Le service tourne sans les droits d'administrateur du conteneur. Il n'écrit
# que dans media/ (fichiers déposés), qui lui appartient.
RUN useradd --create-home --uid 1000 eduhub \
    && mkdir -p /app/media \
    && chown eduhub:eduhub /app/media
USER eduhub

ENTRYPOINT ["/entrypoint.sh"]

CMD ["gunicorn", "config.wsgi:application"]
