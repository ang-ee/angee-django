"""Fixture-only providers composed beside their production registry owners."""

from angee.integrate_vcs.tests.autoconfig import SETTINGS as VCS_TEST_SETTINGS

SETTINGS = {
    **VCS_TEST_SETTINGS,
    "ANGEE_WEBFORM_TARGET_CLASSES.tag": "tests.test_webforms_responses.TagTarget",
    "ANGEE_WEBFORM_TARGET_CLASSES.refusing": "tests.test_webforms_responses.RefusingTarget",
    "ANGEE_WEBFORM_TARGET_CLASSES.failing": "tests.test_webforms_responses.FailingTarget",
}
