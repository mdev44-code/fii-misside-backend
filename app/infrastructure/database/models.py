import uuid
from datetime import datetime

from sqlalchemy import (
    Boolean,
    CheckConstraint,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    Numeric,
    String,
    Text,
    UniqueConstraint,
    func,
)
from sqlalchemy.dialects.postgresql import JSONB, UUID
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.infrastructure.database.base import Base, TimestampMixin, UUIDMixin


# ─────────────────────────────────────────────────────────────────────────────
# MEMBER — Les membres de l'association
# ─────────────────────────────────────────────────────────────────────────────
class Member(Base, UUIDMixin, TimestampMixin):
    __tablename__ = "members"

    __table_args__ = (
        CheckConstraint(
            r"phone_number ~ '^\+[0-9]{8,15}$'",
            name="ck_members_phone_e164",
        ),
    )

    full_name: Mapped[str] = mapped_column(String(150), nullable=False)

    # index=True : accélère les recherches par téléphone (connexion, vérification doublon)
    phone_number: Mapped[str] = mapped_column(String(20), unique=True, nullable=False, index=True)
    email: Mapped[str | None] = mapped_column(String(255), unique=True, nullable=True, index=True)
    # On ne stocke JAMAIS le mot de passe en clair, seulement son hash bcrypt
    password_hash: Mapped[str | None] = mapped_column(String(255), nullable=True)

    # Rôle : admin | treasurer | manager | member
    role: Mapped[str] = mapped_column(String(20), default="member", nullable=False)

    # Statut : pending (invité) | active | inactive | suspended
    status: Mapped[str] = mapped_column(String(20), default="pending", nullable=False)

    # Token unique envoyé par l'admin pour créer son compte
    invitation_token: Mapped[str | None] = mapped_column(String(255), unique=True, nullable=True)
    invited_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    # Rempli quand le membre finalise son inscription
    joined_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    # Rempli à chaque passage vers ``active`` depuis un état non-actif.
    # Reste ``None`` pour un membre jamais désactivé : ``ensure_dues``
    # utilise alors ``joined_at`` comme début effectif. Après une
    # réactivation, prend le pas sur ``joined_at`` afin que le rattrapage
    # ne remonte pas dans la période d'inactivité du membre.
    last_activated_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True),
        nullable=True,
    )

    # ── Photo de profil (AWS S3) ───────────────────────────────────────────────
    # Stocke l'URL publique S3 de la photo uploadée.
    # Null si aucune photo n'a encore été définie.
    profile_picture_url: Mapped[str | None] = mapped_column(String(500), nullable=True)

    # ── Catégorie de cotisation (mode fixe) ───────────────────────────────────
    # Un membre appartient à au plus une catégorie. Supprimer la catégorie
    # d'un membre non inscrit ailleurs est interdit par la FK (RESTRICT) :
    # côté service, on refuse d'abord la suppression tant qu'il reste des
    # membres rattachés à la catégorie.
    category_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("contribution_categories.id", ondelete="RESTRICT"),
        nullable=True,
        index=True,
    )

    category: Mapped["ContributionCategory | None"] = relationship(
        "ContributionCategory",
        back_populates="members",
        foreign_keys=[category_id],
    )

    # ── Relations ─────────────────────────────────────────────────────────────
    contributions: Mapped[list["Contribution"]] = relationship(
        "Contribution",
        back_populates="member",
        foreign_keys="[Contribution.member_id]",
        cascade="all, delete-orphan",
    )
    dues: Mapped[list["ContributionDue"]] = relationship(
        "ContributionDue",
        back_populates="member",
        cascade="all, delete-orphan",
    )
    notifications: Mapped[list["Notification"]] = relationship(
        back_populates="member", cascade="all, delete-orphan"
    )
    transactions_performed: Mapped[list["Transaction"]] = relationship(
        back_populates="performed_by_member",
        foreign_keys="Transaction.performed_by",
    )
    transactions_as_subject: Mapped[list["Transaction"]] = relationship(
        back_populates="subject_member",
        foreign_keys="Transaction.member_id",
    )
    audit_logs: Mapped[list["AuditLog"]] = relationship(back_populates="member")

    def __repr__(self) -> str:
        return f"<Member {self.full_name} ({self.phone_number}) role={self.role}>"


# ─────────────────────────────────────────────────────────────────────────────
# ASSOCIATION SETTINGS — Configuration globale (singleton)
# ─────────────────────────────────────────────────────────────────────────────
class AssociationSettings(Base, UUIDMixin):
    __tablename__ = "association_settings"

    contribution_mode: Mapped[str] = mapped_column(String(10), default="free", nullable=False)
    fixed_amount: Mapped[float | None] = mapped_column(Numeric(12, 2), nullable=True)
    currency: Mapped[str] = mapped_column(String(10), default="XOF", nullable=False)

    # Rempli au passage free -> fixed. Vidé au retour en free. Sert de
    # borne : les mois antérieurs ne sont jamais traités en fixed, même
    # quand le mode courant est fixed.
    fixed_mode_started_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True),
        nullable=True,
    )

    updated_by: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("members.id", ondelete="SET NULL"),
        nullable=True,
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        server_default=func.now(),
        onupdate=func.now(),
        nullable=False,
    )

    updater: Mapped["Member | None"] = relationship("Member", foreign_keys=[updated_by])

    def __repr__(self) -> str:
        return f"<AssociationSettings mode={self.contribution_mode} fixed={self.fixed_amount}>"


# ─────────────────────────────────────────────────────────────────────────────
# PROJECT
# ─────────────────────────────────────────────────────────────────────────────
class Project(Base, UUIDMixin, TimestampMixin):
    __tablename__ = "projects"

    title: Mapped[str] = mapped_column(String(200), nullable=False)
    description: Mapped[str | None] = mapped_column(Text, nullable=True)
    status: Mapped[str] = mapped_column(String(20), default="draft", nullable=False)
    budget_allocated: Mapped[float | None] = mapped_column(Numeric(12, 2), nullable=True)
    budget_spent: Mapped[float] = mapped_column(Numeric(12, 2), default=0, nullable=False)

    created_by: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("members.id", ondelete="RESTRICT"),
        nullable=False,
    )
    start_date: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    end_date: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

    creator: Mapped["Member"] = relationship("Member", foreign_keys=[created_by])
    transactions: Mapped[list["Transaction"]] = relationship(back_populates="project")

    @property
    def budget_remaining(self) -> float | None:
        if self.budget_allocated is None:
            return None
        return float(self.budget_allocated) - float(self.budget_spent)

    def __repr__(self) -> str:
        return f"<Project {self.title} status={self.status}>"


# ─────────────────────────────────────────────────────────────────────────────
# TREASURY BALANCE — Solde de la caisse
# ─────────────────────────────────────────────────────────────────────────────
class TreasuryBalance(Base, UUIDMixin):
    __tablename__ = "treasury_balance"

    balance: Mapped[float] = mapped_column(Numeric(14, 2), default=0, nullable=False)
    initial_balance: Mapped[float] = mapped_column(Numeric(14, 2), default=0, nullable=False)

    initialized_by: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("members.id", ondelete="SET NULL"),
        nullable=True,
    )
    initialized_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        server_default=func.now(),
        onupdate=func.now(),
        nullable=False,
    )

    initializer: Mapped["Member | None"] = relationship("Member", foreign_keys=[initialized_by])

    def __repr__(self) -> str:
        return f"<TreasuryBalance {self.balance} XOF>"


# ─────────────────────────────────────────────────────────────────────────────
# TRANSACTION — Chaque mouvement d'argent
# ─────────────────────────────────────────────────────────────────────────────
class Transaction(Base, UUIDMixin, TimestampMixin):
    __tablename__ = "transactions"

    __table_args__ = (
        # Pagination stable de l'historique : tri par (performed_at DESC, id DESC).
        Index(
            "ix_transactions_perfat_id_desc",
            "performed_at",
            "id",
        ),
        # Regroupement des lignes d'une même action du trésorier.
        Index("ix_transactions_batch_id", "batch_id"),
    )

    type: Mapped[str] = mapped_column(String(20), nullable=False)
    # Nature métier d'une écriture (deposit | family | arrears | expense | init).
    # NOT NULL après backfill ; cf. migration 2b3a5f4c7e91.
    kind: Mapped[str] = mapped_column(String(20), nullable=False)
    # Partagé par toutes les lignes d'une même action du trésorier
    # (cotisation familiale, règlement d'arriérés multi-mois…). NULL pour
    # les lignes historiques non backfillables : elles forment un groupe
    # d'elles-mêmes via coalesce(batch_id, id).
    batch_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True),
        nullable=True,
    )
    # Snapshot du nom de la famille au moment du dépôt familial. Reste
    # affichable si la famille est renommée ou supprimée plus tard.
    family_name: Mapped[str | None] = mapped_column(String(150), nullable=True)
    amount: Mapped[float] = mapped_column(Numeric(12, 2), nullable=False)
    balance_after: Mapped[float] = mapped_column(Numeric(12, 2), nullable=False)

    member_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("members.id", ondelete="SET NULL"),
        nullable=True,
    )
    project_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("projects.id", ondelete="SET NULL"),
        nullable=True,
    )
    performed_by: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("members.id", ondelete="RESTRICT"),
        nullable=False,
    )
    approved_by: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("members.id", ondelete="SET NULL"),
        nullable=True,
    )

    status: Mapped[str] = mapped_column(String(30), default="confirmed", nullable=False)
    description: Mapped[str | None] = mapped_column(String(500), nullable=True)
    performed_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )

    subject_member: Mapped["Member | None"] = relationship(
        "Member",
        back_populates="transactions_as_subject",
        foreign_keys=[member_id],
    )
    performed_by_member: Mapped["Member"] = relationship(
        "Member",
        back_populates="transactions_performed",
        foreign_keys=[performed_by],
    )
    approver: Mapped["Member | None"] = relationship("Member", foreign_keys=[approved_by])
    project: Mapped["Project | None"] = relationship(back_populates="transactions")
    contribution: Mapped["Contribution | None"] = relationship(back_populates="transaction")

    def __repr__(self) -> str:
        return f"<Transaction {self.type} {self.amount} XOF status={self.status}>"


# ─────────────────────────────────────────────────────────────────────────────
# CONTRIBUTION — Cotisation d'un membre pour un mois donné
# ─────────────────────────────────────────────────────────────────────────────
class Contribution(Base, UUIDMixin, TimestampMixin):
    __tablename__ = "contributions"

    __table_args__ = (
        UniqueConstraint(
            "member_id",
            "contribution_month",
            "contribution_year",
            name="uq_contribution_member_month_year",
        ),
    )

    member_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("members.id", ondelete="CASCADE"),
        nullable=False,
    )
    transaction_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("transactions.id", ondelete="SET NULL"),
        nullable=True,
    )

    contribution_month: Mapped[int] = mapped_column(Integer, nullable=False)  # 1–12
    contribution_year: Mapped[int] = mapped_column(Integer, nullable=False)  # ex: 2026

    # pending | declared | confirmed
    status: Mapped[str] = mapped_column(String(20), default="pending", nullable=False)

    # Montant réellement reçu
    amount: Mapped[float | None] = mapped_column(Numeric(12, 2), nullable=True)

    # Snapshot du montant attendu (null en mode free, montant fixe en mode fixed)
    expected_amount: Mapped[float | None] = mapped_column(Numeric(12, 2), nullable=True)

    # Snapshot du mode actif quand la cotisation a été créée
    contribution_mode: Mapped[str] = mapped_column(String(10), default="free", nullable=False)

    declared_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    confirmed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

    # ── Nouveaux champs (v3) ───────────────────────────────────────────────
    # Horodatage exact de l'enregistrement par le comptable
    recorded_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    # Qui a enregistré la cotisation (le comptable)
    recorded_by: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("members.id", ondelete="SET NULL"),
        nullable=True,
    )

    # Relations
    member: Mapped["Member"] = relationship(
        "Member", back_populates="contributions", foreign_keys=[member_id]
    )
    recorder: Mapped["Member | None"] = relationship("Member", foreign_keys=[recorded_by])
    transaction: Mapped["Transaction | None"] = relationship(back_populates="contribution")

    @property
    def is_complete(self) -> bool:
        if self.contribution_mode == "fixed" and self.expected_amount:
            return float(self.amount or 0) >= float(self.expected_amount)
        return self.status == "confirmed"

    def __repr__(self) -> str:
        return (
            f"<Contribution member={self.member_id} "
            f"{self.contribution_month}/{self.contribution_year} "
            f"status={self.status}>"
        )


# ─────────────────────────────────────────────────────────────────────────────
# NOTIFICATION — Historique des messages envoyés
# ─────────────────────────────────────────────────────────────────────────────
class Notification(Base, UUIDMixin, TimestampMixin):
    __tablename__ = "notifications"

    member_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("members.id", ondelete="CASCADE"),
        nullable=False,
    )
    channel: Mapped[str] = mapped_column(String(20), nullable=False)
    type: Mapped[str] = mapped_column(String(50), nullable=False)
    status: Mapped[str] = mapped_column(String(20), default="pending", nullable=False)
    content: Mapped[str] = mapped_column(Text, nullable=False)

    sent_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    read_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

    member: Mapped["Member"] = relationship(back_populates="notifications")

    def __repr__(self) -> str:
        return f"<Notification {self.type} via {self.channel} status={self.status}>"


# ─────────────────────────────────────────────────────────────────────────────
# AUDIT LOG — Traçabilité complète de toutes les actions
# ─────────────────────────────────────────────────────────────────────────────
class AuditLog(Base, UUIDMixin):
    __tablename__ = "audit_logs"

    member_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("members.id", ondelete="SET NULL"),
        nullable=True,
    )
    action: Mapped[str] = mapped_column(String(20), nullable=False)
    entity_type: Mapped[str] = mapped_column(String(50), nullable=False)
    entity_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), nullable=True)

    old_values: Mapped[dict | None] = mapped_column(JSONB, nullable=True)
    new_values: Mapped[dict | None] = mapped_column(JSONB, nullable=True)

    ip_address: Mapped[str | None] = mapped_column(String(45), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        server_default=func.now(),
        nullable=False,
    )

    member: Mapped["Member | None"] = relationship(back_populates="audit_logs")

    def __repr__(self) -> str:
        return f"<AuditLog {self.action} on {self.entity_type} by {self.member_id}>"


# ─────────────────────────────────────────────────────────────────────────────
# GROUP INVITATION — Liens d'invitation partageable (multi-usages)
# ─────────────────────────────────────────────────────────────────────────────
# À AJOUTER dans app/infrastructure/database/models.py
# après la classe Member (vers la ligne 85)


class GroupInvitation(Base, UUIDMixin, TimestampMixin):
    __tablename__ = "group_invitations"

    # Token URL-safe unique partagé dans le groupe
    token: Mapped[str] = mapped_column(String(255), unique=True, nullable=False, index=True)

    # Qui a créé ce lien (obligatoirement un admin)
    created_by: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("members.id", ondelete="SET NULL"),
        nullable=True,
    )

    # Rôle assigné automatiquement aux inscrits via ce lien
    # Par défaut "member" — l'admin peut choisir un autre rôle
    default_role: Mapped[str] = mapped_column(String(20), default="member", nullable=False)

    # Label optionnel pour identifier le lien (ex: "Groupe WhatsApp Mars 2026")
    label: Mapped[str | None] = mapped_column(String(150), nullable=True)

    # Date d'expiration du lien
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)

    # Nombre max d'utilisations (None = illimité)
    max_uses: Mapped[int | None] = mapped_column(Integer, nullable=True)

    # Compteur d'inscriptions réalisées via ce lien
    use_count: Mapped[int] = mapped_column(Integer, default=0, nullable=False)

    # Permet de désactiver manuellement sans supprimer
    is_active: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)

    # Navigation : qui a créé ce lien
    creator: Mapped["Member"] = relationship("Member", foreign_keys=[created_by])


# ─────────────────────────────────────────────────────────────────────────────
# POSTE — Les postes de l'organigramme
# ─────────────────────────────────────────────────────────────────────────────
class Poste(Base, UUIDMixin, TimestampMixin):
    __tablename__ = "postes"

    # Titre du poste — unique, pas de doublon possible
    title: Mapped[str] = mapped_column(String(100), unique=True, nullable=False, index=True)

    # Membre qui occupe ce poste — UNIQUE = un poste = un seul membre
    # nullable=True car un poste peut être vacant (pas encore attribué)
    member_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("members.id", ondelete="SET NULL"),
        unique=True,
        nullable=True,
    )

    # ── Relationship ───────────────────────────────────────────────────────
    # Permet d'accéder au membre via poste.member en Python
    member = relationship("Member", backref="poste", lazy="selectin")


class BroadcastNotification(Base, UUIDMixin, TimestampMixin):
    __tablename__ = "broadcast_notifications"

    type: Mapped[str] = mapped_column(String(50), nullable=False)
    content: Mapped[str] = mapped_column(Text, nullable=False)

    # Qui a déclenché cette notification (NULL = automatique/scheduler)
    triggered_by: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("members.id", ondelete="SET NULL"),
        nullable=True,
    )

    # Relations
    triggered_by_member: Mapped["Member | None"] = relationship(
        "Member",
        foreign_keys=[triggered_by],
    )
    reads: Mapped[list["BroadcastRead"]] = relationship(
        back_populates="notification",
        cascade="all, delete-orphan",
    )

    def __repr__(self) -> str:
        return f"<BroadcastNotification type={self.type} at={self.created_at}>"


class BroadcastRead(Base):
    __tablename__ = "broadcast_reads"

    # Clé primaire composite
    notification_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("broadcast_notifications.id", ondelete="CASCADE"),
        primary_key=True,
        nullable=False,
    )
    member_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("members.id", ondelete="CASCADE"),
        primary_key=True,
        nullable=False,
    )
    read_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        server_default=func.now(),
        nullable=False,
    )

    # Relations
    notification: Mapped["BroadcastNotification"] = relationship(
        back_populates="reads",
    )
    member: Mapped["Member"] = relationship("Member")

    __table_args__ = (UniqueConstraint("notification_id", "member_id", name="uq_broadcast_read"),)

    def __repr__(self) -> str:
        return (
            f"<BroadcastRead notif={self.notification_id} "
            f"member={self.member_id} at={self.read_at}>"
        )


# ─────────────────────────────────────────────────────────────────────────────
# PUSH SUBSCRIPTION — Abonnement Web Push d'un appareil
# ─────────────────────────────────────────────────────────────────────────────
class PushSubscription(Base, UUIDMixin):
    __tablename__ = "push_subscriptions"

    # ``endpoint`` est l'URL d'envoi retournée par le service push du navigateur
    # (FCM, Mozilla, Apple, WNS). Chaque navigateur/appareil a son endpoint :
    # un membre peut en avoir plusieurs (téléphone + ordinateur). L'unicité
    # sur ``endpoint`` permet de réattribuer un abonnement existant au membre
    # connecté quand un même appareil est réutilisé par une autre personne.
    endpoint: Mapped[str] = mapped_column(String(1000), unique=True, nullable=False)

    # Clés cryptographiques du client (base64url). Longueurs standard :
    # p256dh fait 87 caractères encodés, auth en fait 22 — on garde une marge
    # pour éviter tout refus d'enregistrement sur des variantes mineures.
    p256dh: Mapped[str] = mapped_column(String(255), nullable=False)
    auth: Mapped[str] = mapped_column(String(255), nullable=False)

    member_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("members.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )

    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        server_default=func.now(),
        nullable=False,
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        server_default=func.now(),
        onupdate=func.now(),
        nullable=False,
    )
    # Dernier envoi réussi — utile pour détecter des abonnements morts.
    last_used_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True),
        nullable=True,
    )

    member: Mapped["Member"] = relationship("Member", foreign_keys=[member_id])

    def __repr__(self) -> str:
        return f"<PushSubscription member={self.member_id} id={self.id}>"


# ─────────────────────────────────────────────────────────────────────────────
# FAMILY — Regroupement de membres d'une même famille
# ─────────────────────────────────────────────────────────────────────────────
class Family(Base, UUIDMixin, TimestampMixin):
    __tablename__ = "families"
    name: Mapped[str] = mapped_column(String(150), unique=True, nullable=False, index=True)
    created_by: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("members.id", ondelete="SET NULL"),
        nullable=True,
    )
    creator: Mapped["Member | None"] = relationship("Member", foreign_keys=[created_by])
    family_members: Mapped[list["FamilyMember"]] = relationship(
        back_populates="family",
        cascade="all, delete-orphan",
    )

    def __repr__(self) -> str:
        return f"<Family {self.name}>"


class FamilyMember(Base):
    __tablename__ = "family_members"
    family_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("families.id", ondelete="CASCADE"),
        primary_key=True,
        nullable=False,
    )
    member_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("members.id", ondelete="CASCADE"),
        primary_key=True,
        nullable=False,
    )
    added_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        server_default=func.now(),
        nullable=False,
    )
    family: Mapped["Family"] = relationship(back_populates="family_members")
    member: Mapped["Member"] = relationship("Member")
    __table_args__ = (UniqueConstraint("family_id", "member_id", name="uq_family_member"),)

    def __repr__(self) -> str:
        return f"<FamilyMember family={self.family_id} member={self.member_id}>"


# ─────────────────────────────────────────────────────────────────────────────
# ARCHIVE — Fichiers multimédia de l'association
# ─────────────────────────────────────────────────────────────────────────────
class Archive(Base, UUIDMixin, TimestampMixin):
    __tablename__ = "archives"
    title: Mapped[str] = mapped_column(String(200), nullable=False)
    file_type: Mapped[str] = mapped_column(String(20), nullable=False)
    file_url: Mapped[str] = mapped_column(String(500), nullable=False)
    original_filename: Mapped[str] = mapped_column(String(255), nullable=False)
    file_size: Mapped[int | None] = mapped_column(Integer, nullable=True)
    mime_type: Mapped[str] = mapped_column(String(100), nullable=False)
    uploaded_by: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("members.id", ondelete="SET NULL"),
        nullable=True,
    )
    uploader: Mapped["Member | None"] = relationship("Member", foreign_keys=[uploaded_by])

    def __repr__(self) -> str:
        return f"<Archive {self.title} type={self.file_type}>"


# ─────────────────────────────────────────────────────────────────────────────
# CONTRIBUTION CATEGORY — Catégorie de cotisation (mode fixe)
# ─────────────────────────────────────────────────────────────────────────────
class ContributionCategory(Base, UUIDMixin, TimestampMixin):
    __tablename__ = "contribution_categories"

    __table_args__ = (
        CheckConstraint("amount > 0", name="ck_contribution_categories_amount_positive"),
    )

    name: Mapped[str] = mapped_column(String(100), unique=True, nullable=False, index=True)
    amount: Mapped[float] = mapped_column(Numeric(12, 2), nullable=False)

    members: Mapped[list["Member"]] = relationship(
        "Member",
        back_populates="category",
        foreign_keys="[Member.category_id]",
    )

    def __repr__(self) -> str:
        return f"<ContributionCategory {self.name} = {self.amount}>"


# ─────────────────────────────────────────────────────────────────────────────
# CONTRIBUTION DUE — Échéance mensuelle par membre
# ─────────────────────────────────────────────────────────────────────────────
class ContributionDue(Base, UUIDMixin, TimestampMixin):
    __tablename__ = "contribution_dues"

    __table_args__ = (
        UniqueConstraint(
            "member_id",
            "month",
            "year",
            name="uq_contribution_due_member_month_year",
        ),
    )

    member_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("members.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    month: Mapped[int] = mapped_column(Integer, nullable=False)  # 1–12
    year: Mapped[int] = mapped_column(Integer, nullable=False)
    # free | fixed : mode actif au moment de la génération.
    mode: Mapped[str] = mapped_column(String(10), nullable=False)
    # Snapshot — peuvent devenir NULL si la catégorie disparaît ; on
    # garde category_name pour afficher l'historique sans jointure.
    category_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("contribution_categories.id", ondelete="SET NULL"),
        nullable=True,
    )
    category_name: Mapped[str | None] = mapped_column(String(100), nullable=True)
    # Montant attendu : NULL en free, NULL en fixed quand le membre
    # n'a pas (encore) de catégorie.
    expected_amount: Mapped[float | None] = mapped_column(Numeric(12, 2), nullable=True)

    member: Mapped["Member"] = relationship("Member", back_populates="dues")
    category: Mapped["ContributionCategory | None"] = relationship(
        "ContributionCategory",
        foreign_keys=[category_id],
    )

    def __repr__(self) -> str:
        return (
            f"<ContributionDue member={self.member_id} "
            f"{self.month:02d}/{self.year} mode={self.mode} "
            f"expected={self.expected_amount}>"
        )
