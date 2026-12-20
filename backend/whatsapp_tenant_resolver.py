"""
whatsapp_tenant_resolver.py — Safe, Fail-Closed Multi-Tenant Resolution Engine
Resolves incoming WhatsApp messages to an unambiguous active Gym tenant.

Phase 2.3.3 — Tenant Resolution

Resolution order:
1. Dedicated phone_number_id routing (only if a verified mapping exists)
2. Business tag in message text (strictly delimited, e.g. [BIZ:42])
3. Sender phone matching across Member and Lead records
4. Fail closed (no match or ambiguous)

NOT IMPLEMENTED (prerequisites missing):
- Dedicated phone_number_id mapping: The current architecture uses a single shared
  platform number (env WHATSAPP_PHONE_NUMBER_ID). No per-tenant mapping table exists.
  The shared platform number does NOT identify an individual Gym.
- Session-based routing: No persistent, tenant-scoped session model with expiration
  rules exists in the current codebase.
- Sequential-ID tags / HMAC tags: No storefront-generated HMAC secret or configuration
  exists. Only strictly delimited [BIZ:<id>] / [GYM:<id>] tags are supported.
"""

from dataclasses import dataclass
from typing import Optional, Set, Dict
from datetime import date
import os
import re
import logging
from sqlalchemy.orm import Session
import models

logger = logging.getLogger("whatsapp_tenant_resolver")

# Strictly delimited tag format: e.g. [BIZ:123] or [GYM:123]
# Rejects nested brackets like [[BIZ:123]] via negative lookbehind and lookahead
TAG_PATTERN = re.compile(r"(?<!\[)\[(?:BIZ|GYM):(\d{1,8})\](?!\])", re.IGNORECASE)

# Dedicated phone_number_id → gym_id mapping.
# Currently empty: the shared platform WHATSAPP_PHONE_NUMBER_ID does NOT map
# to any individual Gym. Only populated if a verified Meta phone_number_id is
# configured for a specific tenant.
_DEDICATED_PHONE_NUMBER_MAP: Dict[str, int] = {}


@dataclass
class TenantResolutionResult:
    gym_id: Optional[int]
    resolution_method: str  # "DEDICATED_NUMBER", "PHONE", "TAG", "UNRESOLVED"
    is_ambiguous: bool
    can_proceed: bool
    can_access_private_data: bool = False
    is_authenticated_customer: bool = False
    reason: Optional[str] = None


def normalize_phone_variants(phone: str) -> Set[str]:
    """
    Normalizes phone string into clean digit variants for matching.
    Includes raw digits, 10-digit format, and 91-prefixed 12-digit format.
    Does not assume 10-digit numbers are globally unique.
    """
    if not phone:
        return set()

    digits = re.sub(r"\D", "", phone.strip())
    if not digits:
        return set()

    variants = {digits}
    if len(digits) == 10:
        variants.add("91" + digits)
    elif len(digits) == 12 and digits.startswith("91"):
        variants.add(digits[2:])

    return variants


def is_gym_subscription_eligible(gym: models.Gym) -> bool:
    """
    Verifies that a Gym is eligible under repository subscription rules:
    - subscription_status in ('active', 'trial')
    - If subscription_end is set, it must be >= today
    """
    if not gym:
        return False

    status = (gym.subscription_status or "").lower()
    if status not in ("active", "trial"):
        return False

    if gym.subscription_end:
        today = date.today()
        if gym.subscription_end < today:
            return False

    return True


def _resolve_by_dedicated_number(phone_number_id: Optional[str]) -> Optional[TenantResolutionResult]:
    """
    Attempts to resolve tenant via dedicated phone_number_id mapping.
    Only returns a result if the phone_number_id is present in the verified
    dedicated mapping. The shared platform number is explicitly excluded.

    Returns None if no dedicated mapping matches (caller should continue
    to next resolution method).
    """
    if not phone_number_id:
        return None

    pnid = str(phone_number_id).strip()
    if not pnid:
        return None

    # Check if this is the shared platform number — never use it for tenant ID
    shared_pnid = os.getenv("WHATSAPP_PHONE_NUMBER_ID", "")
    if shared_pnid and pnid == shared_pnid.strip():
        # This is the shared platform number, not a dedicated tenant number
        return None

    # Look up in verified dedicated mapping
    gym_id = _DEDICATED_PHONE_NUMBER_MAP.get(pnid)
    if gym_id is not None:
        return TenantResolutionResult(
            gym_id=gym_id,
            resolution_method="DEDICATED_NUMBER",
            is_ambiguous=False,
            can_proceed=True,
            can_access_private_data=False,
            is_authenticated_customer=False,
            reason="Matched verified dedicated phone_number_id mapping"
        )

    # phone_number_id is not in dedicated map — don't assume it identifies a tenant
    return None


def resolve_tenant(
    db: Session,
    from_phone: Optional[str],
    text_body: Optional[str],
    phone_number_id: Optional[str] = None
) -> TenantResolutionResult:
    """
    Resolves the target Gym tenant for an incoming message using a fail-closed strategy.

    Resolution Order:
    1. Dedicated phone_number_id mapping (verified per-tenant numbers only):
       - Only used if the phone_number_id maps to exactly one active tenant in
         _DEDICATED_PHONE_NUMBER_MAP.
       - The shared platform number (WHATSAPP_PHONE_NUMBER_ID) is excluded.
       - Dedicated number alone does not grant customer authentication.
    2. Sender Phone Matching (Active Member & Lead records):
       - Excludes historical inactive members (is_active == False) from active-member routing.
       - Collects distinct active gym IDs across active Member and Lead records.
       - Resolves ONLY when exactly 1 eligible active gym matches.
       - If > 1 gym matches, marks ambiguous and FAILS CLOSED.
       - If a tag is also present, it must match the resolved gym; spoofed/mismatched tags fail closed.
    3. Business Tag in text_body for Unknown Senders:
       - Tag alone does not prove customer identity or authorize private data access.
       - Valid tags from unknown senders are classified as untrusted public-lead candidates
         with can_access_private_data=False and can_proceed=False (automated replies disabled).
       - Invalid/expired/missing tags fail closed.

    If resolution cannot be determined with 100% certainty, returns can_proceed=False.
    """
    # 1. Dedicated phone_number_id routing
    dedicated_result = _resolve_by_dedicated_number(phone_number_id)
    if dedicated_result is not None:
        # Verify the gym still exists and is eligible
        gym = db.query(models.Gym).filter(models.Gym.id == dedicated_result.gym_id).first()
        if gym and is_gym_subscription_eligible(gym):
            logger.info(f"Tenant resolved via dedicated phone_number_id: gym_id={gym.id}")
            return dedicated_result
        else:
            logger.warning(f"Dedicated phone_number_id mapped to inactive/missing gym_id={dedicated_result.gym_id}")
            return TenantResolutionResult(
                gym_id=None,
                resolution_method="DEDICATED_NUMBER",
                is_ambiguous=False,
                can_proceed=False,
                can_access_private_data=False,
                is_authenticated_customer=False,
                reason=f"Dedicated number maps to inactive or non-existent gym ({dedicated_result.gym_id})"
            )

    # Check for strictly delimited business tag in message text
    tag_candidate_id: Optional[int] = None
    has_tag = False
    if text_body:
        tag_match = TAG_PATTERN.search(text_body)
        if tag_match:
            has_tag = True
            try:
                tag_candidate_id = int(tag_match.group(1))
            except Exception:
                tag_candidate_id = None

    # 2. Sender phone matching (across active Member and Lead records)
    variants = normalize_phone_variants(from_phone or "")
    if variants:
        # Phase 2.3.5 FIX 3: Exclude inactive membership records from active-member routing
        member_gym_ids: Set[int] = set()
        member_rows = db.query(models.Member.gym_id).filter(
            models.Member.phone.in_(variants),
            models.Member.is_active == True
        ).all()
        for r in member_rows:
            if r[0] is not None:
                member_gym_ids.add(r[0])

        # Collect distinct gym IDs for matching leads
        lead_gym_ids: Set[int] = set()
        lead_rows = db.query(models.Lead.gym_id).filter(
            models.Lead.phone.in_(variants)
        ).all()
        for r in lead_rows:
            if r[0] is not None:
                lead_gym_ids.add(r[0])

        # Union of distinct matching gym IDs
        candidate_gym_ids = member_gym_ids.union(lead_gym_ids)

        if candidate_gym_ids:
            # Filter for eligible gyms under subscription rules
            eligible_gyms = db.query(models.Gym).filter(
                models.Gym.id.in_(candidate_gym_ids)
            ).all()

            active_matched_ids = {g.id for g in eligible_gyms if is_gym_subscription_eligible(g)}

            # Single match: Unambiguous active business matched by verified sender phone!
            if len(active_matched_ids) == 1:
                resolved_id = list(active_matched_ids)[0]

                # Phase 2.3.5 FIX 1: If sender included a tag, verify it doesn't conflict
                if has_tag and tag_candidate_id is not None:
                    if tag_candidate_id != resolved_id:
                        logger.warning(
                            f"Tag spoofing/mismatch: sender {from_phone} is customer of gym {resolved_id} "
                            f"but sent tag [BIZ:{tag_candidate_id}]. Denying private tenant access."
                        )
                        return TenantResolutionResult(
                            gym_id=None,
                            resolution_method="TAG",
                            is_ambiguous=False,
                            can_proceed=False,
                            can_access_private_data=False,
                            is_authenticated_customer=False,
                            reason=f"Spoofed or mismatched tag [{tag_candidate_id}]: tag cannot authorize access to another business"
                        )

                logger.info(f"Tenant resolved via verified sender phone: gym_id={resolved_id}")
                return TenantResolutionResult(
                    gym_id=resolved_id,
                    resolution_method="PHONE",
                    is_ambiguous=False,
                    can_proceed=True,
                    can_access_private_data=True,
                    is_authenticated_customer=True,
                    reason="Unambiguous single active business matched by verified sender phone"
                )

            # Multiple matches: AMBIGUOUS COLLISION -> FAIL CLOSED
            elif len(active_matched_ids) > 1:
                logger.warning(
                    f"Ambiguous tenant collision: sender {from_phone} matches {len(active_matched_ids)} businesses: {active_matched_ids}."
                )
                return TenantResolutionResult(
                    gym_id=None,
                    resolution_method="PHONE",
                    is_ambiguous=True,
                    can_proceed=False,
                    can_access_private_data=False,
                    is_authenticated_customer=False,
                    reason=f"Sender phone matches multiple active businesses: {sorted(active_matched_ids)}"
                )

    # 3. Business Tag in text_body for Unknown Senders (Phase 2.3.5 FIX 1)
    if has_tag:
        if tag_candidate_id is not None:
            gym = db.query(models.Gym).filter(models.Gym.id == tag_candidate_id).first()
            if gym and is_gym_subscription_eligible(gym):
                # Tag-only unknown sender: explicitly classified as untrusted public-lead candidate.
                # Must NOT authorize access to private tenant data, authenticated customer actions,
                # bookings, or automated replies (can_proceed=False, can_access_private_data=False).
                logger.info(f"Tenant classified via untrusted business tag: gym_id={gym.id} (untrusted public-lead candidate)")
                return TenantResolutionResult(
                    gym_id=gym.id,
                    resolution_method="TAG",
                    is_ambiguous=False,
                    can_proceed=False,
                    can_access_private_data=False,
                    is_authenticated_customer=False,
                    reason="Untrusted tag-only sender: classified as untrusted public-lead candidate (private data access and automated replies disabled)"
                )
            else:
                logger.warning(f"Business tag [BIZ:{tag_candidate_id}] rejected: inactive, expired, or non-existent.")
                return TenantResolutionResult(
                    gym_id=None,
                    resolution_method="TAG",
                    is_ambiguous=False,
                    can_proceed=False,
                    can_access_private_data=False,
                    is_authenticated_customer=False,
                    reason=f"Business referenced in tag ({tag_candidate_id}) is inactive or does not exist"
                )
        else:
            return TenantResolutionResult(
                gym_id=None,
                resolution_method="TAG",
                is_ambiguous=False,
                can_proceed=False,
                can_access_private_data=False,
                is_authenticated_customer=False,
                reason="Malformed business tag"
            )

    # 4. Fail-Closed Default
    logger.info(f"Tenant resolution failed closed for sender {from_phone}: no tag or matching active business.")
    return TenantResolutionResult(
        gym_id=None,
        resolution_method="UNRESOLVED",
        is_ambiguous=False,
        can_proceed=False,
        can_access_private_data=False,
        is_authenticated_customer=False,
        reason="No matching active business found"
    )
