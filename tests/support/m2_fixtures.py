"""Deterministic synthetic identity, membership, and patient fixtures for M2 tests."""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from uuid import UUID, uuid4

from clinic_management.domain.access.enums import AccessScope, Permission, Role
from clinic_management.domain.access.grants import RoleGrant
from clinic_management.domain.access.membership import ClinicMembership
from clinic_management.domain.access.policy import AccessPolicy
from clinic_management.domain.access.principal import Principal
from clinic_management.domain.people.doctor_profile import DoctorProfile
from clinic_management.domain.people.patient import Patient
from clinic_management.domain.people.person import Person
from clinic_management.domain.people.staff_profile import StaffProfile
from clinic_management.domain.shared.contact import ContactInfo

FIXED_NOW = datetime(2026, 12, 1, 10, 0, tzinfo=UTC)
TEST_ISSUER = "https://omkjoxfboatmkudybpvm.supabase.co/auth/v1"
TEST_AUDIENCE = "authenticated"
TEST_SIGNING_KEY = "synthetic-unit-test-hmac-key-never-used-in-production"

CLINIC_A_ID = UUID("11111111-1111-4111-8111-111111111111")
CLINIC_B_ID = UUID("22222222-2222-4222-8222-222222222222")

DOCTOR_ACCOUNT_ID = UUID("aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaa1")
DOCTOR_PERSON_ID = UUID("aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaa2")
DOCTOR_STAFF_ID = UUID("aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaa3")
DOCTOR_PROFILE_ID = UUID("aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaa4")
DOCTOR_MEMBERSHIP_ID = UUID("aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaa5")

SECRETARY_ACCOUNT_ID = UUID("bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbb1")
SECRETARY_PERSON_ID = UUID("bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbb2")
SECRETARY_STAFF_ID = UUID("bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbb3")
SECRETARY_MEMBERSHIP_ID = UUID("bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbb5")

BILLING_ACCOUNT_ID = UUID("cccccccc-cccc-4ccc-8ccc-ccccccccccc1")
BILLING_PERSON_ID = UUID("cccccccc-cccc-4ccc-8ccc-ccccccccccc2")
BILLING_STAFF_ID = UUID("cccccccc-cccc-4ccc-8ccc-ccccccccccc3")
BILLING_MEMBERSHIP_ID = UUID("cccccccc-cccc-4ccc-8ccc-ccccccccccc5")

CLINIC_B_STAFF_ACCOUNT_ID = UUID("dddddddd-dddd-4ddd-8ddd-ddddddddddd1")
CLINIC_B_STAFF_PERSON_ID = UUID("dddddddd-dddd-4ddd-8ddd-ddddddddddd2")
CLINIC_B_STAFF_ID = UUID("dddddddd-dddd-4ddd-8ddd-ddddddddddd3")
CLINIC_B_MEMBERSHIP_ID = UUID("dddddddd-dddd-4ddd-8ddd-ddddddddddd5")


def _b64url(data: bytes) -> str:
    """Encode bytes as unpadded base64url."""
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def mint_hs256_jwt(
    *,
    sub: UUID,
    issuer: str = TEST_ISSUER,
    audience: str = TEST_AUDIENCE,
    issued_at: datetime = FIXED_NOW,
    expires_at: datetime | None = None,
    signing_key: str = TEST_SIGNING_KEY,
    session_id: UUID | None = None,
    auth_version: int | None = None,
) -> str:
    """Mint a deterministic HS256 JWT for unit testing token verification."""
    exp = expires_at or (issued_at + timedelta(hours=1))
    header = _b64url(
        json.dumps({"alg": "HS256", "typ": "JWT"}, separators=(",", ":")).encode("utf-8")
    )
    claims: dict[str, object] = {
        "sub": str(sub),
        "iss": issuer,
        "aud": audience,
        "iat": int(issued_at.timestamp()),
        "exp": int(exp.timestamp()),
    }
    if session_id is not None:
        claims["session_id"] = str(session_id)
    if auth_version is not None:
        claims["auth_version"] = auth_version
    payload = _b64url(json.dumps(claims, separators=(",", ":")).encode("utf-8"))
    signing_input = f"{header}.{payload}".encode("ascii")
    sig = hmac.new(signing_key.encode("utf-8"), signing_input, hashlib.sha256).digest()
    return f"{header}.{payload}.{_b64url(sig)}"


def make_doctor_principal(*, clinic_id: UUID = CLINIC_A_ID) -> Principal:
    """Return a synthetic Principal for the assigned doctor."""
    return Principal(
        account_id=DOCTOR_ACCOUNT_ID,
        clinic_id=clinic_id,
        membership_id=DOCTOR_MEMBERSHIP_ID,
        staff_id=DOCTOR_STAFF_ID,
        patient_id=None,
        roles=frozenset({Role.DOCTOR}),
        auth_version=1,
    )


def make_secretary_principal(*, clinic_id: UUID = CLINIC_A_ID) -> Principal:
    """Return a synthetic Principal for the clinic secretary."""
    return Principal(
        account_id=SECRETARY_ACCOUNT_ID,
        clinic_id=clinic_id,
        membership_id=SECRETARY_MEMBERSHIP_ID,
        staff_id=SECRETARY_STAFF_ID,
        patient_id=None,
        roles=frozenset({Role.SECRETARY}),
        auth_version=1,
    )


def make_billing_principal(*, clinic_id: UUID = CLINIC_A_ID) -> Principal:
    """Return a synthetic Principal for billing-capable staff."""
    return Principal(
        account_id=BILLING_ACCOUNT_ID,
        clinic_id=clinic_id,
        membership_id=BILLING_MEMBERSHIP_ID,
        staff_id=BILLING_STAFF_ID,
        patient_id=None,
        roles=frozenset({Role.MANAGER}),
        auth_version=1,
    )


def make_clinic_b_principal() -> Principal:
    """Return a synthetic Principal scoped to Clinic B."""
    return Principal(
        account_id=CLINIC_B_STAFF_ACCOUNT_ID,
        clinic_id=CLINIC_B_ID,
        membership_id=CLINIC_B_MEMBERSHIP_ID,
        staff_id=CLINIC_B_STAFF_ID,
        patient_id=None,
        roles=frozenset({Role.SECRETARY}),
        auth_version=1,
    )


def synthetic_patient_grants() -> tuple[RoleGrant, ...]:
    """Return explicit deterministic grants for M2 unit and policy tests."""
    return (
        RoleGrant(
            role=Role.SECRETARY,
            permission=Permission.PATIENT_READ,
            scope=AccessScope.CLINIC,
            fields=frozenset({"patient_number", "display_name", "phone"}),
        ),
        RoleGrant(
            role=Role.SECRETARY,
            permission=Permission.PATIENT_WRITE,
            scope=AccessScope.CLINIC,
            fields=frozenset(),
        ),
        RoleGrant(
            role=Role.DOCTOR,
            permission=Permission.PATIENT_READ,
            scope=AccessScope.CLINIC,
            fields=frozenset({"patient_number", "display_name", "phone"}),
        ),
        RoleGrant(
            role=Role.DOCTOR,
            permission=Permission.CLINICAL_READ,
            scope=AccessScope.ASSIGNED,
            fields=frozenset({"note"}),
        ),
        RoleGrant(
            role=Role.MANAGER,
            permission=Permission.PATIENT_READ,
            scope=AccessScope.CLINIC,
            fields=frozenset({"patient_number", "display_name"}),
        ),
        RoleGrant(
            role=Role.MANAGER,
            permission=Permission.BILLING_READ,
            scope=AccessScope.CLINIC,
            fields=frozenset({"total", "outstanding"}),
        ),
        RoleGrant(
            role=Role.MANAGER,
            permission=Permission.PAYMENT_RECORD,
            scope=AccessScope.CLINIC,
            fields=frozenset(),
        ),
    )


def synthetic_policy() -> AccessPolicy:
    """Build an AccessPolicy from the synthetic M2 test grants."""
    return AccessPolicy(grants=synthetic_patient_grants())


@dataclass(frozen=True, kw_only=True)
class SyntheticClinicRoster:
    """Hold synthetic entities for two clinics for deterministic M2 tests."""

    doctor_person: Person
    doctor_staff: StaffProfile
    doctor_profile: DoctorProfile
    doctor_membership: ClinicMembership
    secretary_person: Person
    secretary_staff: StaffProfile
    secretary_membership: ClinicMembership
    billing_person: Person
    billing_staff: StaffProfile
    billing_membership: ClinicMembership
    clinic_b_person: Person
    clinic_b_staff: StaffProfile
    clinic_b_membership: ClinicMembership


def build_synthetic_roster() -> SyntheticClinicRoster:
    """Create deterministic people, staff, doctor, and membership fixtures."""
    return SyntheticClinicRoster(
        doctor_person=Person(
            id=DOCTOR_PERSON_ID,
            given_name="Amine",
            family_name="Benali",
            contact=ContactInfo(email="doctor.a@synthetic.test"),
            birth_date=date(1985, 4, 12),
        ),
        doctor_staff=StaffProfile(
            id=DOCTOR_STAFF_ID,
            clinic_id=CLINIC_A_ID,
            person_id=DOCTOR_PERSON_ID,
            staff_number="STF-A-001",
            hired_on=date(2025, 1, 10),
        ),
        doctor_profile=DoctorProfile(
            id=DOCTOR_PROFILE_ID,
            clinic_id=CLINIC_A_ID,
            staff_id=DOCTOR_STAFF_ID,
            specialty="General Practice",
            licence_number="LIC-DZ-1001",
        ),
        doctor_membership=ClinicMembership(
            id=DOCTOR_MEMBERSHIP_ID,
            account_id=DOCTOR_ACCOUNT_ID,
            clinic_id=CLINIC_A_ID,
            staff_id=DOCTOR_STAFF_ID,
            roles=frozenset({Role.DOCTOR}),
        ),
        secretary_person=Person(
            id=SECRETARY_PERSON_ID,
            given_name="Meriem",
            family_name="Kaci",
            contact=ContactInfo(email="secretary.a@synthetic.test"),
        ),
        secretary_staff=StaffProfile(
            id=SECRETARY_STAFF_ID,
            clinic_id=CLINIC_A_ID,
            person_id=SECRETARY_PERSON_ID,
            staff_number="STF-A-002",
            hired_on=date(2025, 2, 1),
        ),
        secretary_membership=ClinicMembership(
            id=SECRETARY_MEMBERSHIP_ID,
            account_id=SECRETARY_ACCOUNT_ID,
            clinic_id=CLINIC_A_ID,
            staff_id=SECRETARY_STAFF_ID,
            roles=frozenset({Role.SECRETARY}),
        ),
        billing_person=Person(
            id=BILLING_PERSON_ID,
            given_name="Karim",
            family_name="Ziani",
            contact=ContactInfo(email="billing.a@synthetic.test"),
        ),
        billing_staff=StaffProfile(
            id=BILLING_STAFF_ID,
            clinic_id=CLINIC_A_ID,
            person_id=BILLING_PERSON_ID,
            staff_number="STF-A-003",
            hired_on=date(2025, 3, 1),
        ),
        billing_membership=ClinicMembership(
            id=BILLING_MEMBERSHIP_ID,
            account_id=BILLING_ACCOUNT_ID,
            clinic_id=CLINIC_A_ID,
            staff_id=BILLING_STAFF_ID,
            roles=frozenset({Role.MANAGER}),
        ),
        clinic_b_person=Person(
            id=CLINIC_B_STAFF_PERSON_ID,
            given_name="Nadia",
            family_name="Mansouri",
            contact=ContactInfo(email="secretary.b@synthetic.test"),
        ),
        clinic_b_staff=StaffProfile(
            id=CLINIC_B_STAFF_ID,
            clinic_id=CLINIC_B_ID,
            person_id=CLINIC_B_STAFF_PERSON_ID,
            staff_number="STF-B-001",
            hired_on=date(2025, 4, 1),
        ),
        clinic_b_membership=ClinicMembership(
            id=CLINIC_B_MEMBERSHIP_ID,
            account_id=CLINIC_B_STAFF_ACCOUNT_ID,
            clinic_id=CLINIC_B_ID,
            staff_id=CLINIC_B_STAFF_ID,
            roles=frozenset({Role.SECRETARY}),
        ),
    )


def make_synthetic_patient(
    *,
    clinic_id: UUID = CLINIC_A_ID,
    given_name: str = "Yasmine",
    family_name: str = "Haddad",
    patient_number: str = "PAT-0001",
    phone: str | None = "+213555010101",
    birth_date: date | None = date(1992, 7, 15),
) -> tuple[Person, Patient]:
    """Create a paired synthetic Person and Patient for tests."""
    person_id = uuid4()
    patient_id = uuid4()
    person = Person(
        id=person_id,
        given_name=given_name,
        family_name=family_name,
        contact=ContactInfo(phone=phone),
        birth_date=birth_date,
    )
    patient = Patient(
        id=patient_id,
        clinic_id=clinic_id,
        person_id=person_id,
        patient_number=patient_number,
    )
    return person, patient
