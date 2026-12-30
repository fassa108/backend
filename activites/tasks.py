"""
Tâches de fond des activités (Celery).

- Emails : un email par destinataire, les adresses des autres ne sont
  jamais visibles.
- Aperçus : conversion des fichiers Office en PDF par Gotenberg.
- Analyses d'accompagnement : demandées au service IA. Une analyse restée
  « en cours » plus de 15 minutes (worker arrêté entre-temps) est passée en
  échec par une tâche planifiée, pour que le formateur puisse la redemander.
"""

import json
import logging
from datetime import timedelta

import requests
from celery import shared_task
from django.apps import apps
from django.conf import settings
from django.core.files.base import ContentFile
from django.utils import timezone

from config.emails import envoyer

logger = logging.getLogger(__name__)


@shared_task
def envoyer_email_assignation(destinataires, titre_brief, date_limite, url):
    envoyer(
        destinataires,
        sujet=f"Nouveau brief : {titre_brief}",
        titre="Un nouveau brief vous est assigné",
        lignes=[f"Brief : {titre_brief}", f"À rendre avant le {date_limite}."],
        libelle_bouton="Voir le brief",
        url=url,
    )


@shared_task
def envoyer_email_soumission(destinataires, deposant, cible, titre_brief, numero, date_depot, en_retard, url):
    lignes = [
        f"{deposant} a déposé sur le brief « {titre_brief} »"
        + (f" pour {cible}." if cible != deposant else "."),
        f"Dépôt n°{numero}, le {date_depot}.",
    ]
    if en_retard:
        lignes.append("Ce dépôt a été fait après la date limite.")
    envoyer(
        destinataires,
        sujet=f"Nouveau dépôt : {titre_brief}",
        titre="Nouveau dépôt de livrable",
        lignes=lignes,
        libelle_bouton="Voir le brief",
        url=url,
    )


@shared_task
def envoyer_email_evaluation(destinataires, titre_brief, evaluateur, nb_acquises, nb_visees, url):
    lignes = [f"{evaluateur} a évalué votre rendu du brief « {titre_brief} »."]
    if nb_visees:
        lignes.append(f"Compétences acquises : {nb_acquises} sur {nb_visees}.")
    lignes.append("Retrouvez le détail et les commentaires dans votre activité.")
    envoyer(
        destinataires,
        sujet=f"Évaluation : {titre_brief}",
        titre="Votre rendu a été évalué",
        lignes=lignes,
        libelle_bouton="Voir l'évaluation",
        url=url,
    )


@shared_task
def envoyer_email_commentaire(destinataires, auteur, titre_brief, reponse, url):
    if reponse:
        lignes = [f"{auteur} a répondu à un commentaire sur le brief « {titre_brief} »."]
    else:
        lignes = [f"{auteur} a commenté votre rendu du brief « {titre_brief} »."]
    envoyer(
        destinataires,
        sujet=f"Nouveau commentaire : {titre_brief}",
        titre="Nouveau commentaire",
        lignes=lignes,
        libelle_bouton="Lire le commentaire",
        url=url,
    )


# ─── Aperçus des fichiers Office ─────────────────────────────────────────────

MODELES_AVEC_APERCU = {"activites.ressource", "activites.fichierlivrable"}
TYPES_OFFICE = {
    "docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    "pptx": "application/vnd.openxmlformats-officedocument.presentationml.presentation",
}


@shared_task(bind=True, max_retries=3, default_retry_delay=30)
def generer_apercu(self, modele, pk):
    """
    Convertit le fichier Office d'une ressource ou d'un élément de dépôt en
    PDF (via Gotenberg) et l'enregistre comme aperçu. Gotenberg injoignable :
    trois nouvelles tentatives, puis échec.
    """
    from .models import StatutApercu

    if modele not in MODELES_AVEC_APERCU:
        return
    objet = apps.get_model(modele).objects.filter(pk=pk).first()
    # Supprimé ou déjà traité entre-temps
    if objet is None or objet.apercu_statut != StatutApercu.EN_COURS or objet.extension not in TYPES_OFFICE:
        return

    def echec(raison):
        logger.warning("Aperçu impossible pour %s #%s : %s", modele, pk, raison)
        objet.apercu_statut = StatutApercu.ECHEC
        objet.save(update_fields=["apercu_statut"])

    try:
        with objet.fichier.open("rb") as fichier:
            reponse = requests.post(
                f"{settings.GOTENBERG_URL}/forms/libreoffice/convert",
                files={"files": (f"document.{objet.extension}", fichier, TYPES_OFFICE[objet.extension])},
                # Titre du PDF : affiché par la visionneuse du navigateur
                data={"metadata": json.dumps({"Title": objet.nom_affiche})},
                timeout=(5, 120),
            )
    except FileNotFoundError:
        return echec("fichier introuvable")
    except requests.RequestException as erreur:
        if self.request.retries < self.max_retries:
            raise self.retry(exc=erreur)
        return echec(erreur)

    if reponse.status_code != 200:
        return echec(f"réponse {reponse.status_code}")
    if not reponse.content.startswith(b"%PDF-"):
        return echec("la réponse n'est pas un PDF")

    if objet.apercu:
        objet.apercu.delete(save=False)
    objet.apercu.save("apercu.pdf", ContentFile(reponse.content), save=False)
    objet.apercu_statut = StatutApercu.PRET
    objet.save(update_fields=["apercu", "apercu_statut"])


# ─── Analyse IA d'accompagnement ─────────────────────────────────────────────

MESSAGE_ECHEC_ANALYSE = "L'analyse a échoué. Réessayez dans quelques minutes."

# Une analyse prend au pire 2 tentatives de 5 minutes. Passé ce délai, on
# considère que le worker s'est arrêté en route et on la met en échec.
DELAI_EXPIRATION_ANALYSE = timedelta(minutes=15)


@shared_task(bind=True, max_retries=1, default_retry_delay=30)
def generer_analyse_accompagnement(self, pk):
    """
    Envoie la situation de l'apprenant (anonymisée) au service IA, enregistre
    l'analyse et prévient le formateur qui l'a demandée. Service injoignable :
    une nouvelle tentative (le service IA relance déjà lui-même le LLM), puis
    échec.
    """
    from notifications.models import Notification
    from notifications.services import notifier

    from .decrochage import situation
    from .models import AnalyseAccompagnement

    analyse = AnalyseAccompagnement.objects.select_related("apprenant", "promotion__formation").filter(
        pk=pk, statut=AnalyseAccompagnement.Statut.EN_COURS
    ).first()
    # Supprimée entre-temps, ou déjà traitée
    if analyse is None:
        return

    demande, signale = situation(analyse.apprenant, analyse.promotion)
    analyse.niveau = signale["niveau"] if signale else ""
    analyse.signaux = signale["signaux"] if signale else []

    def terminer(statut, contenu=None, erreur=""):
        analyse.statut = statut
        analyse.contenu = contenu
        analyse.erreur = erreur
        analyse.save()
        if analyse.demandee_par_id:
            a = analyse.apprenant
            prete = statut == AnalyseAccompagnement.Statut.PRETE
            notifier(
                [analyse.demandee_par_id],
                Notification.Type.IA,
                f"Analyse IA {'prête' if prete else 'en échec'} : {a.prenom} {a.nom}",
                "Diagnostic, suggestions et plan d'accompagnement." if prete else erreur,
                f"/progression/{a.id}",
                tenant=analyse.promotion.formation.tenant_id,
            )

    try:
        reponse = requests.post(
            f"{settings.IA_URL}/generate/accompagnement",
            json=demande,
            headers={"X-Service-Token": settings.IA_SERVICE_TOKEN},
            # Le LLM peut être lent (nouvelles tentatives côté service IA)
            timeout=(5, 300),
        )
    except requests.RequestException as erreur:
        if self.request.retries < self.max_retries:
            raise self.retry(exc=erreur)
        logger.warning("Service IA injoignable pour l'analyse #%s : %s", pk, erreur)
        return terminer(AnalyseAccompagnement.Statut.ECHEC, erreur=MESSAGE_ECHEC_ANALYSE)

    if reponse.status_code != 200:
        logger.warning("Analyse #%s refusée par le service IA : %s %s", pk, reponse.status_code, reponse.text[:300])
        return terminer(AnalyseAccompagnement.Statut.ECHEC, erreur=MESSAGE_ECHEC_ANALYSE)

    try:
        contenu = reponse.json()
    except Exception:
        logger.exception("Réponse illisible du service IA pour l'analyse #%s", pk)
        return terminer(AnalyseAccompagnement.Statut.ECHEC, erreur=MESSAGE_ECHEC_ANALYSE)
    terminer(AnalyseAccompagnement.Statut.PRETE, contenu=contenu)


@shared_task
def expirer_analyses_bloquees():
    """Met en échec les analyses restées « en cours » au-delà du délai."""
    from .models import AnalyseAccompagnement

    return AnalyseAccompagnement.objects.filter(
        statut=AnalyseAccompagnement.Statut.EN_COURS,
        date_modification__lt=timezone.now() - DELAI_EXPIRATION_ANALYSE,
    ).update(statut=AnalyseAccompagnement.Statut.ECHEC, erreur=MESSAGE_ECHEC_ANALYSE)


# ─── Rappels d'échéance (rappels.py) ─────────────────────────────────────────

@shared_task
def envoyer_email_rappel(assignation_id, apprenant_id, type_rappel):
    """
    Email de rappel d'un brief, revérifié au moment de l'envoi (il a pu être
    décalé au matin) : rien si l'apprenant a déposé entre-temps, si le brief
    ou la promotion ont changé, ou si l'échéance d'un rappel est passée.

    Un email décalé au matin attend des heures dans Redis, et Celery peut
    alors exécuter la tâche plusieurs fois. La notification du rappel garde
    donc la date d'envoi : seule la première exécution envoie l'email.
    """
    from django.utils import timezone

    from notifications.models import Notification

    from .models import Assignation
    from .rappels import RAPPEL, a_relancer, apprenants_a_relancer, cle_rappel

    assignation = (
        Assignation.objects.select_related("brief__promotion", "apprenant", "groupe")
        .filter(pk=assignation_id)
        .first()
    )
    if assignation is None or not a_relancer(assignation, type_rappel, timezone.now()):
        return
    apprenant = next((a for a in apprenants_a_relancer(assignation) if a.id == apprenant_id), None)
    if apprenant is None:
        return

    brief = assignation.brief
    # Une seule requête : si deux exécutions arrivent en même temps, une seule
    # trouve le champ encore vide et envoie l'email.
    premier_envoi = Notification.objects.filter(
        utilisateur_id=apprenant_id, cle=cle_rappel(brief.id, type_rappel), email_envoye__isnull=True
    ).update(email_envoye=timezone.now())
    if not premier_envoi:
        return

    echeance = timezone.localtime(brief.date_limite).strftime("%d/%m/%Y à %H:%M")
    if type_rappel == RAPPEL:
        sujet, titre = f"Rappel : {brief.titre}", "Pensez à déposer votre travail"
        lignes = [f"Brief : {brief.titre}", f"À rendre avant le {echeance}."]
    else:
        sujet, titre = f"Échéance dépassée : {brief.titre}", "Votre travail n'a pas encore été déposé"
        lignes = [
            f"Brief : {brief.titre}",
            f"L'échéance était le {echeance}. Déposez votre travail dès que possible.",
        ]
    envoyer(
        [apprenant.email],
        sujet=sujet,
        titre=titre,
        lignes=lignes,
        libelle_bouton="Voir le brief",
        url=f"{settings.FRONTEND_URL}/activites/{brief.id}",
    )
