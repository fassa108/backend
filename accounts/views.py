from collections import defaultdict
from datetime import timedelta

from django.db import IntegrityError, transaction
from django.db.models import Q
from django.utils import timezone

from rest_framework import status, viewsets
from rest_framework.permissions import AllowAny, IsAuthenticated
from rest_framework.throttling import ScopedRateThrottle, SimpleRateThrottle
from rest_framework.response import Response
from rest_framework.views import APIView
from rest_framework_simplejwt.views import TokenObtainPairView, TokenRefreshView
from rest_framework_simplejwt.tokens import RefreshToken, UntypedToken
from rest_framework_simplejwt.exceptions import TokenError
from drf_spectacular.utils import extend_schema
from django.shortcuts import get_object_or_404

from .serializers import ActivationSerializer, ConnexionResponseSerializer, DemandeResetPasswordSerializer, ResetPasswordSerializer
from .serializers import (
    MembreTenantSerializer,
    AjouterMembreSerializer,
    VerifierEmailSerializer,
    InvitationOrganismeSerializer,
    InvitationPubliqueSerializer,
)
from .services import AccountService
from .tokens import ActivationTokenService
from .serializers import ConnexionJWTSerializer

from .models import InvitationOrganisme, MembreTenant, Utilisateur
from pedagogie.models import FormateurPromotion, InscriptionPromotion
from tenants.models import Tenant

from .permissions import CanManageMembers


class RenvoiInvitationThrottle(SimpleRateThrottle):
    """Limite les renvois d'invitation par membre, quel que soit l'admin."""

    scope = "renvoi_invitation"

    def get_cache_key(self, request, view):
        return self.cache_format % {"scope": self.scope, "ident": view.kwargs.get("pk")}


class RenvoiInvitationOrganismeThrottle(RenvoiInvitationThrottle):
    """Même limite, comptée à part : les numéros d'invitation et de membre se recoupent."""

    def get_cache_key(self, request, view):
        return self.cache_format % {"scope": self.scope, "ident": f"invitation-{view.kwargs.get('pk')}"}


@extend_schema(request=ActivationSerializer)
class ActivationView(APIView):
    """
    Permet à un utilisateur invité d'activer son compte.
    """

    permission_classes = [AllowAny]
    throttle_classes = [ScopedRateThrottle]
    throttle_scope = "activation"

    def post(self, request):
        serializer = ActivationSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)

        token = serializer.validated_data["token"]
        password = serializer.validated_data["password"]

        # Vérifie que le token existe, n'est pas expiré
        # et n'a pas déjà été utilisé.
        activation_token = ActivationTokenService.get_valid_token(
            token
        )

        # Active le compte et définit le mot de passe.
        utilisateur = AccountService.activer_compte(
            activation_token=activation_token,
            password=password,
        )

        return Response(
            {
                "message": "Votre compte a été activé avec succès.",
                "utilisateur": {
                    "id": utilisateur.id,
                    "nom": utilisateur.nom,
                    "prenom": utilisateur.prenom,
                    "email": utilisateur.email,
                },
            },
            status=status.HTTP_200_OK,
        )


@extend_schema(
    request=ConnexionJWTSerializer,
    responses={200: ConnexionResponseSerializer},
)
class ConnexionView(TokenObtainPairView):
    """
    Endpoint de connexion de Eduhub.

    Retourne un access token, un refresh token,
    les informations de l'utilisateur connecté
    et ses organismes actifs avec leurs rôles.
    """

    serializer_class = ConnexionJWTSerializer
    throttle_classes = [ScopedRateThrottle]
    throttle_scope = "connexion"


class RafraichissementView(TokenRefreshView):
    """
    Rafraîchissement du jeton : met aussi à jour la dernière connexion (au
    plus une fois par heure), sinon un utilisateur qui reste connecté
    paraîtrait absent.
    """

    def post(self, request, *args, **kwargs):
        reponse = super().post(request, *args, **kwargs)
        if reponse.status_code != 200:
            return reponse
        jeton = reponse.data.get("refresh") or request.data.get("refresh")
        try:
            utilisateur_id = UntypedToken(jeton)["user_id"]
        except (TokenError, KeyError, TypeError):
            return reponse
        Utilisateur.objects.filter(pk=utilisateur_id).filter(
            Q(last_login__isnull=True) | Q(last_login__lt=timezone.now() - timedelta(hours=1))
        ).update(last_login=timezone.now())
        return reponse




class LogoutView(APIView):
    permission_classes = [IsAuthenticated]

    def post(self, request):
        refresh_token = request.data.get("refresh")

        if not refresh_token:
            return Response(
                {"detail": "Le refresh token est obligatoire."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        try:
            token = RefreshToken(refresh_token)
            token.blacklist()
        except TokenError:
            return Response(
                {"detail": "Refresh token invalide ou révoqué."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        return Response(
            {"detail": "Déconnexion réussie."},
            status=status.HTTP_205_RESET_CONTENT,
        )


@extend_schema(request=DemandeResetPasswordSerializer)
class DemandeResetPasswordView(APIView):
    permission_classes = [AllowAny]
    throttle_classes = [ScopedRateThrottle]
    throttle_scope = "password_reset"

    def post(self, request):
        serializer = DemandeResetPasswordSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)

        email = serializer.validated_data["email"]

        AccountService.demander_reset_password(
            email=email
        )

        return Response(
            {
                "detail": (
                    "Si un compte associé à cette adresse existe, "
                    "un lien de réinitialisation a été envoyé."
                )
            },
            status=status.HTTP_200_OK,
        )

@extend_schema(request=ResetPasswordSerializer)
class ResetPasswordView(APIView):
    permission_classes = [AllowAny]
    throttle_classes = [ScopedRateThrottle]
    throttle_scope = "password_reset_confirm"

    def post(self, request):
        serializer = ResetPasswordSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)

        try:
            AccountService.reset_password(
                uid=serializer.validated_data["uid"],
                token=serializer.validated_data["token"],
                password=serializer.validated_data["password"],
            )
        except ValueError as error:
            return Response(
                {"detail": str(error)},
                status=status.HTTP_400_BAD_REQUEST,
            )

        return Response(
            {"detail": "Votre mot de passe a été réinitialisé avec succès."},
            status=status.HTTP_200_OK,
        )



def _promotions_par_membre(tenant_id):
    """
    (utilisateur_id, rôle) → promotions en cours dans l'organisme :
    inscriptions actives des apprenants, affectations des formateurs.
    """
    resultat = defaultdict(list)

    inscriptions = InscriptionPromotion.objects.filter(
        promotion__formation__tenant_id=tenant_id,
        actif=True,
    ).values_list("apprenant_id", "promotion_id", "promotion__nom")
    for utilisateur_id, promotion_id, nom in inscriptions:
        resultat[(utilisateur_id, MembreTenant.Role.APPRENANT)].append(
            {"id": promotion_id, "nom": nom}
        )

    affectations = FormateurPromotion.objects.filter(
        promotion__formation__tenant_id=tenant_id,
    ).values_list("formateur_id", "promotion_id", "promotion__nom")
    for utilisateur_id, promotion_id, nom in affectations:
        resultat[(utilisateur_id, MembreTenant.Role.FORMATEUR)].append(
            {"id": promotion_id, "nom": nom}
        )

    return resultat


class MembreTenantViewSet(viewsets.GenericViewSet):
    permission_classes = [CanManageMembers]
    http_method_names = ["get", "post", "patch"]

    def get_queryset(self):
        tenant_id = self.kwargs.get("tenant_id")

        return MembreTenant.objects.filter(
            tenant_id=tenant_id
        ).select_related(
            "utilisateur",
            "tenant"
        ).order_by("-date_ajout")

    def get_serializer_class(self):
        if self.action == "create":
            return AjouterMembreSerializer

        return MembreTenantSerializer

    def list(self, request, tenant_id):
        membres = self.get_queryset()
        serializer = MembreTenantSerializer(
            membres,
            many=True,
            context={"promotions_par_membre": _promotions_par_membre(tenant_id)},
        )
        return Response(serializer.data)

    def retrieve(self, request, tenant_id, pk=None):
        membre = get_object_or_404(
            self.get_queryset(),
            pk=pk
        )

        serializer = MembreTenantSerializer(membre)
        return Response(serializer.data)

    def create(self, request, tenant_id):
        serializer = AjouterMembreSerializer(
            data=request.data,
            context={"tenant_id": tenant_id},
        )
        serializer.is_valid(raise_exception=True)

        tenant = get_object_or_404(
            Tenant,
            pk=tenant_id
        )

        data = serializer.validated_data

        # Double clic sur « Ajouter » : la seconde requête passe la validation
        # avant que la première n'ait enregistré, puis bute sur l'unicité.
        # Elle reçoit le même message qu'un ajout en double ordinaire.
        try:
            with transaction.atomic():
                membre, invitation_envoyee = self._ajouter(tenant, data, request.user)
        except (ValueError, IntegrityError):
            # Un compte actif passe par une invitation : c'est elle qui existe déjà.
            # (Le rollback a effacé nos propres écritures : on se fie au compte.)
            deja_invite = Utilisateur.objects.filter(
                email__iexact=data["email"], actif=True,
            ).exists()
            message = (
                "Une invitation est déjà en attente pour cette adresse."
                if deja_invite
                else "Cet utilisateur appartient déjà à cet organisme."
            )
            return Response({"email": [message]}, status=status.HTTP_400_BAD_REQUEST)

        # Compte déjà actif : il doit accepter avant d'entrer dans
        # l'organisme. On ne renvoie que l'adresse et le rôle.
        if isinstance(membre, InvitationOrganisme):
            return Response(
                {
                    **InvitationOrganismeSerializer(membre).data,
                    "en_attente_acceptation": True,
                    "invitation_envoyee": True,
                },
                status=status.HTTP_201_CREATED,
            )

        # invitation_envoyee : l'interface dit « invitation envoyée »
        # ou « ajouté à l'organisme ».
        return Response(
            {
                **MembreTenantSerializer(membre).data,
                "invitation_envoyee": invitation_envoyee,
            },
            status=status.HTTP_201_CREATED
        )

    def verifier_email(self, request, tenant_id):
        """
        Première étape de l'ajout : dit au formulaire quoi demander.

        - nouveau    : aucun compte, il faut prénom, nom (et genre) ;
        - invitation : compte actif, il recevra une invitation à accepter ;
        - activation : compte jamais activé, il recevra un nouveau lien.

        Les adresses refusées (déjà membre, déjà invitée, admin SaaS)
        reçoivent la même erreur 400 que lors de l'ajout.
        """
        serializer = VerifierEmailSerializer(
            data=request.data,
            context={"tenant_id": tenant_id},
        )
        serializer.is_valid(raise_exception=True)
        utilisateur = serializer.validated_data["utilisateur_existant"]

        if utilisateur is None:
            statut = "nouveau"
        elif utilisateur.actif:
            statut = "invitation"
        else:
            statut = "activation"
        return Response({"statut": statut})

    def _ajouter(self, tenant, data, admin):
        """
        Trois cas :
        - compte actif : invitation à accepter (renvoie l'InvitationOrganisme) ;
        - compte jamais activé : rattaché directement, lien d'activation renvoyé ;
        - aucun compte : création du compte et invitation à l'activer.
        """
        utilisateur = Utilisateur.objects.filter(
            email__iexact=data["email"]
        ).first()

        if utilisateur and utilisateur.actif:
            invitation = AccountService.inviter_dans_organisme(
                utilisateur=utilisateur,
                tenant=tenant,
                role=data["role"],
                invite_par=admin,
            )
            return invitation, True

        if utilisateur:
            membre = AccountService.ajouter_membre_existant(
                utilisateur=utilisateur,
                tenant=tenant,
                role=data["role"]
            )
            # Genre précisé à l'ajout : complète un compte qui n'en a pas
            if data.get("genre") and not utilisateur.genre:
                utilisateur.genre = data["genre"]
                utilisateur.save(update_fields=["genre"])
            # Compte jamais activé : l'ancien lien a pu expirer.
            AccountService.envoyer_invitation(utilisateur)
            invitation_envoyee = True
        else:
            utilisateur, token = AccountService.inviter_utilisateur(
                nom=data["nom"],
                prenom=data["prenom"],
                email=data["email"],
                tenant=tenant,
                role=data["role"],
                genre=data.get("genre", ""),
            )
            invitation_envoyee = True

            membre = MembreTenant.objects.get(
                utilisateur=utilisateur,
                tenant=tenant
            )

        return membre, invitation_envoyee

    def get_throttles(self):
        if self.action == "renvoyer_invitation":
            return [RenvoiInvitationThrottle()]
        return super().get_throttles()

    def renvoyer_invitation(self, request, tenant_id, pk=None):
        """
        Nouveau lien d'activation pour un membre dont le compte
        n'est pas encore activé (le précédent devient inutilisable).
        """
        membre = get_object_or_404(
            self.get_queryset(),
            pk=pk
        )

        if membre.utilisateur.actif:
            return Response(
                {"detail": "Ce compte est déjà activé."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        AccountService.envoyer_invitation(membre.utilisateur)

        return Response(
            {"detail": f"Invitation renvoyée à {membre.utilisateur.email}."}
        )

    def partial_update(self, request, tenant_id, pk=None):
        membre = get_object_or_404(
            self.get_queryset(),
            pk=pk
        )

        serializer = MembreTenantSerializer(
            membre,
            data=request.data,
            partial=True
        )
        serializer.is_valid(raise_exception=True)
        serializer.save()

        return Response(serializer.data)


class InvitationOrganismeViewSet(viewsets.GenericViewSet):
    """
    Invitations en attente d'un organisme, côté administrateur :
    les lister, les renvoyer, les annuler.
    """

    permission_classes = [CanManageMembers]
    serializer_class = InvitationOrganismeSerializer

    def get_queryset(self):
        return InvitationOrganisme.objects.filter(
            tenant_id=self.kwargs.get("tenant_id")
        ).select_related("utilisateur").order_by("-date_creation")

    def get_throttles(self):
        if self.action == "renvoyer":
            return [RenvoiInvitationOrganismeThrottle()]
        return super().get_throttles()

    def list(self, request, tenant_id):
        return Response(InvitationOrganismeSerializer(self.get_queryset(), many=True).data)

    def destroy(self, request, tenant_id, pk=None):
        get_object_or_404(self.get_queryset(), pk=pk).delete()
        return Response(status=status.HTTP_204_NO_CONTENT)

    def renvoyer(self, request, tenant_id, pk=None):
        invitation = get_object_or_404(self.get_queryset(), pk=pk)
        AccountService.renvoyer_invitation_organisme(invitation)
        return Response(InvitationOrganismeSerializer(invitation).data)


class InvitationPubliqueView(APIView):
    """
    Page ouverte depuis l'email : la personne voit l'invitation,
    puis l'accepte ou la refuse. Le lien fait office de preuve,
    comme pour l'activation du compte.
    """

    permission_classes = [AllowAny]
    authentication_classes = []
    throttle_classes = [ScopedRateThrottle]
    throttle_scope = "invitation_organisme"

    def _invitation(self, token, verrouiller=False):
        """L'invitation valide, ou la réponse d'erreur à renvoyer."""
        invitations = InvitationOrganisme.objects.select_related("tenant", "utilisateur")
        if verrouiller:
            # Deux clics simultanés (accepter puis refuser) : le second attend.
            invitations = invitations.select_for_update(of=("self",))
        invitation = invitations.filter(token=token).first()

        if invitation is None:
            return None, Response(
                {"detail": "Cette invitation n'existe plus. Elle a peut-être été annulée ou déjà utilisée."},
                status=status.HTTP_404_NOT_FOUND,
            )
        if not invitation.est_valide():
            return None, Response(
                {"detail": "Cette invitation a expiré. Demandez à l'organisme de vous la renvoyer."},
                status=status.HTTP_410_GONE,
            )
        return invitation, None

    def get(self, request, token, decision=None):
        if decision:
            return Response(status=status.HTTP_405_METHOD_NOT_ALLOWED)
        invitation, erreur = self._invitation(token)
        if erreur:
            return erreur
        return Response(InvitationPubliqueSerializer(invitation).data)

    def post(self, request, token, decision=None):
        if decision is None:
            return Response(status=status.HTTP_405_METHOD_NOT_ALLOWED)
        with transaction.atomic():
            invitation, erreur = self._invitation(token, verrouiller=True)
            if erreur:
                return erreur
            organisme = invitation.tenant.nom

            if decision == "accepter":
                AccountService.accepter_invitation_organisme(invitation)
                return Response({"detail": f"Vous avez rejoint {organisme}.", "organisme": organisme})

            invitation.delete()
            return Response({"detail": f"Vous avez refusé l'invitation de {organisme}.", "organisme": organisme})
