"""
treasury/schemas.py — Forme des données pour le domaine caisse.

Ce domaine gère trois types d'opérations :
  1. Initialisation   : le comptable synchronise la caisse avec l'existant
  2. Dépôt            : confirmation d'une cotisation Wave reçue
  3. Dépense          : enregistrement d'un retrait Wave effectué

Règle importante sur les montants :
  Tous les montants sont en FCFA (nombre entier ou décimal à 2 chiffres max).
  On utilise float dans les schemas mais Numeric(12,2) en BDD pour éviter
  les erreurs d'arrondi des floats sur les gros montants.
"""

import math

from pydantic import BaseModel, field_validator


def _require_finite(value: float, field_label: str) -> float:
    """Refuse ``nan`` et ``±inf`` : ces valeurs cassent les sommes BDD.

    JSON autorise ``NaN``/``Infinity`` dans certaines bibliothèques
    (dont pydantic selon la config) ; passés à Numeric(12,2), ils
    provoquent soit une exception runtime peu claire, soit un solde
    corrompu. On les refuse en entrée, une bonne fois pour toutes.
    """
    if not math.isfinite(value):
        raise ValueError(f"{field_label} doit être un nombre fini")
    return value


# ─────────────────────────────────────────────────────────────────────────────
# REQUESTS
# ─────────────────────────────────────────────────────────────────────────────


class InitBalanceRequest(BaseModel):
    """
    Initialisation de la caisse par le comptable.
    Saisie unique pour synchroniser l'app avec la caisse physique existante.
    """

    initial_balance: float

    @field_validator("initial_balance")
    @classmethod
    def must_be_positive_or_zero(cls, v: float) -> float:
        v = _require_finite(v, "Le solde initial")
        if v < 0:
            raise ValueError("Le solde initial ne peut pas être négatif")
        return v


class ConfirmDepositRequest(BaseModel):
    """
    Confirmation d'une cotisation reçue via Wave.
    Appelée par le comptable après avoir vu le transfert sur son Wave.

    member_id      : qui a cotisé
    amount         : montant réellement reçu (peut différer en mode libre)
    contribution_id: optionnel — pour lier à une contribution déclarée existante
    description    : note optionnelle (ex: "cotisation juillet 2025"),
                     limitée à 100 caractères après strip
    """

    member_id: str
    amount: float
    contribution_id: str | None = None
    description: str | None = None

    @field_validator("amount")
    @classmethod
    def must_be_positive(cls, v: float) -> float:
        v = _require_finite(v, "Le montant")
        if v <= 0:
            raise ValueError("Le montant doit être supérieur à 0")
        return v

    @field_validator("description")
    @classmethod
    def description_max_length(cls, v: str | None) -> str | None:
        if v is None:
            return None
        v = v.strip()
        if not v:
            return None
        if len(v) > 100:
            raise ValueError("La description ne doit pas dépasser 100 caractères")
        return v


class ExpenseRequest(BaseModel):
    """
    Enregistrement d'une dépense après retrait Wave physique.

    amount     : montant dépensé
    description: obligatoire — explique pourquoi cet argent a été dépensé
    project_id : optionnel — lié à un projet si c'est pour un projet
                 null si c'est une dépense générale (frais, fournitures...)
    """

    amount: float
    description: str
    project_id: str | None = None

    @field_validator("amount")
    @classmethod
    def must_be_positive(cls, v: float) -> float:
        v = _require_finite(v, "Le montant")
        if v <= 0:
            raise ValueError("Le montant doit être supérieur à 0")
        return v

    @field_validator("description")
    @classmethod
    def description_required(cls, v: str) -> str:
        v = v.strip()
        if not v:
            raise ValueError("La description est obligatoire pour une dépense")
        if len(v) < 5:
            raise ValueError("La description doit faire au moins 5 caractères")
        if len(v) > 100:
            raise ValueError("La description ne doit pas dépasser 100 caractères")
        return v


# ─────────────────────────────────────────────────────────────────────────────
# RESPONSES
# ─────────────────────────────────────────────────────────────────────────────


class BalanceResponse(BaseModel):
    """
    Solde actuel de la caisse.
    Retourné par GET /treasury/balance.
    """

    balance: float
    initial_balance: float
    initialized_at: str | None
    initialized_by_name: str | None  # nom du comptable qui a initialisé


class EligibleFamilyResponse(BaseModel):
    """
    Une famille dont au moins un membre actif n'a pas encore cotisé
    ce mois.

    id             : UUID de la famille
    remaining_count: nombre de membres actifs de la famille qui n'ont
                     pas encore de cotisation confirmée ce mois.
    """

    id: str
    remaining_count: int


class EligibleResponse(BaseModel):
    """
    Membres et familles éligibles à une cotisation ce mois.

    Retourné par GET /treasury/eligible.

    month, year      : mois courant déterminé par le serveur (UTC)
    member_ids       : ids des membres actifs n'ayant PAS encore de
                       cotisation confirmée pour ce mois
    families         : pour chaque famille, son id et le nombre de ses
                       membres actifs restants (non encore confirmés)
    """

    month: int
    year: int
    member_ids: list[str]
    families: list[EligibleFamilyResponse]


class TreasurySummaryResponse(BaseModel):
    """
    Résumé agrégé de la caisse.
    Retourné par GET /treasury/summary.

    month, year                : mois courant en UTC (= Africa/Dakar)
    month_contributions        : somme des dépôts confirmés du mois courant
    month_contributions_count  : nombre de ces dépôts
    total_expenses             : somme de toutes les dépenses confirmées
    expenses_count             : nombre total de dépenses confirmées
    """

    month: int
    year: int
    month_contributions: float
    month_contributions_count: int
    total_expenses: float
    expenses_count: int


# ─────────────────────────────────────────────────────────────────────────────
# ARRIÉRÉS
# ─────────────────────────────────────────────────────────────────────────────


class ArrearsMonth(BaseModel):
    """Un mois dû (strictement antérieur au mois en cours).

    ``mode`` et ``expected_amount`` sont une photo de l'échéance au
    moment du calcul : en mode fixe pour un membre classé,
    ``expected_amount`` donne le montant exact qu'il devra régler.
    """

    month: int
    year: int
    mode: str
    expected_amount: float | None


class ArrearsMemberResponse(BaseModel):
    """Un membre actif avec au moins un mois non cotisé."""

    member_id: str
    full_name: str
    months_due: list[ArrearsMonth]


class ArrearsListResponse(BaseModel):
    """Réponse de ``GET /treasury/arrears``.

    contribution_mode : ``free`` ou ``fixed`` — mode actuel.
    fixed_amount      : montant fixe courant (null en mode libre).
    members           : pour chaque membre actif ayant des arriérés,
                        la liste de ses mois dus.
    """

    contribution_mode: str
    fixed_amount: float | None
    members: list[ArrearsMemberResponse]


class ArrearsMonthPayment(BaseModel):
    """Un mois à régler, avec le montant en mode libre (ignoré en fixe)."""

    month: int
    year: int
    amount: float | None = None

    @field_validator("month")
    @classmethod
    def month_in_range(cls, v: int) -> int:
        if not 1 <= v <= 12:
            raise ValueError("Le mois doit être compris entre 1 et 12")
        return v

    @field_validator("year")
    @classmethod
    def year_in_range(cls, v: int) -> int:
        # Garde-fou large : on refuse les années clairement aberrantes.
        if v < 2000 or v > 2100:
            raise ValueError("L'année est hors de la plage attendue")
        return v

    @field_validator("amount")
    @classmethod
    def amount_valid(cls, v: float | None) -> float | None:
        if v is None:
            return None
        v = _require_finite(v, "Le montant")
        if v <= 0:
            raise ValueError("Le montant doit être supérieur à 0")
        return v


class ArrearsPaymentRequest(BaseModel):
    """Corps de ``POST /treasury/arrears``.

    member_id       : UUID du membre actif qui règle ses arriérés.
    months          : liste non vide des mois à régler ; en mode libre
                      chaque mois DOIT avoir un ``amount`` positif ; en
                      mode fixe les montants client sont ignorés et le
                      montant de l'échéance s'applique.
    include_current : si true, ajoute dans la MÊME transaction SQL le
                      règlement du mois en cours (sous forme d'une
                      opération ``deposit`` distincte). N'est accepté
                      QUE si toutes les dettes du membre sont incluses.
    """

    member_id: str
    months: list[ArrearsMonthPayment]
    include_current: bool = False

    @field_validator("months")
    @classmethod
    def months_not_empty(cls, v: list[ArrearsMonthPayment]) -> list[ArrearsMonthPayment]:
        if not v:
            raise ValueError("La liste des mois ne peut pas être vide")
        return v


class ArrearsMonthTransactionResponse(BaseModel):
    """Résultat détaillé d'un arriéré réglé pour un mois."""

    month: int
    year: int
    amount: float
    transaction_id: str
    contribution_id: str
    balance_after: float


class ArrearsPaymentResponse(BaseModel):
    """Réponse de ``POST /treasury/arrears``.

    member_id, member_name    : membre réglé.
    contribution_mode         : ``free`` ou ``fixed`` au moment du règlement.
    total_amount              : somme des arriérés réglés.
    balance_after             : solde de la caisse après la dernière écriture.
    transactions              : liste ordonnée (du plus ancien au plus récent)
                                des arriérés enregistrés.
    """

    member_id: str
    member_name: str
    contribution_mode: str
    total_amount: float
    balance_after: float
    transactions: list[ArrearsMonthTransactionResponse]


# ─────────────────────────────────────────────────────────────────────────────
# OPÉRATIONS GROUPÉES — GET /treasury/operations
# ─────────────────────────────────────────────────────────────────────────────


class OperationMonth(BaseModel):
    """Un mois présent dans une opération d'arriérés."""

    month: int
    year: int


class OperationResponse(BaseModel):
    """Une opération = une action du trésorier.

    Peut couvrir plusieurs lignes de ``transactions`` quand il s'agit
    d'une cotisation familiale ou d'un règlement d'arriérés multi-mois.

    - ``id`` : clé de groupe (coalesce(batch_id, id)) ;
    - ``kind`` : deposit | family | arrears | expense | init ;
    - ``amount`` : somme des lignes du groupe ;
    - ``balance_after`` : solde après la dernière écriture du groupe ;
    - ``performed_at`` : horodatage partagé par les lignes ;
    - ``performed_by_name`` : nom du trésorier ;
    - ``member_name`` : membre concerné pour une opération individuelle,
      ``null`` pour une cotisation familiale ou une dépense ;
    - ``family_name`` : nom de la famille pour une cotisation familiale ;
    - ``member_count`` : nombre de membres pour une cotisation familiale,
      ``null`` sinon ;
    - ``months`` : mois d'arriérés, du plus ancien au plus récent
      (uniquement pour ``kind='arrears'``) ;
    - ``description`` : description représentative (une des lignes) ;
    - ``project_title`` : titre du projet lié pour une dépense.
    """

    id: str
    kind: str
    amount: float
    balance_after: float
    performed_at: str
    performed_by_name: str
    member_name: str | None
    family_name: str | None
    member_count: int | None
    months: list[OperationMonth] | None
    description: str | None
    project_title: str | None


class OperationsPage(BaseModel):
    """Page d'opérations avec curseur opaque.

    ``next_cursor`` est ``null`` quand il n'y a plus de pages.
    ``total`` est le nombre d'opérations correspondant au filtre.
    """

    operations: list[OperationResponse]
    next_cursor: str | None
    total: int


class OperationLine(BaseModel):
    """Une ligne de détail d'une opération.

    - ``member_name`` : nom du membre concerné, ``null`` si le membre a été
      supprimé entre-temps (les transactions survivent à la suppression).
    - ``amount`` : montant de la ligne.
    - ``month`` / ``year`` : viennent de la Contribution liée ; ``null`` si
      la transaction n'est reliée à aucune cotisation.
    """

    member_name: str | None
    amount: float
    month: int | None
    year: int | None


class OperationDetailResponse(OperationResponse):
    """Détail d'une opération = tous les champs de la liste plus :

    - ``reference`` : 8 premiers caractères de l'identifiant, en majuscules ;
    - ``balance_before`` : solde avant l'opération (``null`` pour un init) ;
    - ``note`` : description saisie par le trésorier — complète pour une
      dépense, uniquement si saisie manuellement pour un dépôt (les textes
      générés automatiquement sont masqués), ``null`` sinon ;
    - ``lines`` : détail des lignes du groupe — une par membre pour une
      cotisation familiale (triées par nom), une par mois d'arriéré
      (du plus ancien au plus récent), une seule ligne pour un dépôt
      individuel, liste vide pour une dépense ou un init.
    """

    reference: str
    balance_before: float | None
    note: str | None
    lines: list[OperationLine]


class TransactionResponse(BaseModel):
    """
    Représentation d'une transaction (dépôt, dépense ou ajustement).

    balance_after : solde APRÈS cette transaction — permet de voir
                    l'évolution du solde au fil du temps dans l'historique.
    member_name   : nom du membre concerné (pour les dépôts)
    project_title : titre du projet concerné (pour les dépenses liées)
    """

    id: str
    type: str
    amount: float
    balance_after: float
    description: str | None
    member_name: str | None  # null pour les dépenses et ajustements
    project_title: str | None  # null si pas lié à un projet
    performed_by_name: str  # comptable qui a enregistré
    status: str
    performed_at: str

    @classmethod
    def from_model(
        cls, tx, member_name=None, project_title=None, performed_by_name=""
    ) -> "TransactionResponse":
        """
        Convertit un objet Transaction SQLAlchemy en TransactionResponse.
        Les noms sont passés en paramètre car ils viennent de jointures
        que le service a résolues.
        """
        return cls(
            id=str(tx.id),
            type=tx.type,
            amount=float(tx.amount),
            balance_after=float(tx.balance_after),
            description=tx.description,
            member_name=member_name,
            project_title=project_title,
            performed_by_name=performed_by_name,
            status=tx.status,
            performed_at=tx.performed_at.isoformat(),
        )
