"""
Tâches planifiées par Celery beat (CELERY_BEAT_SCHEDULE) :
- toutes les heures : les rappels d'échéance des briefs ;
- chaque jour : les alertes de décrochage, les échéances d'abonnement, puis le
  ménage des notifications lues.

On y trouve aussi renvoyer_email, qui reprend les emails que Brevo n'a pas
pris du premier coup (voir config/emails.py).
"""

from celery import shared_task

from config.emails import envoyer_un

from .services import purger_notifications_lues


# Brevo indisponible : trois nouveaux essais, espacés d'environ 1, 2 puis 4 minutes
@shared_task(autoretry_for=(Exception,), retry_backoff=60, max_retries=3)
def renvoyer_email(email, sujet, texte, html):
    envoyer_un(email, sujet, texte, html)


@shared_task
def envoyer_rappels():
    from activites.rappels import envoyer_rappels as envoyer

    return {"rappels": envoyer()}


@shared_task
def verifier_alertes():
    from activites.decrochage import alerter_formateurs
    from tenants.abonnements import verifier_abonnements

    return {
        "decrochage": alerter_formateurs(),
        # Rappels d'échéance, puis suspension des organismes dont la grâce est passée
        "abonnements": verifier_abonnements(),
        "purgees": purger_notifications_lues(),
    }
