import os
import re
from typing import Literal, Optional
import uuid

from fastapi import FastAPI, HTTPException
from fastapi.middleware.cors import CORSMiddleware
import httpx
from pydantic import BaseModel, field_validator, model_validator
import uvicorn

CUSTOMER_APP_URL = os.getenv("CUSTOMER_APP_URL", "http://localhost:8101")
LOYALTY_APP_URL = os.getenv("LOYALTY_APP_URL", "http://localhost:8102")

EMAIL_REGEX = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
VALID_TIERS = ("Bronze", "Silver", "Gold", "Platinum")

app = FastAPI(title="Integration Application", version="1.0.0")

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)


def _clean_optional(value: Optional[str]) -> Optional[str]:
    if value is None:
        return None
    stripped = value.strip()
    return stripped if stripped else None


class CustomerSubmission(BaseModel):
    first_name: str
    last_name: str
    email: str
    phone: str
    loyalty_id: Optional[str] = None
    loyalty_tier: Optional[Literal["Bronze", "Silver", "Gold", "Platinum"]] = None

    @field_validator("first_name", "last_name", "phone", mode="before")
    @classmethod
    def require_non_empty(cls, value: object, info) -> str:
        if not isinstance(value, str) or not value.strip():
            raise ValueError(f"{info.field_name} must be a non-empty string.")
        return value.strip()

    @field_validator("email", mode="before")
    @classmethod
    def validate_email(cls, value: object) -> str:
        if not isinstance(value, str) or not value.strip():
            raise ValueError("email must be a non-empty string.")
        cleaned = value.strip()
        if not EMAIL_REGEX.match(cleaned):
            raise ValueError("email must be a valid email address.")
        return cleaned

    @field_validator("loyalty_id", "loyalty_tier", mode="before")
    @classmethod
    def normalize_optional_fields(cls, value: object) -> Optional[str]:
        if value is None:
            return None
        if isinstance(value, str):
            return _clean_optional(value)
        raise ValueError("Field must be a string or null.")

    @model_validator(mode="after")
    def validate_loyalty_pair(self) -> "CustomerSubmission":
        has_id = self.loyalty_id is not None
        has_tier = self.loyalty_tier is not None
        if has_id != has_tier:
            raise ValueError(
                "Both loyalty_id and loyalty_tier must be provided together, or both omitted."
            )
        return self


@app.get("/health")
def health() -> dict[str, str]:
    return {"status": "ok", "service": "integration-app"}


@app.post("/api/submit-customer")
async def submit_customer(payload: CustomerSubmission) -> dict:
    # validate-info step
    correlation_id = str(uuid.uuid4())
    has_loyalty = payload.loyalty_id is not None and payload.loyalty_tier is not None

    customer_payload = {
        "first_name": payload.first_name,
        "last_name": payload.last_name,
        "email": payload.email,
        "phone": payload.phone,
        "loyalty_id": payload.loyalty_id if has_loyalty else None,
    }

    async with httpx.AsyncClient(timeout=10.0, trust_env=False) as client:
        # Always dispatch to Customer App (never send loyalty_tier)
        try:
            customer_resp = await client.post(
                f"{CUSTOMER_APP_URL}/api/customers",
                json=customer_payload,
            )
            customer_resp.raise_for_status()
            customer_result = customer_resp.json()
        except httpx.HTTPStatusError as exc:
            raise HTTPException(
                status_code=502,
                detail={
                    "correlation_id": correlation_id,
                    "service": "customer-app",
                    "error": f"Customer App returned HTTP {exc.response.status_code}",
                    "downstream_detail": exc.response.text,
                },
            ) from exc
        except httpx.RequestError as exc:
            raise HTTPException(
                status_code=502,
                detail={
                    "correlation_id": correlation_id,
                    "service": "customer-app",
                    "error": f"Failed to reach Customer App: {exc}",
                },
            ) from exc

        # Conditionally dispatch to Loyalty App
        loyalty_result = None
        if has_loyalty:
            loyalty_payload = {
                "loyalty_id": payload.loyalty_id,
                "loyalty_tier": payload.loyalty_tier,
                "first_name": payload.first_name,
                "last_name": payload.last_name,
            }
            try:
                loyalty_resp = await client.post(
                    f"{LOYALTY_APP_URL}/api/loyalty",
                    json=loyalty_payload,
                )
                loyalty_resp.raise_for_status()
                loyalty_result = loyalty_resp.json()
            except httpx.HTTPStatusError as exc:
                raise HTTPException(
                    status_code=502,
                    detail={
                        "correlation_id": correlation_id,
                        "service": "loyalty-app",
                        "error": f"Loyalty App returned HTTP {exc.response.status_code}",
                        "downstream_detail": exc.response.text,
                    },
                ) from exc
            except httpx.RequestError as exc:
                raise HTTPException(
                    status_code=502,
                    detail={
                        "correlation_id": correlation_id,
                        "service": "loyalty-app",
                        "error": f"Failed to reach Loyalty App: {exc}",
                    },
                ) from exc

    return {
        "correlation_id": correlation_id,
        "has_loyalty": has_loyalty,
        "loyalty_routing_status": "routed_to_loyalty_app" if has_loyalty else "skipped",
        "customer": customer_result,
        "loyalty": loyalty_result,
    }


if __name__ == "__main__":
    uvicorn.run(app, host="0.0.0.0", port=8100)
