from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.models import PaymentProviderConfig, RobokassaSettings, Staff
from app.services.payments import (
    PaymentConfigError,
    ProviderRuntimeConfig,
    load_provider_config,
    save_provider_config,
)
from app.services.robokassa import HASH_ALGORITHMS, empty_robokassa_config
from app.services.secret_box import SecretBoxError, key_configured
from panel.audit import write_audit
from panel.auth import csrf_guard, require_perm
from panel.deps import get_session
from panel.permissions import Perm

router = APIRouter(prefix="/api/robokassa", tags=["robokassa"], dependencies=[Depends(csrf_guard)])
manage = require_perm(Perm.ROBOKASSA_MANAGE)


def _response(cfg: ProviderRuntimeConfig, *, source: str) -> dict:
    defaults = empty_robokassa_config()
    shop_id = str(cfg.public.get("shop_id", defaults.shop_id))
    hash_algorithm = str(cfg.public.get("hash_algorithm", defaults.hash_algorithm))
    is_test = bool(cfg.public.get("is_test", defaults.test))
    password1_set = bool(cfg.secrets.get("password1", defaults.password1))
    password2_set = bool(cfg.secrets.get("password2", defaults.password2))
    return {
        "shop_id": shop_id,
        "hash_algorithm": hash_algorithm,
        "test": is_test,
        "password1_set": password1_set,
        "password2_set": password2_set,
        "configured": bool(shop_id.strip() and password1_set and password2_set),
        "encryption_configured": key_configured(),
        "source": source,
        "updated_at": cfg.updated_at.isoformat() if cfg.updated_at else None,
    }


@router.get("")
async def get_robokassa_settings(
    _: Staff = Depends(manage), session: AsyncSession = Depends(get_session)
):
    cfg = await load_provider_config(session, "robokassa")
    has_row = (
        await session.get(PaymentProviderConfig, "robokassa") is not None
        or await session.get(RobokassaSettings, 1) is not None
    )
    return _response(cfg, source="database" if has_row else "unset")


class SettingsBody(BaseModel):
    shop_id: str = Field(min_length=1, max_length=64)
    password1: str = Field(default="", max_length=256)
    password2: str = Field(default="", max_length=256)
    hash_algorithm: str = Field(default="MD5", max_length=16)
    test: bool = False


@router.put("")
async def set_robokassa_settings(
    body: SettingsBody,
    me: Staff = Depends(manage),
    session: AsyncSession = Depends(get_session),
):
    shop_id = body.shop_id.strip()
    algorithm = body.hash_algorithm.upper().replace("-", "").strip()
    if not shop_id:
        raise HTTPException(422, "Укажите идентификатор магазина")
    if algorithm not in HASH_ALGORITHMS:
        raise HTTPException(422, "Поддерживаются алгоритмы MD5, SHA1, SHA256 и SHA512")
    if not key_configured():
        raise HTTPException(
            503,
            "WEB_SESSION_SECRET не задан. Укажите одинаковый секрет для процессов bot и site.",
        )

    secrets_update: dict[str, str] = {}
    if body.password1.strip():
        secrets_update["password1"] = body.password1.strip()
    if body.password2.strip():
        secrets_update["password2"] = body.password2.strip()

    try:
        await save_provider_config(
            session,
            "robokassa",
            public_config={
                "shop_id": shop_id,
                "hash_algorithm": algorithm,
                "is_test": body.test,
            },
            secrets_update=secrets_update,
            actor_id=me.telegram_id,
        )
    except SecretBoxError:
        raise HTTPException(
            409,
            "Сохранённые пароли нельзя расшифровать. Введите оба пароля заново.",
        ) from None
    except PaymentConfigError as exc:
        raise HTTPException(422, str(exc)) from None

    cfg = await load_provider_config(session, "robokassa")
    if not cfg.secrets.get("password1") or not cfg.secrets.get("password2"):
        await session.rollback()
        raise HTTPException(422, "Введите оба пароля Robokassa")

    await write_audit(
        session,
        me,
        "robokassa.update",
        None,
        {"shop_id": shop_id, "hash_algorithm": algorithm, "test": body.test},
    )
    await session.commit()
    cfg = await load_provider_config(session, "robokassa")
    return _response(cfg, source="database")
