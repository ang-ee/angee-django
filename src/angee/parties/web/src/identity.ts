// Party identity is resolved on ingest but only *shown* once a human confirms the
// handle→party link. Every surface whose sender *exposes party backedges* needs the
// same precedence, so the rule lives here — parties owns the identity vocabulary — and
// each such surface composes it instead of hand-rolling the ternary (which drifts: a
// timeline or transcript that forgets it shows the raw envelope name forever).
//
// Record chatter is deliberately NOT one of those surfaces: its sender projection
// (messaging's `RecordHandleType`) withholds `party`/`party_link_confirmed` as an
// authorization boundary, so it renders the envelope name directly and never calls
// this helper. `SenderIdentity`'s optional fields degrade to the envelope, so a caller
// that only has an envelope sender still gets a correct name.

/** A message sender as the messaging surfaces project it: the frozen channel
 *  envelope (`display_name`/`value`) plus, once the inbound handle is confirmed to
 *  a party, that party's curated `display_name`. Structural so any GraphQL-typed
 *  sender selection satisfies it. */
export interface SenderIdentity {
  display_name?: string | null;
  value?: string | null;
  party_link_confirmed?: boolean | null;
  /** The avatar the handle's own network shows (a messenger profile picture). */
  avatar?: { url?: string | null } | null;
  party?: {
    display_name?: string | null;
    /** The party's own avatar, else its strongest handle's (the server's display rule). */
    display_avatar?: { url?: string | null } | null;
  } | null;
  /** The survivor a merged handle redirects to: it carries the party link, while the
   *  message keeps the envelope of the handle it was actually sent from. */
  merged_into?: SenderIdentity | null;
}

/** The handle that carries a sender's party identity: a merged handle's survivor, else
 *  the handle itself. Read the party link here and the envelope on the sender. */
export function resolvedSender<S extends { merged_into?: unknown }>(
  sender: S | null | undefined,
): S | NonNullable<S["merged_into"]> | null | undefined {
  return (sender?.merged_into as NonNullable<S["merged_into"]> | null | undefined) ?? sender;
}

/** The one rule for a sender's shown name: the curated party name wins once the
 *  handle→party link is confirmed; otherwise the frozen envelope display name, then
 *  the raw address, then `fallback`. Compose this on every sender-render site so the
 *  precedence never diverges per view.
 *
 *  A handle the viewer cannot read arrives as an identity stub: its id and record label,
 *  every other field null. A read handle always has its address, so a `value` read as
 *  null is the stub; it names no one, and `fallback` stands as for no sender at all. */
export function senderDisplayName(
  sender: SenderIdentity | null | undefined,
  fallback = "",
): string {
  if (sender?.value === null) return fallback;
  const identity = resolvedSender(sender);
  const partyName = identity?.party_link_confirmed ? identity.party?.display_name : null;
  return partyName || sender?.display_name || sender?.value || fallback;
}

/** The one rule for a sender's avatar image, by the same precedence as its name: the
 *  party's display avatar once the handle→party link is confirmed, otherwise the
 *  avatar the handle's own network shows, otherwise none (the caller's initials
 *  stand). Each is the server's actor-checked file URL, used as given. */
export function senderAvatarUrl(sender: SenderIdentity | null | undefined): string | undefined {
  const identity = resolvedSender(sender);
  const partyAvatar = identity?.party_link_confirmed ? identity.party?.display_avatar?.url : null;
  return partyAvatar || sender?.avatar?.url || undefined;
}
