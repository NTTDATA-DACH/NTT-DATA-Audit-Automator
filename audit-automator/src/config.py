# src/config.py
import logging
import os
from dataclasses import dataclass
from typing import Optional
try:
    from dotenv import load_dotenv
except ImportError:  # python-dotenv is only needed for local .env files; cloud sets env directly
    def load_dotenv(*args, **kwargs):
        return False

from src.constants import AUDIT_TYPE_ALIASES, AUDIT_TYPE_ERST, VALID_AUDIT_TYPES


def normalize_audit_type(raw: str) -> str:
    """Normalize `AUDIT_TYPE` and warn explicitly on legacy `'Zertifizierungsaudit'`."""
    cleaned = (raw or "").strip()
    if cleaned in VALID_AUDIT_TYPES:
        return cleaned
    if cleaned in AUDIT_TYPE_ALIASES:
        return AUDIT_TYPE_ALIASES[cleaned]
    if cleaned == "Zertifizierungsaudit":
        logging.warning(
            "AUDIT_TYPE='Zertifizierungsaudit' does not distinguish initial vs. re-certification; "
            f"mapping to '{AUDIT_TYPE_ERST}'. Set 'Erst-Zertifizierung' or 'Re-Zertifizierung' explicitly."
        )
        return AUDIT_TYPE_ERST
    logging.warning(
        f"Unrecognised AUDIT_TYPE={cleaned!r}; expected one of {', '.join(VALID_AUDIT_TYPES)}."
    )
    return cleaned


@dataclass(frozen=True)
class AppConfig:
    """
    Dataclass to hold all application configuration. It's frozen to prevent
    accidental modification after initialization.
    """
    gcp_project_id: str
    source_prefix: str
    output_prefix: str
    audit_type: str
    doc_ai_processor_name: str
    max_concurrent_ai_requests: int
    is_test_mode: bool
    bucket_name: Optional[str] = None 

def load_config_from_env() -> AppConfig:
    """
    Loads configuration from environment variables, validates them,
    and returns a frozen AppConfig dataclass.

    Raises:
        ValueError: If a required environment variable is missing.

    Returns:
        AppConfig: The validated application configuration.
    """
    # Load .env file for local development. In a cloud environment, these
    # will be set directly.
    load_dotenv()

    # REGION is deliberately absent: nothing in the application reads it. Vertex AI is
    # pinned to the "global" endpoint, GCS takes no region, and Document AI derives its
    # location from the processor name. The deploy scripts still use their own REGION
    # for `gcloud run jobs --region`.
    required_vars = [
        "GCP_PROJECT_ID", "SOURCE_PREFIX", "OUTPUT_PREFIX", "AUDIT_TYPE", "DOC_AI_PROCESSOR_NAME", "BUCKET_NAME"
    ]
    
    config_values = {}
    for var in required_vars:
        value = os.getenv(var)
        if not value:
            raise ValueError(f"Configuration Error: Missing required environment variable: {var}")
        # Convert to lowercase to match dataclass fields
        config_values[var.lower()] = value

    config_values["audit_type"] = normalize_audit_type(config_values["audit_type"])

    # Handle special case and boolean variables
    config_values["is_test_mode"] = os.getenv("TEST", "false").lower() == "true"
    
    # Load the concurrency limit, defaulting to 5 if not set or invalid. It must be at
    # least 1: asyncio.Semaphore(0) never admits anyone, so the first AI call would
    # wait forever with no log line and no timeout.
    max_reqs_str = os.getenv("MAX_CONCURRENT_AI_REQUESTS", "5")
    if max_reqs_str.isdigit() and int(max_reqs_str) >= 1:
        config_values["max_concurrent_ai_requests"] = int(max_reqs_str)
    else:
        logging.warning(
            f"MAX_CONCURRENT_AI_REQUESTS={max_reqs_str!r} is not a positive integer. Falling back to 5."
        )
        config_values["max_concurrent_ai_requests"] = 5

    return AppConfig(**config_values)

# NOTE: configuration is built explicitly by the application entrypoint (src/main.py)
# via load_config_from_env(). It is intentionally NOT constructed at import time, so the
# package stays importable for tests and tooling without a full GCP environment present.