/**
 * @kind null
 * @reason Format utility: converts data to display or storage text.
 */
export function titleCase(value: string): string {
  return value
    .replace(/([a-z0-9])([A-Z])/g, "$1 $2")
    .replace(/[-_./:\s]+/g, " ")
    .replace(/\b\w/g, (letter) => letter.toUpperCase());
}

const APP_LABELS: Readonly<Record<string, string>> = {
  iam: "IAM",
  mcp: "MCP",
  oidc: "OIDC",
  uom: "Units of measure",
  vcs: "VCS",
};

/** Display name of a Django app label: known acronyms and names, else title case.
 * @kind null
 * @reason Format utility: converts data to display text.
 */
export function appLabelTitle(appLabel: string): string {
  return APP_LABELS[appLabel.toLowerCase()] ?? titleCase(appLabel);
}
