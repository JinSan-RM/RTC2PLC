"""Select the direct connection backend shared by the CLI and Workbench."""

from __future__ import annotations

from collections.abc import Mapping

from .base import CameraProvider
from .profiles import CAMERA_MODELS, acquisition_defaults, normalize_camera_model
from .local_network import AUTO_VALUE_TOKENS

_LEGACY_LUMO_BACKENDS = {"native": "sdk", "gige_raw": "gige"}
_DIRECT_CAMERA_LABELS = {"gige": "GigE Vision", "sdk": "Lumo SDK"}


def camera_connection_label(provider_name: str, *, backend: str | None = None) -> str:
    """Name the camera backend for display independently of its provider key."""
    if provider_name == "gige_raw":
        return _DIRECT_CAMERA_LABELS["gige"]
    if provider_name == "lumo_native":
        return _DIRECT_CAMERA_LABELS["sdk"]
    if provider_name == "lumo":
        return _DIRECT_CAMERA_LABELS.get(backend or "", "Direct Camera")
    return provider_name


def direct_camera_backend(config: Mapping[str, object], args: object | None = None) -> str:
    model = normalize_camera_model(config.get("camera_model"))
    override = getattr(args, "camera_backend", None)
    configured = config.get("camera_backend")
    default = "sdk"
    if model == "fx10plus":
        override = override or getattr(args, "fx10_backend", None)
        configured = configured or config.get("fx10_backend")
        default = "gige"
    legacy_override = str(getattr(args, "lumo_provider_mode", None) or "").strip().lower()
    if legacy_override:
        override = override or _LEGACY_LUMO_BACKENDS.get(legacy_override, legacy_override)
    lumo = config.get("lumo")
    legacy_configured = ""
    if isinstance(lumo, Mapping):
        legacy_configured = str(lumo.get("provider_mode") or "").strip().lower()
    # Existing FX10+ profiles used native as a compatibility setting for the SDK.
    if legacy_configured == "native":
        legacy_configured = ""
    configured = configured or _LEGACY_LUMO_BACKENDS.get(legacy_configured, legacy_configured)
    backend = str(override or configured or default).strip().lower()
    if backend not in {"gige", "sdk"}:
        raise ValueError(f"Invalid {CAMERA_MODELS[model]} backend {backend!r}. Choose gige or sdk.")
    return backend


def build_gige_provider(args: object, config: Mapping[str, object]) -> CameraProvider:
    from .gige_provider import GigECameraProvider, GigEFX10CameraProvider

    model = normalize_camera_model(config.get("camera_model"))
    connection = config.get("lumo")
    connection = connection if isinstance(connection, Mapping) else {}
    stream = config.get("breeze_compat")
    stream = stream if isinstance(stream, Mapping) else {}
    gige = config.get("gige")
    gige = gige if isinstance(gige, Mapping) else {}

    def connection_option(
        argument: str, key: str | None, fallback: str | None = None
    ) -> str | None:
        values = (
            getattr(args, argument, None),
            connection.get(key) if key is not None else None,
            connection.get(fallback) if fallback else None,
        )
        for value in values:
            if value is not None:
                text = str(value).strip()
                if text and text.lower() not in AUTO_VALUE_TOKENS:
                    return text
        return None

    if getattr(args, "trigger_mode", False) or stream.get("trigger_mode", False):
        raise ValueError(
            f"{CAMERA_MODELS[model]} GigE capture requires free-running acquisition. "
            "Use the SDK for trigger mode."
        )
    gain = gige.get("gain")
    defaults = acquisition_defaults(model)
    default_spectral = defaults["binning_spectral"]
    if model == "fx10plus":
        default_spectral = stream.get("binning_spectral", default_spectral)
    # Older FX17e snapshots can contain a stale SDK link-local address.
    # Canonical GigE settings may intentionally configure an explicit camera IP.
    configured_backend = str(config.get("camera_backend") or "").strip().lower()
    use_configured_ip = model == "fx10plus" or configured_backend == "gige"
    options = dict(
        ip_address=connection_option("lumo_ip", "ip_address" if use_configured_ip else None),
        interface_name=connection_option("lumo_interface", "interface_name"),
        mac_address=connection_option("lumo_mac", "mac_address", "target_mac_address"),
        serial_number=connection_option("lumo_serial", "serial_number"),
        timeout_ms=int(
            getattr(args, "lumo_timeout_ms", None) or connection.get("grab_timeout_ms", 5000)
        ),
        binning_spectral=int(
            getattr(args, "binning_spectral", None)
            or gige.get("binning_spectral", default_spectral)
        ),
        binning_spatial=int(
            getattr(args, "binning_spatial", None)
            or gige.get("binning_spatial", stream.get("binning_spatial", defaults["binning_spatial"]))
        ),
        gain=float(gain) if gain is not None else None,
    )
    if model == "fx10plus":
        return GigEFX10CameraProvider(**options)
    return GigECameraProvider(camera_model=model, **options)
