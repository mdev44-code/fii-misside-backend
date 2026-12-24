import asyncio
import sys

from argon2 import PasswordHasher
from sqlalchemy import select

_hasher = PasswordHasher()


async def seed() -> None:
    from app.config import settings
    from app.infrastructure.database.models import AssociationSettings, Member
    from app.infrastructure.database.session import AsyncSessionLocal
    from app.shared.enums import MemberStatus, Role
    from app.shared.phone import canonicalize_phone

    if not settings.first_admin_phone:
        print("❌ FIRST_ADMIN_PHONE non configuré dans .env")
        print("   Ajoutez : FIRST_ADMIN_PHONE=+221XXXXXXXXX")
        sys.exit(1)

    # Canonicalisation E.164 obligatoire : la variable doit contenir l'indicatif,
    # comme pour toute écriture. Pas de région par défaut ici.
    try:
        admin_phone = canonicalize_phone(settings.first_admin_phone, default_region=None)
    except ValueError as exc:
        print(f"❌ FIRST_ADMIN_PHONE invalide : {exc}")
        sys.exit(1)

    if not settings.first_admin_password:
        print(
            "❌ FIRST_ADMIN_PASSWORD est vide. "
            "Définis-le dans l'environnement avant de lancer le seed."
        )
        sys.exit(1)

    async with AsyncSessionLocal() as db:
        # ── Vérifie si un admin existe déjà ──────────────────────────────────
        result = await db.execute(select(Member).where(Member.role == Role.ADMIN))
        existing_admin = result.scalar_one_or_none()

        if existing_admin:
            print(f"ℹ️  Un administrateur existe déjà : {existing_admin.full_name}")
            print("   Seed ignoré.")
        else:
            # ── Crée le premier admin ─────────────────────────────────────────
            admin = Member(
                full_name="Madina Diallo",
                phone_number=admin_phone,
                email=settings.first_admin_email or None,
                password_hash=_hasher.hash(settings.first_admin_password),
                role=Role.ADMIN,
                status=MemberStatus.ACTIVE,
            )
            db.add(admin)
            print("✅ Administrateur créé :")
            print(f"   Téléphone : {admin_phone}")
            if settings.first_admin_email:
                print(f"   Email     : {settings.first_admin_email}")
            print("   Mot de passe : celui défini dans FIRST_ADMIN_PASSWORD")
            print("   ⚠️  Changez ce mot de passe immédiatement !")

        # ── Crée les settings par défaut si absents ───────────────────────────
        settings_result = await db.execute(select(AssociationSettings))
        if not settings_result.scalar_one_or_none():
            asso_settings = AssociationSettings(
                contribution_mode=settings.contribution_mode,
                fixed_amount=(
                    settings.contribution_fixed_amount
                    if settings.contribution_mode == "fixed"
                    else None
                ),
                currency="XOF",
            )
            db.add(asso_settings)
            print(
                f"\n✅ Paramètres association créés :"
                f"\n   Mode cotisation : {settings.contribution_mode}"
            )

        await db.commit()
        print("\n🎉 Seed terminé avec succès !")


if __name__ == "__main__":
    asyncio.run(seed())
