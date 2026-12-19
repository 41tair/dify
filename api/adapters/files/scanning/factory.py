from collections.abc import Mapping
from typing import Any

from adapters.files.scanning.base import FileScanner
from adapters.files.scanning.scanners.api import CustomEndpointScanner
from adapters.files.scanning.scanners.cloudmersive import CloudmersiveScanner
from adapters.files.scanning.scanners.metadefender import MetaDefenderScanner
from adapters.files.scanning.scanners.scanii import ScaniiScanner
from domain.files.scanning import ScanProviderType

SCANNER_CLASSES: Mapping[ScanProviderType, type[FileScanner]] = {
    ScanProviderType.CLOUDMERSIVE: CloudmersiveScanner,
    ScanProviderType.SCANII: ScaniiScanner,
    ScanProviderType.METADEFENDER: MetaDefenderScanner,
    ScanProviderType.API: CustomEndpointScanner,
}
"""Every scanner, in the order the console lists them. Add a scanner by adding a class here."""


def scanner_class(provider_type: ScanProviderType) -> type[FileScanner]:
    return SCANNER_CLASSES[provider_type]


def create_scanner(
    provider_type: ScanProviderType, *, credentials: Mapping[str, str], config: Mapping[str, Any]
) -> FileScanner:
    return SCANNER_CLASSES[provider_type](credentials, config)
