"""
Tests du module accounts.

Couvre :
- Connexion (message unique, email insensible à la casse, statut des organismes)
- Normalisation et unicité des emails
- Activation et réinitialisation (règles de mot de passe, durée du lien,
  sessions révoquées, invitation renvoyée à un compte jamais activé)
- Gestion des membres (doublon, admin SaaS exclu, dernier admin,
  changement de rôle)
- Limitation de débit
- Gabarit des emails (logo, bouton, échappement) et nouvel essai quand
  Brevo refuse un envoi
"""

from datetime import date, timedelta
from unittest.mock import patch

from django.conf import settings
from django.core import mail
from django.core.cache import cache
from django.db import IntegrityError
from django.test import SimpleTestCase, override_settings
from django.utils import timezone
from rest_framework import status
from rest_framework.test import APITestCase
from rest_framework_simplejwt.tokens import RefreshToken

from config.emails import BLEU, envoyer, mise_en_page
from pedagogie.models import FormateurPromotion, Formation, InscriptionPromotion, Promotion
from tenants.models import Tenant
from .models import AccountActivationToken, InvitationOrganisme, MembreTenant, Utilisateur
from .tasks import envoyer_email_activation


MOT_DE_PASSE_SOLIDE = "Tr3s-Solide-Passe!"


class AccountsBaseTestCase(APITestCase):
    def setUp(self):
        # Les compteurs de limitation de débit sont stockés en cache.
        cache.clear()

        self.tenant = Tenant.objects.create(nom="Organisme Alpha")

        self.admin_saas = self.creer_utilisateur("saas@test.com", est_admin_saas=True)
        self.admin = self.creer_membre("admin@test.com", MembreTenant.Role.ADMINISTRATEUR)
        self.formateur = self.creer_membre("formateur@test.com", MembreTenant.Role.FORMATEUR)
        self.apprenant = self.creer_membre("apprenant@test.com", MembreTenant.Role.APPRENANT)

        self.url_membres = f"/api/accounts/tenants/{self.tenant.id}/membres/"

    def creer_utilisateur(self, email, actif=True, **extra):
        return Utilisateur.objects.create_user(
            email=email, password=MOT_DE_PASSE_SOLIDE,
            nom="Nom", prenom="Prenom", actif=actif, **extra,
        )

    def creer_membre(self, email, role, tenant=None, actif=True):
        utilisateur = self.creer_utilisateur(email)
        MembreTenant.objects.create(
            utilisateur=utilisateur, tenant=tenant or self.tenant,
            role=role, actif=actif,
        )
        return utilisateur

    def membre(self, utilisateur):
        return MembreTenant.objects.get(utilisateur=utilisateur, tenant=self.tenant)


# ─── Connexion ────────────────────────────────────────────────────────────────

class ConnexionTests(AccountsBaseTestCase):
    url = "/api/accounts/connexion/"

    def test_connexion_reussie_retourne_tenants_avec_statut(self):
        r = self.client.post(self.url, {"email": "admin@test.com", "password": MOT_DE_PASSE_SOLIDE})
        self.assertEqual(r.status_code, status.HTTP_200_OK)
        self.assertIn("access", r.data)
        self.assertEqual(r.data["tenants"], [{
            "id": self.tenant.id, "nom": self.tenant.nom, "code": self.tenant.code,
            "role": "ADMINISTRATEUR", "statut": True, "actif": True,
        }])

    def test_connexion_retourne_les_acces_suspendus(self):
        membre = self.membre(self.formateur)
        membre.actif = False
        membre.save()
        r = self.client.post(self.url, {"email": "formateur@test.com", "password": MOT_DE_PASSE_SOLIDE})
        self.assertEqual(r.status_code, status.HTTP_200_OK)
        self.assertEqual(len(r.data["tenants"]), 1)
        self.assertFalse(r.data["tenants"][0]["actif"])

    def test_connexion_organisme_suspendu_autorisee(self):
        self.tenant.statut = False
        self.tenant.save()
        r = self.client.post(self.url, {"email": "admin@test.com", "password": MOT_DE_PASSE_SOLIDE})
        self.assertEqual(r.status_code, status.HTTP_200_OK)
        self.assertFalse(r.data["tenants"][0]["statut"])

    def test_connexion_email_insensible_a_la_casse(self):
        r = self.client.post(self.url, {"email": "ADMIN@Test.com", "password": MOT_DE_PASSE_SOLIDE})
        self.assertEqual(r.status_code, status.HTTP_200_OK)

    def test_mauvais_mot_de_passe_et_compte_inactif_meme_message(self):
        self.creer_utilisateur("inactif@test.com", actif=False)

        r_faux = self.client.post(self.url, {"email": "admin@test.com", "password": "faux"})
        r_inactif = self.client.post(self.url, {"email": "inactif@test.com", "password": MOT_DE_PASSE_SOLIDE})
        r_inconnu = self.client.post(self.url, {"email": "inconnu@test.com", "password": "faux"})

        for r in (r_faux, r_inactif, r_inconnu):
            self.assertEqual(r.status_code, status.HTTP_401_UNAUTHORIZED)
            self.assertEqual(str(r.data["detail"]), "Email ou mot de passe incorrect.")

    def test_limitation_de_debit(self):
        for _ in range(10):
            self.client.post(self.url, {"email": "admin@test.com", "password": "faux"})
        r = self.client.post(self.url, {"email": "admin@test.com", "password": "faux"})
        self.assertEqual(r.status_code, status.HTTP_429_TOO_MANY_REQUESTS)

    def essayer_depuis(self, x_forwarded_for):
        return self.client.post(
            self.url, {"email": "admin@test.com", "password": "faux"},
            headers={"x-forwarded-for": x_forwarded_for},
        )

    def test_limitation_de_debit_non_contournable_par_une_fausse_adresse(self):
        # Le visiteur invente une adresse à chaque essai ; nginx ajoute la vraie
        # à la fin de l'en-tête. Seule cette dernière doit compter.
        for i in range(10):
            r = self.essayer_depuis(f"10.0.0.{i}, 41.82.0.1")
            self.assertEqual(r.status_code, status.HTTP_401_UNAUTHORIZED)
        r = self.essayer_depuis("10.0.0.99, 41.82.0.1")
        self.assertEqual(r.status_code, status.HTTP_429_TOO_MANY_REQUESTS)

    def test_limitation_de_debit_separee_par_visiteur(self):
        for _ in range(11):
            r = self.essayer_depuis("41.82.0.1")
        self.assertEqual(r.status_code, status.HTTP_429_TOO_MANY_REQUESTS)
        r = self.essayer_depuis("41.82.0.2")
        self.assertEqual(r.status_code, status.HTTP_401_UNAUTHORIZED)


# ─── Emails ───────────────────────────────────────────────────────────────────

class EmailTests(AccountsBaseTestCase):
    def test_email_stocke_en_minuscules(self):
        u = Utilisateur.objects.create_user(email="Awa.Diop@Exemple.COM", nom="D", prenom="A")
        self.assertEqual(u.email, "awa.diop@exemple.com")

    def test_email_unique_insensible_a_la_casse(self):
        # Contourne la normalisation du manager pour tester la contrainte BDD.
        with self.assertRaises(IntegrityError):
            Utilisateur.objects.create(email="ADMIN@test.com", nom="N", prenom="P")


# ─── Activation ───────────────────────────────────────────────────────────────

class ActivationTests(AccountsBaseTestCase):
    url = "/api/accounts/activation/"

    def setUp(self):
        super().setUp()
        self.invite = Utilisateur.objects.create_user(email="invite@test.com", nom="Diop", prenom="Awa")
        self.token = AccountActivationToken.objects.create(
            utilisateur=self.invite,
            date_expiration=timezone.now() + timedelta(hours=2),
        )

    def activer(self, password):
        return self.client.post(self.url, {
            "token": str(self.token.token), "password": password, "password_confirm": password,
        })

    def test_mot_de_passe_trop_courant_refuse(self):
        r = self.activer("password")
        self.assertEqual(r.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("password", r.data)
        self.invite.refresh_from_db()
        self.assertFalse(self.invite.actif)

    def test_mot_de_passe_numerique_refuse(self):
        r = self.activer("48291736")
        self.assertEqual(r.status_code, status.HTTP_400_BAD_REQUEST)

    def test_activation_reussie(self):
        r = self.activer(MOT_DE_PASSE_SOLIDE)
        self.assertEqual(r.status_code, status.HTTP_200_OK)
        self.invite.refresh_from_db()
        self.assertTrue(self.invite.actif)

    def test_jeton_mal_forme_400(self):
        # Lien tronqué : refus propre, pas d'erreur serveur
        r = self.client.post(self.url, {
            "token": "pas-un-uuid", "password": MOT_DE_PASSE_SOLIDE, "password_confirm": MOT_DE_PASSE_SOLIDE,
        })
        self.assertEqual(r.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(r.data, ["Le lien d'activation est invalide."])

    def test_lien_d_invitation_valable_72_heures(self):
        self.client.force_authenticate(self.admin)
        with self.captureOnCommitCallbacks(), patch("accounts.services.envoyer_email_activation.delay"):
            self.client.post(self.url_membres, {"email": "nouveau@test.com", "nom": "N", "prenom": "P", "role": "APPRENANT"})
        jeton = AccountActivationToken.objects.get(utilisateur__email="nouveau@test.com")
        duree = jeton.date_expiration - timezone.now()
        self.assertGreater(duree, timedelta(hours=71, minutes=59))
        self.assertLessEqual(duree, timedelta(hours=72))


# ─── Réinitialisation du mot de passe ─────────────────────────────────────────

@patch("accounts.services.envoyer_email_reset_password.delay")
class ResetPasswordTests(AccountsBaseTestCase):
    url_demande = "/api/accounts/password-reset/"
    url_confirm = "/api/accounts/password-reset/confirm/"

    def test_lien_valable_2_heures(self, _delay):
        self.assertEqual(settings.PASSWORD_RESET_TIMEOUT, 2 * 60 * 60)

    def test_demande_email_insensible_a_la_casse(self, delay):
        r = self.client.post(self.url_demande, {"email": "Admin@TEST.com"})
        self.assertEqual(r.status_code, status.HTTP_200_OK)
        delay.assert_called_once()
        self.assertEqual(delay.call_args.args[0], "admin@test.com")

    def test_demande_email_inconnu_meme_reponse(self, delay):
        r = self.client.post(self.url_demande, {"email": "inconnu@test.com"})
        self.assertEqual(r.status_code, status.HTTP_200_OK)
        delay.assert_not_called()

    def test_compte_jamais_active_recoit_une_invitation(self, delay):
        inactif = self.creer_utilisateur("nouveau@test.com", actif=False)
        # Le patch englobe la capture : l'email part au commit, à la sortie du bloc
        with patch("accounts.services.envoyer_email_activation.delay") as activation,                 self.captureOnCommitCallbacks(execute=True):
            r = self.client.post(self.url_demande, {"email": "nouveau@test.com"})
        # Même réponse qu'un compte actif, mais c'est le lien d'activation qui part
        self.assertEqual(r.status_code, status.HTTP_200_OK)
        delay.assert_not_called()
        activation.assert_called_once()
        self.assertEqual(activation.call_args.args[0], "nouveau@test.com")
        self.assertTrue(AccountActivationToken.objects.filter(utilisateur=inactif, utilise=False).exists())

    def _lien(self, delay):
        self.client.post(self.url_demande, {"email": "admin@test.com"})
        uid, token = delay.call_args.args[1].rstrip("/").split("/")[-2:]
        return uid, token

    def test_confirmation_mot_de_passe_faible_refuse(self, delay):
        uid, token = self._lien(delay)
        r = self.client.post(self.url_confirm, {
            "uid": uid, "token": token, "password": "password", "password_confirm": "password",
        })
        self.assertEqual(r.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("password", r.data)

    def test_confirmation_reussie(self, delay):
        uid, token = self._lien(delay)
        nouveau = "Nouveau-Passe-2026!"
        r = self.client.post(self.url_confirm, {
            "uid": uid, "token": token, "password": nouveau, "password_confirm": nouveau,
        })
        self.assertEqual(r.status_code, status.HTTP_200_OK)
        self.admin.refresh_from_db()
        self.assertTrue(self.admin.check_password(nouveau))

    def test_reinitialisation_revoque_les_sessions_ouvertes(self, delay):
        # Session ouverte avant le reset (ex. : appareil volé)
        connexion = self.client.post(
            "/api/accounts/connexion/", {"email": "admin@test.com", "password": MOT_DE_PASSE_SOLIDE}
        )
        refresh = connexion.data["refresh"]

        uid, token = self._lien(delay)
        nouveau = "Nouveau-Passe-2026!"
        self.client.post(self.url_confirm, {
            "uid": uid, "token": token, "password": nouveau, "password_confirm": nouveau,
        })

        r = self.client.post("/api/accounts/refresh/", {"refresh": refresh})
        self.assertEqual(r.status_code, status.HTTP_401_UNAUTHORIZED)


# ─── Gestion des membres ──────────────────────────────────────────────────────

class AjoutMembreTests(AccountsBaseTestCase):
    def test_admin_saas_ne_gere_pas_les_membres(self):
        self.client.force_authenticate(self.admin_saas)
        self.assertEqual(self.client.get(self.url_membres).status_code, status.HTTP_403_FORBIDDEN)
        r = self.client.post(self.url_membres, {"email": "x@test.com", "nom": "N", "prenom": "P", "role": "FORMATEUR"})
        self.assertEqual(r.status_code, status.HTTP_403_FORBIDDEN)

    def test_formateur_ne_gere_pas_les_membres(self):
        self.client.force_authenticate(self.formateur)
        self.assertEqual(self.client.get(self.url_membres).status_code, status.HTTP_403_FORBIDDEN)

    @patch("accounts.services.envoyer_email_activation.delay")
    def test_genre_facultatif_a_l_ajout(self, _):
        self.client.force_authenticate(self.admin)
        r = self.client.post(self.url_membres, {"email": "awa@test.com", "nom": "N", "prenom": "Awa", "role": "APPRENANT", "genre": "F"})
        self.assertEqual(r.status_code, status.HTTP_201_CREATED)
        self.assertEqual(Utilisateur.objects.get(email="awa@test.com").genre, "F")
        r = self.client.post(self.url_membres, {"email": "sans@test.com", "nom": "N", "prenom": "P", "role": "APPRENANT"})
        self.assertEqual(Utilisateur.objects.get(email="sans@test.com").genre, "")

    def test_ajout_membre_deja_present_400(self):
        self.client.force_authenticate(self.admin)
        r = self.client.post(self.url_membres, {"email": "Apprenant@Test.com", "role": "FORMATEUR"})
        self.assertEqual(r.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("email", r.data)

    def test_double_clic_ajout_compte_existant(self):
        from .services import AccountService

        # Compte jamais activé : il est rattaché directement (pas d'invitation à accepter).
        awa = self.creer_utilisateur("awa@test.com", actif=False)
        ajouter = AccountService.ajouter_membre_existant

        def premier_clic_deja_enregistre(**kwargs):
            MembreTenant.objects.create(utilisateur=awa, tenant=self.tenant, role="APPRENANT")
            return ajouter(**kwargs)

        self.client.force_authenticate(self.admin)
        with patch("accounts.views.AccountService.ajouter_membre_existant", side_effect=premier_clic_deja_enregistre),                 patch("accounts.services.envoyer_email_activation.delay"):
            r = self.client.post(self.url_membres, {"email": "awa@test.com", "role": "APPRENANT"})
        self.assertEqual(r.status_code, status.HTTP_400_BAD_REQUEST)
        # Un message clair au lieu d'une erreur 500
        self.assertIn("appartient déjà", str(r.data["email"]))

    def test_double_clic_ajout_nouvelle_personne(self):
        from .services import AccountService

        inviter = AccountService.inviter_utilisateur

        def premier_clic_deja_enregistre(**kwargs):
            inviter(**kwargs)
            return inviter(**kwargs)

        self.client.force_authenticate(self.admin)
        with patch("accounts.views.AccountService.inviter_utilisateur", side_effect=premier_clic_deja_enregistre),                 patch("accounts.services.envoyer_email_activation.delay"):
            r = self.client.post(self.url_membres, {
                "email": "moussa@test.com", "nom": "N", "prenom": "P", "role": "APPRENANT",
            })
        self.assertEqual(r.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("appartient déjà", str(r.data["email"]))

    def test_ajout_utilisateur_existant_autre_organisme_casse_differente(self):
        autre = Tenant.objects.create(nom="Organisme Beta")
        self.creer_membre("awa@test.com", MembreTenant.Role.APPRENANT, tenant=autre)

        self.client.force_authenticate(self.admin)
        r = self.client.post(self.url_membres, {"email": "AWA@test.com", "role": "APPRENANT"})

        self.assertEqual(r.status_code, status.HTTP_201_CREATED)
        self.assertEqual(Utilisateur.objects.filter(email__iexact="awa@test.com").count(), 1)

    def test_admin_peut_ajouter_un_autre_admin(self):
        self.client.force_authenticate(self.admin)
        with self.captureOnCommitCallbacks(), patch("accounts.services.envoyer_email_activation.delay"):
            r = self.client.post(self.url_membres, {
                "email": "admin2@test.com", "nom": "N", "prenom": "P", "role": "ADMINISTRATEUR",
            })
        self.assertEqual(r.status_code, status.HTTP_201_CREATED)
        self.assertEqual(r.data["role"], "ADMINISTRATEUR")

    def test_prenom_et_nom_manquants_signales_ensemble(self):
        self.client.force_authenticate(self.admin)
        r = self.client.post(self.url_membres, {"email": "nouveau@test.com", "role": "APPRENANT"})
        self.assertEqual(r.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("prenom", r.data)
        self.assertIn("nom", r.data)

    def test_adresse_admin_saas_refusee(self):
        self.client.force_authenticate(self.admin)
        r = self.client.post(self.url_membres, {"email": "SAAS@test.com", "role": "FORMATEUR"})
        self.assertEqual(r.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("email", r.data)
        self.assertFalse(MembreTenant.objects.filter(utilisateur=self.admin_saas).exists())

    @patch("accounts.services.envoyer_email_invitation_organisme.delay")
    @patch("accounts.services.envoyer_email_activation.delay")
    def test_invitation_envoyee_selon_le_compte(self, delay, _):
        autre = Tenant.objects.create(nom="Organisme Beta")
        self.creer_membre("actif@test.com", MembreTenant.Role.APPRENANT, tenant=autre)
        inactif = self.creer_utilisateur("inactif@test.com", actif=False)
        AccountActivationToken.objects.create(utilisateur=inactif, date_expiration=timezone.now())

        self.client.force_authenticate(self.admin)
        with self.captureOnCommitCallbacks(execute=True):
            nouveau = self.client.post(self.url_membres, {
                "email": "nouveau@test.com", "nom": "N", "prenom": "P", "role": "APPRENANT",
            })
            existant = self.client.post(self.url_membres, {"email": "actif@test.com", "role": "APPRENANT"})
            jamais_active = self.client.post(self.url_membres, {"email": "inactif@test.com", "role": "FORMATEUR"})

        self.assertTrue(nouveau.data["invitation_envoyee"])
        # Compte actif : invitation à accepter, pas d'accès direct
        self.assertTrue(existant.data["en_attente_acceptation"])
        self.assertFalse(MembreTenant.objects.filter(utilisateur__email="actif@test.com", tenant=self.tenant).exists())
        self.assertTrue(jamais_active.data["invitation_envoyee"])
        self.assertEqual(
            [c.args[0] for c in delay.call_args_list], ["nouveau@test.com", "inactif@test.com"],
        )
        self.assertEqual(AccountActivationToken.objects.filter(utilisateur=inactif, utilise=False).count(), 1)


@patch("accounts.services.envoyer_email_activation.delay")
class RenvoiInvitationTests(AccountsBaseTestCase):
    def setUp(self):
        super().setUp()
        self.invite = self.creer_utilisateur("invite@test.com", actif=False)
        MembreTenant.objects.create(utilisateur=self.invite, tenant=self.tenant, role=MembreTenant.Role.APPRENANT)
        self.ancien = AccountActivationToken.objects.create(
            utilisateur=self.invite, date_expiration=timezone.now() - timedelta(hours=1),
        )

    def url(self, utilisateur):
        return f"{self.url_membres}{self.membre(utilisateur).id}/renvoyer-invitation/"

    def renvoyer(self, utilisateur):
        with self.captureOnCommitCallbacks(execute=True):
            return self.client.post(self.url(utilisateur))

    def test_nouveau_lien_et_ancien_invalide(self, delay):
        self.client.force_authenticate(self.admin)
        r = self.renvoyer(self.invite)
        self.assertEqual(r.status_code, status.HTTP_200_OK)
        delay.assert_called_once()
        self.assertEqual(delay.call_args.args[0], "invite@test.com")
        self.ancien.refresh_from_db()
        self.assertTrue(self.ancien.utilise)
        nouveau = AccountActivationToken.objects.get(utilisateur=self.invite, utilise=False)
        self.assertGreater(nouveau.date_expiration, timezone.now())

    def test_compte_deja_active_refuse(self, delay):
        self.client.force_authenticate(self.admin)
        r = self.renvoyer(self.apprenant)
        self.assertEqual(r.status_code, status.HTTP_400_BAD_REQUEST)
        delay.assert_not_called()

    def test_reserve_a_l_admin_de_l_organisme(self, delay):
        self.client.force_authenticate(self.formateur)
        self.assertEqual(self.renvoyer(self.invite).status_code, status.HTTP_403_FORBIDDEN)

        autre = Tenant.objects.create(nom="Organisme Beta")
        admin_beta = self.creer_membre("admin.beta@test.com", MembreTenant.Role.ADMINISTRATEUR, tenant=autre)
        self.client.force_authenticate(admin_beta)
        r = self.client.post(f"/api/accounts/tenants/{autre.id}/membres/{self.membre(self.invite).id}/renvoyer-invitation/")
        self.assertEqual(r.status_code, status.HTTP_404_NOT_FOUND)
        delay.assert_not_called()

    def test_limite_par_membre(self, delay):
        self.client.force_authenticate(self.admin)
        for _ in range(5):
            self.assertEqual(self.renvoyer(self.invite).status_code, status.HTTP_200_OK)
        self.assertEqual(self.renvoyer(self.invite).status_code, status.HTTP_429_TOO_MANY_REQUESTS)


class ModificationMembreTests(AccountsBaseTestCase):
    def setUp(self):
        super().setUp()
        self.client.force_authenticate(self.admin)
        formation = Formation.objects.create(tenant=self.tenant, nom="Dev Web")
        self.promotion = Promotion.objects.create(formation=formation, nom="P1", date_debut=date(2026, 1, 1))

    def patch_membre(self, utilisateur, data):
        return self.client.patch(f"{self.url_membres}{self.membre(utilisateur).id}/", data)

    def test_genre_modifiable_par_l_admin(self):
        r = self.patch_membre(self.apprenant, {"utilisateur_genre": "F"})
        self.assertEqual(r.status_code, status.HTTP_200_OK)
        self.assertEqual(r.data["utilisateur_genre"], "F")
        self.apprenant.refresh_from_db()
        self.assertEqual(self.apprenant.genre, "F")
        self.assertEqual(self.patch_membre(self.apprenant, {"utilisateur_genre": "X"}).status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(self.patch_membre(self.apprenant, {"utilisateur_genre": ""}).data["utilisateur_genre"], "")

    def test_dernier_admin_ne_peut_pas_perdre_son_role(self):
        r = self.patch_membre(self.admin, {"role": "FORMATEUR"})
        self.assertEqual(r.status_code, status.HTTP_400_BAD_REQUEST)

    def test_dernier_admin_ne_peut_pas_etre_desactive(self):
        r = self.patch_membre(self.admin, {"actif": False})
        self.assertEqual(r.status_code, status.HTTP_400_BAD_REQUEST)

    def test_admin_peut_etre_retrograde_s_il_en_reste_un_autre(self):
        admin2 = self.creer_membre("admin2@test.com", MembreTenant.Role.ADMINISTRATEUR)
        r = self.patch_membre(admin2, {"role": "FORMATEUR"})
        self.assertEqual(r.status_code, status.HTTP_200_OK)
        self.assertEqual(self.membre(admin2).role, "FORMATEUR")

    def test_admin_inactif_ne_compte_pas(self):
        self.creer_membre("admin2@test.com", MembreTenant.Role.ADMINISTRATEUR, actif=False)
        r = self.patch_membre(self.admin, {"actif": False})
        self.assertEqual(r.status_code, status.HTTP_400_BAD_REQUEST)

    def test_apprenant_inscrit_ne_change_pas_de_role(self):
        InscriptionPromotion.objects.create(promotion=self.promotion, apprenant=self.apprenant)
        r = self.patch_membre(self.apprenant, {"role": "FORMATEUR"})
        self.assertEqual(r.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("role", r.data)

    def test_apprenant_desinscrit_peut_changer_de_role(self):
        InscriptionPromotion.objects.create(promotion=self.promotion, apprenant=self.apprenant, actif=False)
        r = self.patch_membre(self.apprenant, {"role": "FORMATEUR"})
        self.assertEqual(r.status_code, status.HTTP_200_OK)

    def test_formateur_affecte_ne_change_pas_de_role(self):
        FormateurPromotion.objects.create(formateur=self.formateur, promotion=self.promotion)
        r = self.patch_membre(self.formateur, {"role": "APPRENANT"})
        self.assertEqual(r.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("role", r.data)

    def test_formateur_sans_affectation_peut_changer_de_role(self):
        r = self.patch_membre(self.formateur, {"role": "APPRENANT"})
        self.assertEqual(r.status_code, status.HTTP_200_OK)


class OrganismeSuspenduMembresTests(AccountsBaseTestCase):
    def test_gestion_membres_bloquee(self):
        self.tenant.statut = False
        self.tenant.save()
        self.client.force_authenticate(self.admin)
        r = self.client.get(self.url_membres)
        self.assertEqual(r.status_code, status.HTTP_403_FORBIDDEN)
        self.assertEqual(r.json()["code"], "organisme_suspendu")


# ─── Membre suspendu ──────────────────────────────────────────────────────────

class MembreSuspenduTests(AccountsBaseTestCase):
    """
    Le middleware identifie l'utilisateur par son JWT :
    ces tests utilisent un vrai token, pas force_authenticate.
    """

    def setUp(self):
        super().setUp()
        self.url_formations = f"/api/tenants/{self.tenant.id}/formations/"

    def authentifier(self, utilisateur):
        token = RefreshToken.for_user(utilisateur).access_token
        self.client.credentials(HTTP_AUTHORIZATION=f"Bearer {token}")

    def suspendre(self, utilisateur, tenant=None):
        MembreTenant.objects.filter(
            utilisateur=utilisateur, tenant=tenant or self.tenant,
        ).update(actif=False)

    def test_membre_suspendu_recoit_code_dedie(self):
        admin2 = self.creer_membre("admin2@test.com", MembreTenant.Role.ADMINISTRATEUR)
        self.suspendre(admin2)
        self.authentifier(admin2)
        r = self.client.get(self.url_formations)
        self.assertEqual(r.status_code, status.HTTP_403_FORBIDDEN)
        self.assertEqual(r.json()["code"], "membre_suspendu")

    def test_membre_actif_non_bloque(self):
        self.authentifier(self.admin)
        self.assertEqual(self.client.get(self.url_formations).status_code, status.HTTP_200_OK)

    def test_suspension_limitee_a_l_organisme(self):
        autre = Tenant.objects.create(nom="Organisme Beta")
        MembreTenant.objects.create(
            utilisateur=self.formateur, tenant=autre, role=MembreTenant.Role.ADMINISTRATEUR,
        )
        self.suspendre(self.formateur)
        self.authentifier(self.formateur)
        r = self.client.get(f"/api/tenants/{autre.id}/formations/")
        self.assertEqual(r.status_code, status.HTTP_200_OK)

    def test_token_invalide_laisse_drf_repondre_401(self):
        self.client.credentials(HTTP_AUTHORIZATION="Bearer invalide")
        self.assertEqual(self.client.get(self.url_formations).status_code, status.HTTP_401_UNAUTHORIZED)

    def test_organisme_suspendu_prioritaire(self):
        self.suspendre(self.formateur)
        self.tenant.statut = False
        self.tenant.save()
        self.authentifier(self.formateur)
        r = self.client.get(self.url_formations)
        self.assertEqual(r.json()["code"], "organisme_suspendu")


class PromotionsEnCoursTests(AccountsBaseTestCase):
    def setUp(self):
        super().setUp()
        self.client.force_authenticate(self.admin)
        formation = Formation.objects.create(tenant=self.tenant, nom="Dev Web")
        self.p1 = Promotion.objects.create(formation=formation, nom="P1", date_debut=date(2026, 1, 1))
        self.p2 = Promotion.objects.create(formation=formation, nom="P2", date_debut=date(2026, 1, 1))
        InscriptionPromotion.objects.create(promotion=self.p1, apprenant=self.apprenant)
        FormateurPromotion.objects.create(formateur=self.formateur, promotion=self.p1)
        FormateurPromotion.objects.create(formateur=self.formateur, promotion=self.p2)

    def par_email(self, data):
        return {m["utilisateur_email"]: m["promotions_en_cours"] for m in data}

    def test_liste(self):
        r = self.client.get(self.url_membres)
        promos = self.par_email(r.data)
        self.assertEqual(promos["apprenant@test.com"], [{"id": self.p1.id, "nom": "P1"}])
        self.assertCountEqual(
            promos["formateur@test.com"],
            [{"id": self.p1.id, "nom": "P1"}, {"id": self.p2.id, "nom": "P2"}],
        )
        self.assertEqual(promos["admin@test.com"], [])

    def test_liste_nombre_de_requetes_constant(self):
        for i in range(5):
            self.creer_membre(f"apprenant{i}@test.com", MembreTenant.Role.APPRENANT)
        with self.assertNumQueries(5):
            # statut organisme (middleware) + permission + membres
            # + inscriptions + affectations : indépendant du nombre de membres
            self.client.get(self.url_membres)

    def test_inscription_inactive_ignoree(self):
        InscriptionPromotion.objects.filter(apprenant=self.apprenant).update(actif=False)
        r = self.client.get(f"{self.url_membres}{self.membre(self.apprenant).id}/")
        self.assertEqual(r.data["promotions_en_cours"], [])

    def test_suspension_autorisee_malgre_les_promotions(self):
        r = self.client.patch(f"{self.url_membres}{self.membre(self.formateur).id}/", {"actif": False})
        self.assertEqual(r.status_code, status.HTTP_200_OK)
        self.assertFalse(r.data["actif"])
        self.assertEqual(len(r.data["promotions_en_cours"]), 2)


class VerificationEmailTests(AccountsBaseTestCase):
    """Première étape du formulaire d'ajout : l'adresse seule."""

    def verifier(self, email, utilisateur=None):
        self.client.force_authenticate(utilisateur or self.admin)
        return self.client.post(f"{self.url_membres}verifier-email/", {"email": email})

    def test_statut_selon_le_compte(self):
        autre = Tenant.objects.create(nom="Organisme Beta")
        self.creer_membre("actif@test.com", MembreTenant.Role.APPRENANT, tenant=autre)
        self.creer_utilisateur("inactif@test.com", actif=False)

        self.assertEqual(self.verifier("inconnu@test.com").data, {"statut": "nouveau"})
        self.assertEqual(self.verifier("ACTIF@test.com").data, {"statut": "invitation"})
        self.assertEqual(self.verifier("inactif@test.com").data, {"statut": "activation"})

    def test_adresses_refusees(self):
        autre = Tenant.objects.create(nom="Organisme Beta")
        awa = self.creer_membre("awa@test.com", MembreTenant.Role.APPRENANT, tenant=autre)
        InvitationOrganisme.objects.create(
            utilisateur=awa, tenant=self.tenant, role="APPRENANT",
            date_expiration=timezone.now() + timedelta(days=1),
        )
        for email, message in [
            ("formateur@test.com", "appartient déjà"),
            ("awa@test.com", "déjà en attente"),
            ("saas@test.com", "ne peut pas être membre"),
        ]:
            r = self.verifier(email)
            self.assertEqual(r.status_code, status.HTTP_400_BAD_REQUEST)
            self.assertIn(message, str(r.data["email"]))

    def test_reserve_a_l_admin_de_l_organisme(self):
        r = self.verifier("inconnu@test.com", utilisateur=self.formateur)
        self.assertEqual(r.status_code, status.HTTP_403_FORBIDDEN)


# ─── Invitation d'un compte existant ─────────────────────────────────────────

@patch("accounts.services.envoyer_email_invitation_organisme.delay")
class InvitationOrganismeTests(AccountsBaseTestCase):
    """
    Une personne qui a déjà un compte actif ailleurs ne rejoint
    l'organisme qu'après avoir accepté l'invitation reçue par email.
    """

    def setUp(self):
        super().setUp()
        self.autre = Tenant.objects.create(nom="Organisme Beta")
        self.awa = self.creer_membre("awa@test.com", MembreTenant.Role.APPRENANT, tenant=self.autre)
        self.url_invitations = f"/api/accounts/tenants/{self.tenant.id}/invitations/"

    def inviter(self, email="awa@test.com", role="FORMATEUR"):
        self.client.force_authenticate(self.admin)
        with self.captureOnCommitCallbacks(execute=True):
            r = self.client.post(self.url_membres, {"email": email, "role": role})
        self.client.force_authenticate(None)
        return r

    def lien(self, suffixe=""):
        invitation = InvitationOrganisme.objects.get(utilisateur=self.awa, tenant=self.tenant)
        return f"/api/accounts/invitations/{invitation.token}/{suffixe}"

    def test_ajout_cree_une_invitation_sans_acces(self, delay):
        r = self.inviter()

        self.assertEqual(r.status_code, status.HTTP_201_CREATED)
        self.assertTrue(r.data["en_attente_acceptation"])
        # L'admin ne voit que l'adresse, pas le nom
        self.assertEqual(r.data["email"], "awa@test.com")
        self.assertNotIn("utilisateur_nom", r.data)
        self.assertFalse(MembreTenant.objects.filter(utilisateur=self.awa, tenant=self.tenant).exists())

        invitation = InvitationOrganisme.objects.get(utilisateur=self.awa)
        self.assertEqual(invitation.invite_par, self.admin)
        email, organisme, role, url = delay.call_args.args
        self.assertEqual((email, organisme, role), ("awa@test.com", "Organisme Alpha", "Formateur"))
        self.assertTrue(url.endswith(f"/invitations/{invitation.token}"))

    def test_invite_n_a_aucun_acces_avant_d_accepter(self, _):
        self.inviter()
        self.client.force_authenticate(self.awa)
        r = self.client.get(f"/api/tenants/{self.tenant.id}/formations/")
        self.assertEqual(r.status_code, status.HTTP_403_FORBIDDEN)

        self.client.force_authenticate(None)
        r = self.client.post("/api/accounts/connexion/", {"email": "awa@test.com", "password": MOT_DE_PASSE_SOLIDE})
        self.assertEqual([t["id"] for t in r.data["tenants"]], [self.autre.id])

    def test_accepter_donne_acces_avec_le_role_choisi(self, _):
        self.inviter(role="FORMATEUR")

        r = self.client.get(self.lien())
        self.assertEqual(r.status_code, status.HTTP_200_OK)
        self.assertEqual(r.data["organisme"], "Organisme Alpha")
        self.assertEqual(r.data["role_libelle"], "Formateur")

        r = self.client.post(self.lien("accepter/"))
        self.assertEqual(r.status_code, status.HTTP_200_OK)
        self.assertEqual(self.membre(self.awa).role, "FORMATEUR")
        self.assertFalse(InvitationOrganisme.objects.exists())

    def test_refuser_ne_donne_aucun_acces(self, _):
        self.inviter()
        lien = self.lien("refuser/")

        r = self.client.post(lien)
        self.assertEqual(r.status_code, status.HTTP_200_OK)
        self.assertFalse(MembreTenant.objects.filter(utilisateur=self.awa, tenant=self.tenant).exists())
        self.assertFalse(InvitationOrganisme.objects.exists())

        # Le lien ne sert plus, même pour accepter ensuite
        r = self.client.post(lien.replace("refuser/", "accepter/"))
        self.assertEqual(r.status_code, status.HTTP_404_NOT_FOUND)

    def test_invitation_expiree_inutilisable(self, _):
        self.inviter()
        InvitationOrganisme.objects.update(date_expiration=timezone.now() - timedelta(minutes=1))

        self.assertEqual(self.client.get(self.lien()).status_code, status.HTTP_410_GONE)
        self.assertEqual(self.client.post(self.lien("accepter/")).status_code, status.HTTP_410_GONE)
        self.assertFalse(MembreTenant.objects.filter(utilisateur=self.awa, tenant=self.tenant).exists())

    def test_validite_de_sept_jours(self, _):
        self.inviter()
        invitation = InvitationOrganisme.objects.get()
        duree = invitation.date_expiration - invitation.date_creation
        self.assertAlmostEqual(duree.total_seconds(), timedelta(days=7).total_seconds(), delta=60)

    def test_deuxieme_ajout_refuse_tant_que_l_invitation_court(self, delay):
        self.inviter()
        r = self.inviter()
        self.assertEqual(r.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("déjà en attente", str(r.data["email"]))
        self.assertEqual(delay.call_count, 1)

    def test_invitation_expiree_remplacee_par_un_nouvel_ajout(self, _):
        self.inviter()
        InvitationOrganisme.objects.update(date_expiration=timezone.now() - timedelta(minutes=1))
        ancien = self.lien()

        r = self.inviter(role="APPRENANT")
        self.assertEqual(r.status_code, status.HTTP_201_CREATED)
        self.assertEqual(InvitationOrganisme.objects.get().role, "APPRENANT")
        self.assertNotEqual(self.lien(), ancien)

    def test_double_clic_sur_ajouter(self, _):
        from .services import AccountService

        inviter = AccountService.inviter_dans_organisme

        def premier_clic_deja_enregistre(**kwargs):
            inviter(**kwargs)
            return inviter(**kwargs)

        self.client.force_authenticate(self.admin)
        with patch("accounts.views.AccountService.inviter_dans_organisme", side_effect=premier_clic_deja_enregistre):
            r = self.client.post(self.url_membres, {"email": "awa@test.com", "role": "APPRENANT"})
        self.assertEqual(r.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("déjà en attente", str(r.data["email"]))

    def test_admin_liste_renvoie_et_annule(self, delay):
        self.inviter()
        ancien = self.lien()
        self.client.force_authenticate(self.admin)

        r = self.client.get(self.url_invitations)
        self.assertEqual([i["email"] for i in r.data], ["awa@test.com"])
        self.assertFalse(r.data[0]["expiree"])
        pk = r.data[0]["id"]

        with self.captureOnCommitCallbacks(execute=True):
            r = self.client.post(f"{self.url_invitations}{pk}/renvoyer/")
        self.assertEqual(r.status_code, status.HTTP_200_OK)
        self.assertEqual(delay.call_count, 2)
        # L'ancien lien ne marche plus
        self.assertEqual(self.client.get(ancien).status_code, status.HTTP_404_NOT_FOUND)

        r = self.client.delete(f"{self.url_invitations}{pk}/")
        self.assertEqual(r.status_code, status.HTTP_204_NO_CONTENT)
        self.assertFalse(InvitationOrganisme.objects.exists())

    def test_seul_l_admin_de_l_organisme_gere_les_invitations(self, _):
        self.inviter()
        pk = InvitationOrganisme.objects.get().pk
        admin_beta = self.creer_membre("admin-beta@test.com", MembreTenant.Role.ADMINISTRATEUR, tenant=self.autre)

        for utilisateur in (self.formateur, admin_beta):
            self.client.force_authenticate(utilisateur)
            self.assertEqual(self.client.get(self.url_invitations).status_code, status.HTTP_403_FORBIDDEN)
            self.assertEqual(self.client.delete(f"{self.url_invitations}{pk}/").status_code, status.HTTP_403_FORBIDDEN)
        self.assertTrue(InvitationOrganisme.objects.exists())

    def test_accepter_si_deja_membre_entre_temps(self, _):
        self.inviter()
        MembreTenant.objects.create(utilisateur=self.awa, tenant=self.tenant, role="APPRENANT")

        r = self.client.post(self.lien("accepter/"))
        self.assertEqual(r.status_code, status.HTTP_200_OK)
        self.assertEqual(MembreTenant.objects.filter(utilisateur=self.awa, tenant=self.tenant).count(), 1)
        self.assertFalse(InvitationOrganisme.objects.exists())

    def test_compte_jamais_active_reste_rattache_directement(self, delay):
        inactif = self.creer_utilisateur("inactif@test.com", actif=False)
        self.client.force_authenticate(self.admin)
        with patch("accounts.services.envoyer_email_activation.delay"):
            r = self.client.post(self.url_membres, {"email": "inactif@test.com", "role": "APPRENANT"})
        self.assertEqual(r.status_code, status.HTTP_201_CREATED)
        self.assertNotIn("en_attente_acceptation", r.data)
        self.assertTrue(MembreTenant.objects.filter(utilisateur=inactif, tenant=self.tenant).exists())
        delay.assert_not_called()


# ─── Gabarit des emails ──────────────────────────────────────────────────────

@override_settings(
    EMAIL_BACKEND="django.core.mail.backends.locmem.EmailBackend",
    EMAIL_LOGO_URL="https://exemple.test/logo.png",
)
class GabaritEmailTests(SimpleTestCase):

    def test_logo_et_bouton_bleu(self):
        html = mise_en_page("Titre", ["Ligne"], "Voir", "https://eduhub.test/x")
        self.assertIn('src="https://exemple.test/logo.png"', html)
        self.assertIn('alt="EduHub"', html)
        self.assertIn(f"background:{BLEU}", html)

    def test_textes_echappes(self):
        html = mise_en_page("<b>Titre</b>", ["<script>x</script>"], "Voir", "https://eduhub.test/?a=1&b=2")
        self.assertNotIn("<script>", html)
        self.assertIn("&lt;b&gt;Titre&lt;/b&gt;", html)
        self.assertIn('href="https://eduhub.test/?a=1&amp;b=2"', html)

    def test_un_email_par_destinataire(self):
        envoyer(["a@test.com", "b@test.com"], "Sujet", "Titre", ["Ligne"], "Voir", "https://eduhub.test/x")
        self.assertEqual([m.to for m in mail.outbox], [["a@test.com"], ["b@test.com"]])
        self.assertIn("Voir : https://eduhub.test/x", mail.outbox[0].body)

    def test_envoi_rate_retente_pour_ce_destinataire_seulement(self):
        with patch("config.emails.envoyer_un", side_effect=[ConnectionError("Brevo"), None]) as envoyer_un,                 patch("notifications.tasks.renvoyer_email.apply_async") as renvoi:
            envoyer(["a@test.com", "b@test.com"], "Sujet", "Titre", ["Ligne"], "Voir", "https://eduhub.test/x")
        # b@test.com reçoit son email malgré l'échec de a@test.com
        self.assertEqual([c.args[0] for c in envoyer_un.call_args_list], ["a@test.com", "b@test.com"])
        renvoi.assert_called_once()
        self.assertEqual(renvoi.call_args.args[0][0], "a@test.com")

    def test_renvoi_trois_nouveaux_essais(self):
        from notifications.tasks import renvoyer_email

        with patch("notifications.tasks.envoyer_un", side_effect=ConnectionError("Brevo")) as envoyer_un:
            renvoyer_email.apply(args=["a@test.com", "Sujet", "Texte", "<p>Html</p>"])
        self.assertEqual(envoyer_un.call_count, 4)

    def test_activation_avec_lien_de_secours(self):
        envoyer_email_activation("awa@test.com", "https://eduhub.test/activate-account/abc")
        html = mail.outbox[0].alternatives[0][0]
        self.assertEqual(mail.outbox[0].subject, "Activez votre compte EduHub")
        self.assertIn("Si le bouton ne fonctionne pas", html)
        self.assertIn("https://eduhub.test/activate-account/abc", html)
