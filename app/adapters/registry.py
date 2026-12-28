from __future__ import annotations

import asyncio
from typing import Any

import httpx

from app.adapters.base import RegistryAdapter, UnsupportedRegionError
from app.adapters.eu_vies_gleif import EUViesGleifAdapter
from app.adapters.gb_companies_house import UKCompaniesHouseAdapter
from app.adapters.ng_cac import NigeriaCACAdapter
from app.adapters.sg_acra import SingaporeACRAAdapter
from app.adapters.us_sec_gleif import USSecGleifAdapter
from app.core.config import Settings
from app.models.schemas import RegionInfo


class AdapterRegistry:
    """Factory mapping region codes to RegistryAdapter plugins.

    Only regions both registered here AND present in `settings.ALLOWED_REGIONS`
    are permitted to execute, enforcing strict SSRF and scope control.
    """

    def __init__(self) -> None:
        self._adapters: dict[str, type[RegistryAdapter]] = {}

    def register(self, adapter_cls: type[RegistryAdapter]) -> None:
        code = adapter_cls.region_code.strip().upper()
        if len(code) != 2 or not code.isalpha():
            raise ValueError(f"Adapter {adapter_cls.__name__} has invalid region_code: {code!r}")
        self._adapters[code] = adapter_cls

    def is_registered(self, region_code: str) -> bool:
        return region_code.strip().upper() in self._adapters

    def get_adapter(
        self,
        region_code: str,
        *,
        settings: Settings,
        http_client: httpx.AsyncClient,
        browser: Any | None,
        semaphore: asyncio.Semaphore,
    ) -> RegistryAdapter:
        normalized = region_code.strip().upper()
        allowed = [code.upper() for code in settings.ALLOWED_REGIONS]

        if normalized not in allowed or normalized not in self._adapters:
            enabled = [code for code in allowed if code in self._adapters]
            raise UnsupportedRegionError(normalized, enabled)

        adapter_cls = self._adapters[normalized]
        common_kwargs: dict[str, Any] = {
            "http_client": http_client,
            "browser": browser,
            "semaphore": semaphore,
            "timeout_seconds": settings.REQUEST_TIMEOUT_SECONDS,
            "mock_mode": settings.MOCK_MODE,
            "sensitive_values": settings.sensitive_values,
        }

        if issubclass(adapter_cls, UKCompaniesHouseAdapter):
            return adapter_cls(
                **common_kwargs,
                api_key=settings.COMPANIES_HOUSE_API_KEY,
            )
        if issubclass(adapter_cls, USSecGleifAdapter):
            return adapter_cls(
                **common_kwargs,
                sec_user_agent=settings.SEC_USER_AGENT,
                gleif_base_url=settings.GLEIF_BASE_URL,
            )
        if issubclass(adapter_cls, EUViesGleifAdapter):
            return adapter_cls(
                **common_kwargs,
                vies_base_url=settings.VIES_BASE_URL,
                gleif_base_url=settings.GLEIF_BASE_URL,
            )
        if issubclass(adapter_cls, SingaporeACRAAdapter):
            return adapter_cls(
                **common_kwargs,
                api_key=settings.DATA_GOV_SG_API_KEY,
            )
        return adapter_cls(**common_kwargs)

    def list_enabled_regions(self, *, settings: Settings) -> list[RegionInfo]:
        regions: list[RegionInfo] = []
        for code in settings.ALLOWED_REGIONS:
            adapter_cls = self._adapters.get(code.upper())
            if adapter_cls is None:
                continue
            regions.append(
                RegionInfo(
                    code=adapter_cls.region_code,
                    name=adapter_cls.region_name,
                    registry_name=adapter_cls.registry_name,
                    coverage_level=adapter_cls.coverage_level,
                    adapter_version=adapter_cls.adapter_version,
                    supported_lookup_types=list(adapter_cls.supported_lookup_types),
                    mock_mode=settings.MOCK_MODE,
                )
            )
        return regions


def build_default_registry() -> AdapterRegistry:
    """Create the default adapter registry with built-in multi-region plugins."""
    registry = AdapterRegistry()
    registry.register(NigeriaCACAdapter)        # NG
    registry.register(UKCompaniesHouseAdapter)  # GB
    registry.register(USSecGleifAdapter)        # US
    registry.register(EUViesGleifAdapter)       # EU
    registry.register(SingaporeACRAAdapter)     # SG
    return registry
