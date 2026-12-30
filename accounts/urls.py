from django.urls import path

from .views import (
    ActivationView,
    ConnexionView,
    RafraichissementView,
    LogoutView,
    DemandeResetPasswordView,
    ResetPasswordView,
    MembreTenantViewSet,
    InvitationOrganismeViewSet,
    InvitationPubliqueView,
)


urlpatterns = [

    # AUTHENTIFICATION

    path(
        "activation/",
        ActivationView.as_view(),
        name="activation",
    ),

    path(
        "connexion/",
        ConnexionView.as_view(),
        name="connexion",
    ),

    path(
        "refresh/",
        RafraichissementView.as_view(),
        name="refresh",
    ),

    path(
        "logout/",
        LogoutView.as_view(),
        name="logout",
    ),

    path(
        "password-reset/",
        DemandeResetPasswordView.as_view(),
        name="password-reset",
    ),

    path(
        "password-reset/confirm/",
        ResetPasswordView.as_view(),
        name="password-reset-confirm",
    ),


    # MEMBRES D'UN ORGANISME

    path(
        "tenants/<int:tenant_id>/membres/",
        MembreTenantViewSet.as_view({
            "get": "list",
            "post": "create",
        }),
        name="membres-list-create",
    ),

    path(
        "tenants/<int:tenant_id>/membres/verifier-email/",
        MembreTenantViewSet.as_view({
            "post": "verifier_email",
        }),
        name="membres-verifier-email",
    ),

    path(
        "tenants/<int:tenant_id>/membres/<int:pk>/",
        MembreTenantViewSet.as_view({
            "get": "retrieve",
            "patch": "partial_update",
        }),
        name="membre-detail",
    ),

    path(
        "tenants/<int:tenant_id>/membres/<int:pk>/renvoyer-invitation/",
        MembreTenantViewSet.as_view({
            "post": "renvoyer_invitation",
        }),
        name="membre-renvoyer-invitation",
    ),


    # INVITATIONS À REJOINDRE UN ORGANISME (comptes déjà actifs)

    path(
        "tenants/<int:tenant_id>/invitations/",
        InvitationOrganismeViewSet.as_view({"get": "list"}),
        name="invitations-list",
    ),

    path(
        "tenants/<int:tenant_id>/invitations/<int:pk>/",
        InvitationOrganismeViewSet.as_view({"delete": "destroy"}),
        name="invitation-detail",
    ),

    path(
        "tenants/<int:tenant_id>/invitations/<int:pk>/renvoyer/",
        InvitationOrganismeViewSet.as_view({"post": "renvoyer"}),
        name="invitation-renvoyer",
    ),

    path(
        "invitations/<uuid:token>/",
        InvitationPubliqueView.as_view(),
        name="invitation-publique",
    ),

    path(
        "invitations/<uuid:token>/accepter/",
        InvitationPubliqueView.as_view(),
        {"decision": "accepter"},
        name="invitation-accepter",
    ),

    path(
        "invitations/<uuid:token>/refuser/",
        InvitationPubliqueView.as_view(),
        {"decision": "refuser"},
        name="invitation-refuser",
    ),
]
