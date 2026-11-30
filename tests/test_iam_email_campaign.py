"""The Python email key and stored-column uniqueness."""

import pytest
from django.contrib.auth import get_user_model
from django.core.exceptions import ValidationError
from django.db import IntegrityError, connection, transaction
from django.test.utils import CaptureQueriesContext
from hypothesis import given, settings
from hypothesis import strategies as st
from rebac import actor_context, system_context

from angee.base.testing.queries import statement_startswith
from angee.iam.models import AccountExists, AmbiguousAccountEmail
from tests.iam_campaign import iam_admin as iam_admin
from tests.iam_campaign import legacy_person_emails as legacy_person_emails

User = get_user_model()


@pytest.mark.parametrize(
    "raw,expected",
    [
        (None, ""),
        ("", ""),
        (" \t\r\n", ""),
        (" \tMiXeD.Local@EXAMPLE.COM\n", "mixed.local@example.com"),
        ("ÄBC@EXAMPLE.COM", "äbc@example.com"),
        ("STRAẞE@EXAMPLE.COM", "straße@example.com"),
        # The handle's local-part rule: the Kelvin sign and İ stay as typed, a capital sigma reads as its word's.
        ("\u212a@EXAMPLE.COM", "\u212a@example.com"),
        ("\u0130@EXAMPLE.COM", "\u0130@example.com"),
        ("\u039f\u0394\u039f\u03a3@EXAMPLE.COM", "\u03bf\u03b4\u03bf\u03c2@example.com"),
        # Only ASCII whitespace trims: a non-ASCII space stays, and the save refuses such a value.
        ("\u00a0ÄBC@EXAMPLE.COM\u2003", "\u00a0äbc@example.com\u2003"),
        (" \t\r\n\u2003", "\u2003"),
        # A value with no @ is cased as a local part: the Kelvin sign stays itself there too.
        ("\u212aATE", "\u212aate"),
        ("\u039f\u0394\u039f\u03a3", "\u03bf\u03b4\u03bf\u03c2"),
    ],
)
def test_the_account_key_trims_ascii_whitespace_and_cases_the_local_part_as_a_handle_does(raw, expected):
    assert User.objects.normalize_email(raw) == expected
    assert User.objects.normalize_email(expected) == expected


def test_every_address_the_whole_value_lower_case_rule_stored_is_its_own_key_under_the_handles_rule():
    """No stored account email moves: what ``.strip().lower()`` stored is its own key, code point by code point, so
    the account key took the handle's local-part rule without a data step."""

    moved = []
    for point in range(0x110000):
        character = chr(point)
        stored = f"{character}a{character}@{character}b{character}".strip().lower()
        if User.objects.normalize_email(stored) != stored:
            moved.append(point)
    assert moved == []


@settings(deadline=None, max_examples=300)
@given(st.text(alphabet=st.sampled_from(
    "aAkK\u212a\u0130i\u03a3\u03c3\u03c2\u039f\u0394\u00c9\u00e9\u00df@.'- \u00a0\u3000\t"
) | st.characters(), max_size=20))
def test_a_value_the_old_rule_stored_is_its_own_key(text):
    stored = text.strip().lower()
    assert User.objects.normalize_email(stored) == stored


@pytest.mark.parametrize("kind", ["person", "service"])
def test_clean_and_email_saves_use_the_same_python_key(db, kind):
    user = User(username="normalize", kind=kind, email=" Ä@EXAMPLE.COM\t")
    user.clean()
    assert user.email == "ä@example.com"
    with system_context(reason="test.email.normalization"):
        user.email = " İ@EXAMPLE.COM\n"
        user.save()
        assert User._base_manager.get(pk=user.pk).email == "İ@example.com"
        user.email = "\tNEXT@EXAMPLE.COM\n"
        user.save(update_fields=["email"])
    assert User._base_manager.get(pk=user.pk).email == "next@example.com"


@pytest.mark.parametrize("padded", ["\u00a0ada@example.com", "ada@example.com\u3000", "ada@example.com\u2003 "])
def test_an_email_a_non_ascii_space_pads_is_refused_when_written_and_only_then(db, padded):
    """``clean`` names it as an ``email`` error; a save writing the email refuses it before anything is written; a
    save that leaves the email out never refuses."""

    user = User(username="padded", email=padded)
    with pytest.raises(ValidationError) as caught:
        user.clean()
    assert [error.code for error in caught.value.error_dict["email"]] == ["invalid"]
    with system_context(reason="test.email.padded"), pytest.raises(ValidationError):
        User(username="padded", email=padded).save()
    assert not User._base_manager.filter(username="padded").exists()
    stored = User.objects.create_user("stored", "stored@example.com")
    stored.email = padded
    with system_context(reason="test.email.padded"):
        stored.first_name = "Kept"
        stored.save(update_fields=["first_name"])
        with pytest.raises(ValidationError):
            stored.save(update_fields=["email"])
    assert User._base_manager.values_list("first_name", "email").get(pk=stored.pk) == ("Kept", "stored@example.com")
    assert User.objects.person_for_email(padded.replace("ada", "stored")) is None


@pytest.mark.parametrize("padded", ["new@example.com\u3000", "\u00a0new@example.com"])
def test_both_person_factories_refuse_a_padded_email_with_the_one_email_error(iam_admin, padded):
    """An address used as the username too (intake's requester) gets the email refusal alone, never a second one for
    the username NFKC would make of it."""

    accounts = User._base_manager.count()
    with pytest.raises(ValidationError) as system:
        User.objects.create_person_as_system(padded, padded, reason="tests.iam.padded")
    with actor_context(iam_admin), pytest.raises(ValidationError) as person:
        User.objects.create_person(padded, padded)
    for refused in (system, person):
        assert refused.value.message_dict == {"email": ["An email address has no space at either end."]}
    assert User._base_manager.count() == accounts


def test_a_kelvin_sign_address_is_its_own_account_and_both_greek_spellings_of_a_final_sigma_are_one(iam_admin):
    """The Kelvin sign is no ``k``: its address finds and blocks nobody but its own account. ``ΟΔΟΣ@`` is
    ``οδος@``'s account, as a handle is one address for both."""

    kate = User.objects.create_user("kate", "kate@example.com")
    with actor_context(iam_admin):
        kelvin = User.objects.create_person("kelvin", "\u212aate@example.com")
    assert kelvin.pk != kate.pk and kelvin.email == "\u212aate@example.com"
    assert User.objects.person_for_email("\u212aATE@EXAMPLE.COM") == kelvin
    assert User.objects.person_for_email("KATE@example.com") == kate
    assert User.objects.person_for_email("\u0130LKER@example.com") is None
    greek = User.objects.create_user("greek", "\u03bf\u03b4\u03bf\u03c2@example.com")
    assert User.objects.person_for_email("\u039f\u0394\u039f\u03a3@EXAMPLE.COM") == greek
    assert User.objects.person_for_email("\u03bf\u03b4\u03bf\u03c3@example.com") is None
    with actor_context(iam_admin), pytest.raises(AccountExists):
        User.objects.create_person("greek-again", "\u039f\u0394\u039f\u03a3@example.com")


def test_partial_password_save_neither_loads_nor_rewrites_deferred_legacy_email(db):
    user = User.objects.create_user("partial", "partial@example.com")
    User._base_manager.filter(pk=user.pk).update(email=" Legacy@EXAMPLE.COM ")
    partial = User._base_manager.defer("email").get(pk=user.pk)
    partial.set_unusable_password()
    with system_context(reason="test.email.partial"), CaptureQueriesContext(connection) as captured:
        partial.save(update_fields=["password"])
    user_queries = [q["sql"] for q in captured if User._meta.db_table in q["sql"]]
    assert len(user_queries) == 1
    assert statement_startswith(user_queries[0], "UPDATE")
    assert '"email"' not in user_queries[0]
    assert "email" in partial.get_deferred_fields()
    assert User._base_manager.get(pk=user.pk).email == " Legacy@EXAMPLE.COM "


def test_bulk_create_and_queryset_update_bypass_documented_normalization(db):
    with system_context(reason="test.email.bulk"):
        User.objects.bulk_create([User(username="bulk", email=" BULK@EXAMPLE.COM ")])
        assert User._base_manager.get(username="bulk").email == " BULK@EXAMPLE.COM "
        User.objects.filter(username="bulk").update(email=" UPDATE@EXAMPLE.COM ")
        assert User._base_manager.get(username="bulk").email == " UPDATE@EXAMPLE.COM "
        User.objects.filter(username="bulk").update(email=User.objects.normalize_email(" UPDATE@EXAMPLE.COM "))
    assert User._base_manager.get(username="bulk").email == "update@example.com"


@pytest.mark.parametrize("attrs", [{}, {"is_active": False}, {"is_staff": True}, {"is_superuser": True}])
def test_person_email_lookup_includes_every_person_and_duplicate_creation_refuses(iam_admin, attrs):
    existing = User.objects.create_user("existing", "Ä@EXAMPLE.COM", **attrs)
    assert User.objects.person_for_email("\u2003Ä@EXAMPLE.COM\u00a0") is None
    with CaptureQueriesContext(connection) as captured:
        assert User.objects.person_for_email(" Ä@EXAMPLE.COM\t") == existing
    selects = [q["sql"] for q in captured
               if statement_startswith(q["sql"], "SELECT") and User._meta.db_table in q["sql"]]
    assert len(selects) == 1
    assert "LIMIT 2" in selects[0]
    assert "LOWER(" not in selects[0].upper()
    assert "TRIM(" not in selects[0].upper()
    with actor_context(iam_admin), pytest.raises(AccountExists) as caught:
        User.objects.create_person("duplicate", "\tÄ@EXAMPLE.COM\n")
    assert caught.value.args == ("ACCOUNT_EXISTS",)
    assert not User._base_manager.filter(username="duplicate").exists()


def test_person_email_lookup_ignores_services_empty_keys_and_missing_accounts(db):
    User.objects.create_user("service", "only-service@example.com", kind="service")
    User.objects.create_user("empty-a")
    User.objects.create_user("empty-b")
    for email in ("only-service@example.com", "missing@example.com", "", " \t\n"):
        assert User.objects.person_for_email(email) is None


@pytest.mark.parametrize("attrs", [{}, {"is_active": False}, {"is_staff": True}])
def test_sign_in_addresses_answers_the_given_addresses_a_person_account_signs_in_with_in_one_query(db, attrs):
    """Each address compares by the account key, as given; services, empty keys and strangers sign in as nobody."""

    User.objects.create_user("signs-in", "Ada@EXAMPLE.COM", **attrs)
    User.objects.create_user("service", "service@example.com", kind="service")
    User.objects.create_user("empty")
    given = [" ADA@example.com ", "ada@example.com", "service@example.com", "grace@example.com", "", " \t"]
    with CaptureQueriesContext(connection) as captured:
        assert User.objects.sign_in_addresses(given) == {" ADA@example.com ", "ada@example.com"}
    assert len([q for q in captured if User._meta.db_table in q["sql"]]) == 1
    with CaptureQueriesContext(connection) as captured:
        assert User.objects.sign_in_addresses(["", " \n"]) == set()
    assert not captured.captured_queries


def test_sign_in_addresses_also_compare_by_the_callers_key_in_one_query(db):
    """A caller's key that collapses a provider's spellings finds the account its own key keeps apart."""

    User.objects.create_user("dotted", "ada.lovelace@mail.example")
    User.objects.create_user("elsewhere", "adalovelace@other.example")

    def collapsed(address: str) -> str:
        local, _, domain = address.strip().lower().rpartition("@")
        return f"{local.replace('.', '')}@{domain}"

    given = ["AdaLovelace@mail.example", "grace@mail.example"]
    with CaptureQueriesContext(connection) as captured:
        assert User.objects.sign_in_addresses(given, key=collapsed) == {"AdaLovelace@mail.example"}
    assert len([q for q in captured if User._meta.db_table in q["sql"]]) == 1
    assert User.objects.sign_in_addresses(given) == set()


@pytest.mark.django_db(transaction=True)
def test_ambiguous_lookup_refuses_with_code_only_and_creation_does_not_add_a_third(legacy_person_emails, iam_admin):
    for username in ("legacy-a", "legacy-b"):
        User.objects.create_user(username, "ambiguous@example.com")
    with pytest.raises(AmbiguousAccountEmail) as caught:
        User.objects.person_for_email(" AMBIGUOUS@EXAMPLE.COM ")
    assert caught.value.args == ("ACCOUNT_EMAIL_AMBIGUOUS",)
    with actor_context(iam_admin), pytest.raises(AccountExists, match="^ACCOUNT_EXISTS$"):
        User.objects.create_person("legacy-c", "ambiguous@example.com")
    assert User._base_manager.filter(email="ambiguous@example.com").count() == 2


@pytest.mark.parametrize("attrs", [{}, {"is_active": False}, {"is_staff": True}])
def test_constraint_rejects_normalized_duplicate_even_through_trusted_create_user(db, attrs):
    User.objects.create_user("first", "key@example.com", **attrs)
    with pytest.raises(IntegrityError), transaction.atomic():
        User.objects.create_user("second", " KEY@EXAMPLE.COM ")
    assert not User._base_manager.filter(username="second").exists()


def test_unique_constraint_excludes_services_and_empty_person_emails(db):
    User.objects.create_user("person", "shared@example.com")
    for username in ("service-a", "service-b"):
        User.objects.create_user(username, " SHARED@EXAMPLE.COM ", kind="service")
    for username in ("empty-a", "empty-b"):
        User.objects.create_user(username, " \t\n")
    assert User._base_manager.count() == 5
