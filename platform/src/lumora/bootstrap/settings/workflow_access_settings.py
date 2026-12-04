"""Control-plane storage and workflow-access policy settings (ADR-0002 Zero-Vault)."""

from base64 import b64decode

from pydantic import AliasChoices, Field, SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict

from lumora.services.reviews.contracts import ReviewPolicy
from lumora.services.verification.models import VerificationPolicy


class WorkflowAccessSettings(BaseSettings):
    model_config = SettingsConfigDict(
        env_prefix="LUMORA_", extra="ignore", populate_by_name=True, hide_input_in_errors=True
    )
    mongo_uri: SecretStr = Field(
        default=SecretStr("mongodb://localhost:27017"),
        validation_alias=AliasChoices("LUMORA_MONGO_URI", "MONGO_URI"),
    )
    mongo_database: str = Field(
        default="lumora",
        validation_alias=AliasChoices("LUMORA_MONGO_DATABASE", "MONGO_DATABASE"),
    )
    redis_url: SecretStr = Field(
        default=SecretStr("redis://localhost:6379/0"),
        validation_alias=AliasChoices("LUMORA_REDIS_URL", "REDIS_URL"),
    )
    credential_encryption_key: SecretStr = Field(
        default=SecretStr(""),
        validation_alias=AliasChoices(
            "LUMORA_CREDENTIAL_ENCRYPTION_KEY", "CREDENTIAL_ENCRYPTION_KEY"
        ),
    )
    reviews_enabled: bool = False
    verification_enabled: bool = False
    artifact_workflow_enabled: bool = False
    artifact_max_bytes: int = Field(default=67_108_864, ge=1, le=1_073_741_824)
    recoverable_credential_issuance: bool = False
    review_policies: dict[str, ReviewPolicy] = Field(default_factory=dict, max_length=128)
    verification_policies: dict[str, VerificationPolicy] = Field(
        default_factory=dict, max_length=128
    )

    def validate_workflow_key(self) -> None:
        if not self.recoverable_credential_issuance:
            return
        if not (
            self.reviews_enabled or self.verification_enabled or self.artifact_workflow_enabled
        ):
            raise ValueError("Recoverable credential issuance requires workflow access services")
        if not self.credential_encryption_key.get_secret_value():
            raise ValueError("Recoverable credential issuance requires an encryption key")
        try:
            valid = (
                len(
                    b64decode(
                        self.credential_encryption_key.get_secret_value(),
                        altchars=b"-_",
                        validate=True,
                    )
                )
                == 32
            )
        except ValueError:
            valid = False
        if not valid:
            raise ValueError("Recoverable credential issuance requires a valid encryption key")
