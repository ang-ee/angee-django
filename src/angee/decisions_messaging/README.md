# Decision mail

Open decisions are mailed to the people they can be put to, so a question does not
wait unseen. The bridge sits above [decisions](../decisions/README.md) and
[message templates](../messaging_templates/README.md); decisions itself stays free
of messaging. The [models module](models.py) owns the contracts below, and its
docstrings carry the exact API. "Mailed" means recorded on messaging's system
channel and queued; delivery follows the commit, on messaging's side. Its native
requirements enable [Celery reminders](../decisions_celery/README.md) to find
questions whose reminder is due.

## What is mailed, and when

- **When a question is asked.** `decision_asked` schedules, once the ask commits, a
  `decisions_messaging.mail_decision` task that mails the question to each person in
  its kind's audience (below). A rolled-back ask schedules nothing. Only questions
  asked after the addon is installed are mailed this way; older open questions reach
  people through the digest.
- **When its reminder is due.** `decision_reminder_due` does the same, once per
  question, after the reminder stamp commits.
- **Once a day.** The `decisions_messaging.mail_digests` beat entry runs at
  `DIGEST_HOUR` (07:00 in Celery's time zone, UTC). Each active person is mailed one
  digest of the open questions whose audience includes them, older ones included:
  the same audience the asked and reminder mails go to, read from the person's side.
  Each person's list is their own scoped read, a few statements whatever the number
  of open questions. A person whose address is refused, none included, is
  counted as the asked and reminder mails count them. The questions no asked or
  reminder mail reached them about in the day before the run come first, then the
  rest, due first; at most `DIGEST_QUESTION_LIMIT`, with a count of the others. A
  person with nothing waiting gets no digest, and neither does one every waiting
  question was mailed to in the day before the run (`DIGEST_WINDOW`).

A question answered, withdrawn or no longer readable to a person when their mail is
sent is not mailed to them. A question whose kind's audience is `none` is mailed to
nobody on any of these occasions (below).

## Who is mailed

A question's mail goes to the audience its decision kind has in
`ANGEE_DECISIONS_MESSAGING_AUDIENCES`, a mapping of kinds to audiences in which
`"*"` covers every kind not named. A key is a `Decision.kind` exactly as the asking
code asks it, not its label. Its default, `{"*": "deciders"}`, mails every question
to its deciders. Each audience is one decisions rule read from both sides,
so a question's mail and a person's digest always agree (`MailAudience`):

- **`deciders`:** `Decision.objects.deciders()` and `put_to(person)`, the active
  people who may both answer it (`act`) and read it. The administrator arm and every
  owner's `owner_eligible` arm count; a requester is mailed only when another arm
  lets them decide; someone who holds `act` without `read` (an owner arm that grants
  answering alone) is not mailed, since the mail would name a question whose page
  they cannot open. Service users and inactive accounts are left out. Everyone who
  holds `act`, the administrator arm included, is mailed on every occasion, the
  digest too: neither side has `waiting_on`'s "assigned to me or unassigned" clause,
  so administrators get the mails, and the digest entries, of questions assigned to
  others.
- **`administrators`:** `Decision.objects.administrators()` and
  `for_administrator(person)`, the platform administrators among the question's
  deciders, whoever it is assigned to. An administrator who may not answer a
  question (an owner's `owner_managed` takes the administrator arm's `act` away) is
  never mailed about it.
- **`none`:** nobody, from either side, for a kind whose questions never leave the
  application by mail, such as one whose facts or reason carry text that stays in
  the app. Its questions are mailed on no occasion: not when asked, not when a
  supersede asks them again, not when their reminder is due, the scheduled
  reminders of [Celery reminders](../decisions_celery/README.md) included, and no
  digest lists them. They are still asked, reminded and decided in the app;
  `decision_asked` and `decision_reminder_due` still schedule their task, which
  mails nobody and reads no template.

An explicitly addressed decision uses its current deciders for asked mail,
reminders, and the digest. This takes precedence over the per-kind audience, but
for `none`: an addressed question of a kind mapped to `none` is mailed to nobody
either. Asked mail and reminders recheck that same audience for each person's mail
before rendering, including on a retry.

A deployment that has its administrators set things up while one kind still goes to
the people who decide it maps its default to administrators and that kind to its
deciders. A deployment whose kinds are sentences names each by the kind exactly as
it is asked, as `{"*": "administrators", "Approve order": "deciders"}` does. A
mapping that is not one of kinds to `deciders`, `administrators` or `none` is
refused at start-up (`decisions_messaging.E001`), naming the entry it refuses.

An addon that asks its own kinds contributes their audiences from its
`autoconfig.py` with django-yamlconf's `:append` operator
([Autoconfig](../../../docs/composer.md#autoconfig)), which merges the entries it
names into the mapping, one per kind:

```python
SETTINGS = {
    "ANGEE_DECISIONS_MESSAGING_AUDIENCES:append": {"<kind>": "none"},
}
```

Addon contributions apply after the deployment's own settings, so an appended kind
wins over the same kind in a deployment's mapping, and the kinds it does not name,
`"*"` among them, keep the deployment's or this addon's audience. Use `:append`,
not the other spellings: a second addon's plain `ANGEE_DECISIONS_MESSAGING_AUDIENCES`
mapping is ignored once one is set, and a dotted key
(`ANGEE_DECISIONS_MESSAGING_AUDIENCES.<kind>`) splits a kind at its dots, so
`intake.access` becomes a nested mapping, which the check refuses.

## What each person reads

Each mail is written from values read for that one person, in their own scope:
`Decision.concern_labels(person)` names the concerned records they read (the first
`QUESTION_RECORD_LIMIT`, with a count of the rest), `Decision.facts_for(person)` the
question's facts they are shown (the first `QUESTION_FACT_LIMIT`, with a count of the
rest), and `Decision.requester_name(person)` who asked, so a mail never shows a
label, a fact or a name the person could not read in the app, even after their read
was revoked. A table fact is shown whole or not at all, since its one evidence list
decides it. How the facts read depends on the mail:

- **Asked and reminder mails** show them as tables, through the message template
  library's `table` block, in the order decisions' `fact_runs` gives them (the rule
  the card draws by): each run of consecutive plain facts is one table of two
  columns without headings, a label then a value, and each table fact is its own
  table, captioned by its label, with its headings and rows (`fact_tables`). A table
  fact shows its first `TABLE_ROW_LIMIT` (20) rows, as many as the question's
  `QUESTION_CELL_LIMIT` still holds; that constant states what a heading, a row and a
  cell spend and the mail's worst case. "And N more rows in the app." follows a table
  that leaves rows out, and a table fact whose headings and first row no longer fit is
  left out whole and counted in "And N more facts in the app.", so nothing is cut
  silently. A table fact with no rows reads "—" under its headings, as the card and
  `DecisionFact.as_text` read it.
- **The digest**, which lists up to `DIGEST_QUESTION_LIMIT` questions, lists each
  fact as one line of label and value, a table fact as its text form
  (`DecisionFact.as_text`, its rows on one line), so it stays compact: tables in ten
  questions would pass a render's budget.

A value is its text form (`DecisionFact.as_text`), and a fact a widget reads gives
its bare value. A value is printed as a value and a caption as a caption. Where a
value came from, when not from the source, is said in lines under the facts, one per
origin, each naming its facts (`fact_origins`, as `question.origins`): "Set by a
person: Amount, Total" and "Not confirmed: Paid". The phrases are
`DecisionFact.authority_note`, the words the card shows. They are gettext strings,
and no translation ships, so they read in English in every mail until a deployment
provides a catalog (`LOCALE_PATHS`); an override of the question part can leave the
lines out but cannot reword them. `FactPacket.origins` carries the same lines for a
product's own packet mail. Each text is cut with an ellipsis (`cut`) to what it prints in the HTML, escaped
as the engine escapes it and every code point counted, combining marks among them,
so a value's characters and the render's output stay inside the budgets these cuts
share: a plain fact's label and value and a table fact's caption to
`FACT_TEXT_LIMIT` (833) in an asked or reminder mail, which carries one question, and
to `DIGEST_FACT_TEXT_LIMIT` (83) in the digest, which shares the same budget among up
to `DIGEST_QUESTION_LIMIT`. A text with no character the HTML escapes keeps that many
characters; one full of `&`, `<`, `>`, `"` or `'` keeps fewer. In an asked or reminder
mail the headings and cells of the table facts share what those texts leave of the
facts' half of the mail (fifteen plain facts' worth), the longest cut first and none
longer than a plain value; short cells stay whole. `_text_limit` in the models module
states the character arithmetic, and `QUESTION_CELL_LIMIT` the renders and value
items. The question's reason is cut the same way, to `REASON_TEXT_LIMIT` or
`DIGEST_REASON_TEXT_LIMIT`. The app shows them whole. This holds whatever authority
`decision_asked` was sent under, which a supersede elevates. The question's kind,
reason, due time and choices are the same for everyone it is put to.
A question names its first choices (`QUESTION_CHOICE_LIMIT` in an asked or reminder
mail, `DIGEST_CHOICE_LIMIT` per question in a digest, each a quarter of the
renderer's value items and loop budget for the questions the mail lists) and counts
the rest, as it counts records past `QUESTION_RECORD_LIMIT`.

**Which mails Gmail clips.** Gmail clips a mail whose HTML passes about 102 KB, as the
walker measures it (`html_size`: its UTF-8 or quoted-printable bytes, whichever is
longer), and hides the rest behind "View entire message", the "Open the decision"
button among it. Quoted-printable writes printable ASCII as itself, but for `=`, which
it writes in three bytes. A question whose texts hold only characters it writes as
themselves stays under the clip at every limit (about 88 KB at most, with the default
kit; a kit's font stack of the most 255 characters adds a few KB). Any other character
is longer in bytes: `=` takes three, an accented letter six and a CJK character nine.
So a question whose facts and reason run to their limits in text heavy in `=`, such as
a list of links with query strings, or in text outside ASCII can clip (`=` at every
limit measures 120 to 163 KB, CJK 325 to 387 KB). The limits are not tightened for it,
since that would cut every language's values to a fifth.

Each mail is a shipped message template sent with
`MessageTemplate.objects.send_as_system` as named system work, one reason per
template (`decisions_messaging.decision_asked.send`,
`decisions_messaging.decision_reminder.send`,
`decisions_messaging.decision_digest.send`), with no causing actor and in the
person's language (`effective("template", key, person=<their parties Person>)`). The
rows are `decisions_messaging.decision_asked`, `decisions_messaging.decision_reminder`
and `decisions_messaging.decision_digest`. Each includes the part
`decisions_messaging.question`, which says what one question is about and ends with
one "Open the decision" button. A deployment overrides any of them as it overrides
any shipped row. The part takes the question's facts as `question.facts.*` (`label`,
`value`) in the digest and as `question.tables.*` (`caption`, `columns.*`,
`rows.*.*`, `more_rows`) in the asked and reminder mails, the other one empty. Each
template's shipped `must_print` names the question's link and its facts as that mail
shows them (`question.tables.*.rows.*.*`, `questions.*.facts.*.value`), so a row of
those keys that does not print them is refused: an override of a template at save,
at preview and at send; an override of the part, which saving does not judge against
the rows including it, at the next send, where each run fails once saying to edit the
template row. An override written before tables (one that reads
`question.facts.*.authority`, or loops `question.facts` in an asked mail) meets one
of these refusals, never a mail without its facts, until it is reset (deleted) or
rewritten from the new shipped default.

Decision mail renders in the deployment's default brand kit (it names none), so a
deployment needs a default brand kit for decision mail.

The button links the question's page in the app: the deployment's public origin
(`angee.base.origins.configured_public_origin`) joined with
`Decision.get_absolute_url()`. Each shipped template declares the link as what
every mail of its key must print (`must_print`, in
[`resources/install/010_messaging_templates.messagetemplate.yaml`](resources/install/010_messaging_templates.messagetemplate.yaml));
a digest lists a question only with its link and is not sent for an empty list. The person signs in if needed and decides there; no link in
a mail decides anything, and none carries a token. The values a mail is written from
are kept with its message, which administrators read, so they hold nothing secret.
The frames that hold a link or an address hide every local from an error report
(a bare `sensitive_variables()`), and no error this addon raises names either.

A sender composing a larger related packet uses `fact_packet` with facts
already projected for its recipient, any ordered supplementary items, and
its chosen native template's render. The packet fits the complete envelope,
including scalar facts and fixed surrounding values. It preserves fact and
row order and reports omitted facts, named table rows and data cells,
shortened shown cells, and omitted supplements. A sender supplies the complete
record link and renders those counts. Asked and reminder mail continue to use
the single-question table policy.

## Mailed once

`DecisionNotice` records each person a question was mailed to, once per occasion
(asked, reminder), and `DigestNotice` each person mailed a digest, once per UTC day;
both share `MailNotice`, whose manager writes a notice once
(`MailNoticeManager.record`).
Each person is mailed in a durable transaction of their own: the send and its notice
together, never one transaction around many sends, so the mail verbs run outside any
transaction, as their tasks do. A notice whose mail stands means it is not sent
again, so a retried task mails nobody twice; when two runs race, the notice's unique
key decides and the loser's mail rolls back with its notice. What a notice's mail
came to is the delivery state messaging recorded for its message:

- **Queued or sent:** it stands.
- **Failed:** it reached nobody. Messaging never retries system mail, so the
  occasion's next run mails the person again and points their one notice at the new
  message; there is never a second notice. Of two runs re-sending at once, the
  notice's compare on the message it held decides, and the loser's mail rolls back.
  A failed asked or reminder mail is re-sent only when that occasion runs again (a
  re-run of its task, or a retry the task makes for another person's refusal); the
  daily digest is the backstop, since its overlap rule counts only mails that stand,
  so it lists that question as never mailed. A digest notice whose mail failed
  leaves that day open, and the day's next run sends it again.
- **Uncertain:** it may have been delivered, so this addon never sends it again and
  never surfaces it. Telling administrators once about a system mail whose delivery
  is uncertain is messaging's open item, for every sender of system mail; this addon
  has no "send again" act, so sending one again is a person's deliberate act outside
  it.

The message is messaging's to keep or purge: purging it empties the notice's link and
keeps the notice, which then stands. The ledgers are internal: no public id, no
GraphQL surface and no REBAC resource type, since nothing outside this addon reads
them; who was mailed is also on messaging's system channel, which administrators
read.

## When a mail cannot be sent

- **A person's address is refused** (none, or one system mail refuses:
  `Message.objects.clean_sendable_recipient` before the send, or the send keyed `to`):
  that person is skipped and counted in the task's log, and the others still go.
- **One mail's values cannot be sent.** Each send's refusal names its sources
  (`refusal_sources`); one of the `values` alone (a choice longer than a value may
  be, a subject the values make too long, a required value that is null for this
  question) skips that question for that one person, logged by its public id and
  the code, and everyone else is still tried, since labels, facts and the asker are
  each person's own read. A digest renders each listed question alone to find it,
  then lists the others: up to `DIGEST_QUESTION_LIMIT` renders for that person, and
  only after a refused send. A digest whose questions fail only together lists half
  as many until it sends, its count still naming them all. A run that skipped any
  question fails once, at the end, naming the questions' public ids, and is not
  retried.
- **One person's mail fails otherwise:** it is logged by their primary key and the
  refusal's code and counted, the others still go, and the task fails once everyone
  was tried, so the failure stays visible.
- **The deployment, or a template row, cannot send** (a refusal whose sources hold
  `deployment` or `template`, which wins over `values` it also refuses, or an
  `unknown` render failure): a row that does not show the question's link, one that
  prints a non-link as a link or requires a value the bridge never sets, a row that
  no longer renders, no default brand kit (which each run also checks before any
  render). That is never a person's skip. The others are still mailed, since a row
  is one language's, and the run fails once with `DecisionMailUnsendable`, which says
  what to fix ("set a default brand kit", "edit the template row"); a refusal of the
  deployment at a send (a default kit unset mid-run) stops the run there, since no
  later send could succeed. The bridge's one link, the question's, is always one a
  mail can carry, so a value refused as a link is the row's. A row that
  stopped being the one that renders while the run sent (`not_effective`, an
  override saved mid-run) is retried, and the retry reads the rows again.
- **No refusal's own words leave the addon.** The bridge reads a refusal's codes and
  sources only, and raises its own error after the refusal's handler, so the error
  holds no reference to the refusal; only messaging's channel refusals, fixed
  sentences the task retries, pass as they are. A refusal with no source is
  messaging's: a recipient's is a skip, the others are read by their code.
- **The deployment cannot mail at all.** Each run refuses before anyone is mailed,
  in order: no public origin (`PublicOriginUnavailable`), system mail not configured
  (`Channel.objects.system_mail_configured()`, as `DecisionMailUnsendable`), and a
  missing shipped row (`DoesNotExist`). These fail
  their run once, in the worker's log, and are not retried. A system channel
  that is missing or not connected (`SYSTEM_CHANNEL_MISSING`,
  `OUTBOUND_EMAIL_CHANNEL_MISSING`) is refused the same way per person, but an
  operator can restore it while the task waits, so the task is retried 5, 15 and 40
  minutes later (`RETRIED_REFUSALS`, matched on messaging's own refusal classes). A
  database or broker failure is retried on Celery's short backoff.
- **The task reaches its soft time limit.** Celery's `SoftTimeLimitExceeded` stops the
  run at once, before the next person; the people already mailed keep their notices,
  and the next run mails the rest.

## Not covered

A question a workflow step holds is never reminded by `remind_due`, so it gets no
reminder mail; the digest still lists it while it waits on someone. A reminder whose
task was lost to a broker failure at commit is not sent again, since its stamp is
kept; the digest lists the question.

**Debt in `angee.messaging_templates`:** the renderer measures a mail's values as
JSON (`VALUES_JSON_LIMIT`), and it offers no public measure of the size of a value's
JSON. So the cuts count what a text prints in the HTML (`cut`), while JSON writes a
backslash or newline in two and another control character in six. A
mail whose facts are mostly such characters can still pass `VALUES_JSON_LIMIT`, and
that person's mail then fails as a defect. Nor does it publish what a value prints
(its escaped length), which `printed_length` restates with Django's `escape`. Both go
when `messaging_templates` publishes the two measures and `cut` composes them.
