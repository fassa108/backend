"""
Génération du texte d'un rapport (Celery) : la demande pseudonymisée part
au service IA (seul Celery le joint), le texte revient en brouillon, et
l'auteur est prévenu. Service injoignable : une nouvelle tentative (le
service IA relance déjà lui-même le LLM), puis échec.

Si le worker s'arrête en pleine génération, le rapport resterait « en
cours » et on ne pourrait plus en demander un autre. Une tâche planifiée le
passe donc en échec au bout de 15 minutes ; l'auteur peut alors le relancer.
"""

import logging
from datetime import timedelta

import requests
from celery import shared_task
from django.conf import settings
from django.utils import timezone

logger = logging.getLogger(__name__)

MESSAGE_ECHEC = "La génération du rapport a échoué. Réessayez dans quelques instants."

# Une génération prend au pire 2 tentatives de 5 minutes. Passé ce délai, on
# considère que le worker s'est arrêté en route et on la met en échec.
DELAI_EXPIRATION = timedelta(minutes=15)


@shared_task(bind=True, max_retries=1, default_retry_delay=30)
def generer_rapport(self, pk):
    from notifications.models import Notification
    from notifications.services import notifier

    from .donnees import demande_ia
    from .models import Rapport
    from .texte import markdown

    rapport = Rapport.objects.select_related("promotion__formation", "apprenant").filter(
        pk=pk, statut=Rapport.Statut.EN_COURS
    ).first()
    # Supprimé entre-temps, ou déjà traité
    if rapport is None:
        return

    def terminer(statut, contenu="", erreur=""):
        rapport.statut = statut
        rapport.contenu = contenu
        rapport.erreur = erreur
        rapport.save()
        if rapport.auteur_id:
            pret = statut == Rapport.Statut.BROUILLON
            cible = rapport.donnees.get("apprenant", {}).get("nom") or rapport.promotion.nom
            notifier(
                [rapport.auteur_id],
                Notification.Type.IA,
                f"{rapport.get_type_display()} {'prêt' if pret else 'en échec'} : {cible}",
                "Relisez le brouillon avant de le valider." if pret else erreur,
                f"/rapports/{rapport.id}",
                tenant=rapport.promotion.formation.tenant_id,
            )

    try:
        reponse = requests.post(
            f"{settings.IA_URL}/generate/rapport",
            json=demande_ia(rapport),
            headers={"X-Service-Token": settings.IA_SERVICE_TOKEN},
            timeout=(5, 300),
        )
    except requests.RequestException as erreur:
        if self.request.retries < self.max_retries:
            raise self.retry(exc=erreur)
        logger.warning("Service IA injoignable pour le rapport #%s : %s", pk, erreur)
        return terminer(Rapport.Statut.ECHEC, erreur=MESSAGE_ECHEC)

    if reponse.status_code != 200:
        logger.warning("Rapport #%s refusé par le service IA : %s %s", pk, reponse.status_code, reponse.text[:300])
        return terminer(Rapport.Statut.ECHEC, erreur=MESSAGE_ECHEC)

    try:
        contenu = markdown(rapport, reponse.json())
    except Exception:
        logger.exception("Réponse illisible du service IA pour le rapport #%s", pk)
        return terminer(Rapport.Statut.ECHEC, erreur=MESSAGE_ECHEC)
    terminer(Rapport.Statut.BROUILLON, contenu=contenu)


@shared_task
def expirer_rapports_bloques():
    """Met en échec les rapports restés « en cours » au-delà du délai."""
    from .models import Rapport

    return Rapport.objects.filter(
        statut=Rapport.Statut.EN_COURS, date_modification__lt=timezone.now() - DELAI_EXPIRATION
    ).update(statut=Rapport.Statut.ECHEC, erreur=MESSAGE_ECHEC)
