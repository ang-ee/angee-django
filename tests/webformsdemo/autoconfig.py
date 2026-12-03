"""Install the response targets for the native webforms fixture host."""

SETTINGS = {
    "ANGEE_WEBFORM_TARGET_CLASSES.tag": "tests.webformsdemo.targets.TagTarget",
    "ANGEE_WEBFORM_TARGET_CLASSES.refusing": "tests.webformsdemo.targets.RefusingTarget",
    "ANGEE_WEBFORM_TARGET_CLASSES.failing": "tests.webformsdemo.targets.FailingTarget",
}
