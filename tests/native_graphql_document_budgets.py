"""Fixed SQL ceilings for the console app's core reads on the composed model graph.

The documents are the console app's own reads: a thread transcript, a person record
form, the projects list and the current user. Each runs as a platform admin and as a
member over the same seeded shape. Each read is measured after one warm execution, so process-wide
caches filled by earlier test modules do not move the count.
"""

from datetime import UTC, date, datetime, timedelta

from django.apps import apps
from django.contrib.auth import get_user_model
from django.core.management import call_command
from django.test import TransactionTestCase
from rebac import actor_context, system_context

from angee.base.testing.queries import capture_planner_memory, statement_startswith, supports_planner_memory
from angee.graphql.schema import GraphQLSchemas
from angee.graphql.testing.documents import measure_graphql_document
from angee.messaging.backends import ParsedHandle, ParsedMessage, ParsedPart, ParsedRecipient

T0 = datetime(2026, 10, 1, 9, 0, tzinfo=UTC)

TRANSCRIPT = """
query MessagingThreadTranscript(
  $threadId: ID!
  $limit: Int!
  $beforeCursor: String
  $throughCursor: String
  $afterCursor: String
  $anchor: String! = ""
  $allCopies: Boolean! = false
) {
  thread_message_feed(
    thread_id: $threadId
    all_copies: $allCopies
    before_cursor: $beforeCursor
    through_cursor: $throughCursor
    after_cursor: $afterCursor
    anchor: $anchor
    limit: $limit
  ) {
    ...MessageFeedWindowFields
    newer_cursor has_newer has_newer_than_before
    messages { ...TranscriptMessageFields }
  }
}

fragment MessageFeedWindowFields on MessageFeedPage {
  count older_cursor has_older has_more_in_window has_older_than_through
}

fragment TranscriptMessageFields on MessageType {
  id channel { id display_name }
  feed_order_key direction preview
  reply_to { ...MessageReplyFields }
  message_type status is_locally_written scheduled_at delivery_attempts sent_at created_at
  sender { ...MessageSenderFields }
  parts { ...MessagePartFields }
  reaction_groups { ...ReactionGroupFields }
}

fragment MessageReplyFields on MessageType {
  id preview message_type
  sender { ...MessageSenderFields }
  thread { id modality }
}

fragment MessageSenderFields on HandleType {
  id display_name value party_link_confirmed
  avatar { id url }
  party { id display_name display_avatar { id url } }
  merged_into { id party_link_confirmed party { id display_name display_avatar { id url } } }
}

fragment MessagePartFields on PartType {
  id name type position role disposition cid
  parent_part { id type }
  fragment { id text }
  file {
    id filename title size_bytes url
    mime_type { mime_type label }
  }
}

fragment ReactionGroupFields on MessageReactionGroupType {
  reaction count self_reacted handles { id display_name value }
}
"""

PERSON = """
query HomePersonRecord($id: String!) {
  people_by_pk(id: $id) {
    id display_name redacted_fields
    name_prefix given_name additional_name family_name name_suffix nickname
    birthday anniversary notes first_met_note
    created_at updated_at created_by_label updated_by_label
    handle_count concrete_kind
    introduced_by { id display_name }
    avatar { id url }
    display_avatar { id url }
    handles { id display_name value platform label is_preferred }
    addresses { id label street extended city region postal_code country is_primary }
    tags { id name }
  }
}
"""

PROJECTS = """
query ResourceList(
  $where: projects_bool_exp
  $order_by: [projects_order_by!]
  $limit: Int
  $offset: Int
) {
  projects(where: $where, order_by: $order_by, limit: $limit, offset: $offset) {
    id title display_name current_milestone { id name }
    status lead { id display_name } target_date updated_at tags { id name }
  }
  projects_aggregate(where: $where) { aggregate { count } }
}
"""

IDENTITY = """
query AngeeCurrentUser($refs: [String!]!) {
  current_user {
    id username
    firstName: first_name
    lastName: last_name
    email
    isStaff: is_staff
    isActive: is_active
    preferences
    roleRefs: role_refs
    permitted(refs: $refs)
  }
}
"""

# The console app's identity read, as `@angee/app` sends it: the session or previewed identity with
# the composition's `requires` refs it holds, and the real identity during a preview.
VIEW_AS_IDENTITY = """
query AngeeViewAsIdentity($refs: [String!]!) {
  current_user {
    id username
    firstName: first_name
    lastName: last_name
    email
    isStaff: is_staff
    isActive: is_active
    hasUsablePassword: has_usable_password
    preferences
    roleRefs: role_refs
    permitted(refs: $refs)
  }
  real_user {
    id username
    firstName: first_name
    lastName: last_name
    email
    isStaff: is_staff
    isActive: is_active
    hasUsablePassword: has_usable_password
    preferences
    roleRefs: role_refs
  }
}
"""

# One `requires` ref, and several across addons, including authenticated reference data.
# Group directories now require membership; Currency retains the authenticated read contract.
VIEW_AS_REF = ["iam.User#create"]
VIEW_AS_REFS = [
    "iam.User#create",
    "iam.User#delete",
    "iam.User#read",
    "money.Currency#read",
    "projects.Task#write",
    "projects.Task#delete",
]

# The rows each read returns, so a read that loses its rows cannot pass under its ceiling.
ROWS = {
    "transcript": lambda data: len(data["thread_message_feed"]["messages"]),
    "person": lambda data: len(data["people_by_pk"]["handles"]) + len(data["people_by_pk"]["addresses"]),
    "projects": lambda data: data["projects_aggregate"]["aggregate"]["count"],
    "identity": lambda data: int(data["current_user"] is not None),
    "view_as_identity": lambda data: len(data["current_user"]["permitted"]) + int(data["real_user"] is not None),
    "view_as_identity_refs": lambda data: len(data["current_user"]["permitted"]) + int(data["real_user"] is not None),
}

# (actor, document): rows, statement ceiling. Measured on the SQLite composed host;
# a platform admin reads both actors' messages and projects.
BUDGETS = {
    # REBAC 0.31 compiles one actor-independent statement per scope, where 0.30 decided each
    # actor's constant facts first and pruned the policy. A witness statement decides whether the
    # actor holds a permission's constant arms (``admin->member``): an admin then reads a statement
    # of those arms alone, and a member's statement leaves them out. Since 0.31.5 the request keeps
    # that answer wherever the arms' types read no model column, as on every read here, so each
    # actor pays one witness per distinct arm per request.
    # A loaded parts tree answers each part's parent from its own rows: 31 -> 27.
    ("admin", "transcript"): (3, 27),  # 0.31: 35 -> 32 statements (3 witnesses); 0.33.1: 31
    ("admin", "person"): (2, 18),  # 0.31: 29 -> 20 statements (2 witnesses); measured 19; no circle names: 18
    ("admin", "projects"): (6, 10),  # 0.31: 15 -> 10 statements (2 witnesses)
    ("admin", "identity"): (1, 1),
    # The relationship registry, the schema revision, the grant profile, then one point check per ref.
    ("admin", "view_as_identity"): (1, 4),
    ("admin", "view_as_identity_refs"): (6, 8),
    # The feed reads its messages under ``read_inbox`` and the reply-parent fields read ``read``
    # through the relation guard; 0.31 compiles both graphs inline instead of deciding their sets.
    ("member", "transcript"): (3, 26),  # 0.31: 250 -> 32 statements (3 witnesses); parts tree: 28; measured 26
    # The PostgreSQL gate below additionally budgets the sum of SELECT allocations.
    # REBAC 0.33.1 decides constant arms inherited through field arrows in a witness statement;
    # the member person read has no own witness, so it pays that one first-read statement.
    ("member", "person"): (2, 17),  # measured 18; no circle names: 17
    ("member", "projects"): (3, 9),  # measured 9
    ("member", "identity"): (1, 1),
    ("member", "view_as_identity"): (0, 4),
    ("member", "view_as_identity_refs"): (1, 8),
}


# document: statements beyond the first of each statement text, for either actor. Every
# other read issues each text once. A repeat is a lookup issued per row, a read asked twice,
# or two relation paths that read one model with equal texts; the per-row test below tells
# a lookup per row from the other two.
REPEATED = {
    # The senders and the reply parents' senders each read the same parties, their field
    # gates and their avatar handles.
    "transcript": 3,
    # Two bypass audit rows, the user read twice and one field-gate probe twice.
    "person": 3,
    # ``permitted`` asks ``rebac.check_new`` once per ref (``angee.iam.roles.subject_permitted``):
    # an admin's yes is one witness statement per ref, and a member's no reads the grant profile
    # again per ref. A batched create-path check in django-zed-rebac is the owner fix.
    "view_as_identity": 1,
    "view_as_identity_refs": 5,
}


# The reads whose rows ``seed_rows`` grows, and the two sizes they are compared at: at one row
# a conversation has no reply parent, so the smaller size is two.
ROW_DOCUMENTS = ("transcript", "person", "projects")
ROW_SIZES = (2, 6)


# SELECT counts follow the shared resolver path, including lazy reference guards
# and batched use counts. Total planner allocations below are the last PostgreSQL 17
# measurements, with django-zed-rebac 0.37.0. Person's two audit
# INSERTs keep its 17-statement document ceiling. PostgreSQL 18 allocates slightly less and
# is not the gate's reference.
#
# The profile compiles each statement for the grants the member can hold, so every row fell
# about 40% from its 0.34.1 pin (person 592,189 and projects 182,705 KiB) and reads one
# SELECT fewer: the witness the profile replaces, net of the profile's own statement (about
# 512 KiB, counted since the classifier reads a parenthesised compound statement by its first
# member). 0.37.0 keeps one planner bound per id set where the profile folds constant arms
# (a union of bounds is one bound), so person fell from 358,922 and projects from 108,209
# KiB. The ratchet applies: lower a ceiling when its cost falls; never raise one for a
# regression.
#
# A planner memory context grows in blocks of up to 8 MiB (ALLOCSET_DEFAULT_MAXSIZE), so the
# same plans can allocate one block more on another runner: person read 600,381 KiB on a
# web-only change against 592,189 KiB on main. The gate admits that one block over a ceiling.
PLANNER_BLOCK_KIB = 8 * 1024
PLANNER_BUDGETS = {
    "person": (15, 327),  # 334,346 KiB; the circle names read is gone: 16 -> 15 SELECTs
    "projects": (9, 106),  # 107,953 KiB
}


class ConsoleDocumentBudgetTests(TransactionTestCase):
    """Each console read stays within its fixed statement ceiling."""

    def setUp(self):
        call_command("rebac", "sync", verbosity=0)
        # A provisioned host carries the master and install tiers, storage's default drive among them.
        call_command("resources", "load", verbosity=0)
        users = get_user_model().objects
        self.admin, _created = users.ensure_bootstrap_admin(
            "budget-admin",
            email="budget-admin@example.test",
            password="budget-admin",
        )
        self.member = users.create_person_as_system(
            username="budget-member",
            email="budget-member@example.test",
            reason="tests.document_budgets.member",
            audience="member",
        )

    def seed(self, actor, key):
        """Give ``actor`` three email conversations, a contact and three projects; return the read ids."""

        Message = apps.get_model("messaging", "Message")
        Handle = apps.get_model("parties", "Handle")
        Person = apps.get_model("parties", "Person")
        Project = apps.get_model("projects", "Project")
        Milestone = apps.get_model("projects", "Milestone")
        TagAssignment = apps.get_model("tags", "TagAssignment")
        contacts = [
            ParsedHandle(platform="email", value=f"{name.lower()}.{key}@example.test", display_name=f"{name} Contact")
            for name in ("Ada", "Grace", "Alan")
        ]
        own = ParsedHandle(platform="email", value=actor.email)
        parsed = []
        for thread in range(3):
            for index in range(3):
                sender = contacts[(thread + index) % 3]
                parsed.append(
                    ParsedMessage(
                        external_id=f"<{key}-{thread}-{index}@example.test>",
                        platform="email",
                        subject=f"Conversation {thread}",
                        sender=sender,
                        recipients=(ParsedRecipient(handle=own),),
                        sent_at=T0 + timedelta(days=thread, hours=index),
                        in_reply_to=f"<{key}-{thread}-{index - 1}@example.test>" if index else "",
                        body=ParsedPart(
                            type="multipart/mixed",
                            children=(
                                ParsedPart(text=f"Message {index} of conversation {thread}."),
                                *(
                                    (
                                        ParsedPart(
                                            type="application/pdf",
                                            disposition="attachment",
                                            name="brief.pdf",
                                            content=f"%PDF-1.4 {key} {thread}".encode(),
                                        ),
                                    )
                                    if index == 0
                                    else ()
                                ),
                            ),
                        ),
                    )
                )
        with system_context(reason="tests.document_budgets.messages"):
            vendor = apps.get_model("integrate", "Vendor").objects.create(slug=f"budget-{key}", display_name=key)
            channel = apps.get_model("messaging", "Channel").objects.create(
                vendor=vendor,
                owner=actor,
                backend_class="manual",
                lifecycle="connected",
                display_name=f"{key} mail",
            )
            messages = Message.objects.ingest(parsed, channel=channel)
            tag = apps.get_model("tags", "Tag").objects.get_or_create(name="Budget")[0]
            handles = [Handle.objects.upsert(platform="email", value=contact.value) for contact in contacts]
        with actor_context(actor):
            for message in messages[-3:]:
                Message.objects.set_reaction(message, reaction="+1", action="add", user=actor)
            introducer = Person.objects.create(display_name=f"Charles {key}", given_name="Charles")
            person = Person.objects.create(
                display_name=f"Ada {key}",
                given_name="Ada",
                family_name="Lovelace",
                nickname="Ada",
                birthday=date(1815, 12, 10),
                notes="Analyst.",
                first_met_note="Met at a lecture.",
                introduced_by=introducer,
            )
            person.with_actor(actor).confirm_statement(aspect="handle", handle=handles[0], values={})
            apps.get_model("parties", "Address").objects.create(
                party=person,
                label="home",
                street="12 St James's Square",
                city="London",
                postal_code="SW1Y 4JH",
                country="GB",
            )
            TagAssignment.objects.set_for(person, [tag.sqid])
            for index in range(3):
                project = Project.objects.create(
                    title=f"{key} project {index}",
                    lead=actor,
                    target_date=date(2027, 1, index + 1),
                )
                project.set_current_milestone(Milestone.objects.create(project=project, name=f"Phase {index}"))
                TagAssignment.objects.set_for(project, [tag.sqid])
        return {"thread": messages[-1].thread.sqid, "person": person.sqid}

    def seed_rows(self, actor, key, count):
        """Give ``actor`` reads that return ``count`` rows each; return the read ids.

        One conversation of ``count`` chained messages whose first carries ``count``
        attachments, a contact with ``count`` addresses and ``count`` projects.
        """

        Message = apps.get_model("messaging", "Message")
        Person = apps.get_model("parties", "Person")
        contacts = [
            ParsedHandle(platform="email", value=f"{name}.{key}@example.test", display_name=f"{name} Contact")
            for name in ("ada", "grace", "alan")
        ]
        own = ParsedRecipient(handle=ParsedHandle(platform="email", value=actor.email))

        def attachment(name, content):
            return ParsedPart(type="application/pdf", disposition="attachment", name=name, content=content.encode())

        parsed = [
            ParsedMessage(
                external_id=f"<{key}-long-{index}@example.test>",
                platform="email",
                subject="Long conversation",
                sender=contacts[index % 3],
                recipients=(own,),
                sent_at=T0 + timedelta(days=40, hours=index),
                in_reply_to=f"<{key}-long-{index - 1}@example.test>" if index else "",
                body=ParsedPart(
                    type="multipart/mixed",
                    children=(
                        ParsedPart(text=f"Message {index} of the long conversation."),
                        *(
                            [attachment(f"brief-{number}.pdf", f"%PDF-1.4 {key} {number}") for number in range(count)]
                            if index == 0
                            else []
                        ),
                    ),
                ),
            )
            for index in range(count)
        ]
        with system_context(reason="tests.document_budgets.rows"):
            vendor = apps.get_model("integrate", "Vendor").objects.create(slug=f"budget-{key}", display_name=key)
            channel = apps.get_model("messaging", "Channel").objects.create(
                vendor=vendor,
                owner=actor,
                backend_class="manual",
                lifecycle="connected",
                display_name=f"{key} mail",
            )
            messages = Message.objects.ingest(parsed, channel=channel)
        with actor_context(actor):
            person = Person.objects.create(display_name=f"Ada {key}", given_name="Ada")
            for index in range(count):
                apps.get_model("parties", "Address").objects.create(
                    party=person,
                    label=f"home {index}",
                    street=f"{index} St James's Square",
                    city="London",
                    country="GB",
                )
                apps.get_model("projects", "Project").objects.create(
                    title=f"{key} project {index}", lead=actor, target_date=date(2027, 1, 1)
                )
        return {"thread": messages[0].thread.sqid, "person": person.sqid}

    def documents(self, ids):
        return {
            "transcript": (
                TRANSCRIPT,
                {
                    "threadId": ids["thread"],
                    "limit": 50,
                    "beforeCursor": None,
                    "throughCursor": None,
                    "afterCursor": None,
                    "anchor": "",
                    "allCopies": False,
                },
            ),
            "person": (PERSON, {"id": ids["person"]}),
            "projects": (PROJECTS, {"where": None, "order_by": [{"updated_at": "desc"}], "limit": 25, "offset": 0}),
            "identity": (IDENTITY, {"refs": []}),
            "view_as_identity": (VIEW_AS_IDENTITY, {"refs": VIEW_AS_REF}),
            "view_as_identity_refs": (VIEW_AS_IDENTITY, {"refs": VIEW_AS_REFS}),
        }

    def test_console_reads_stay_within_their_fixed_ceilings(self):
        actors = {"admin": self.admin, "member": self.member}
        ids = {role: self.seed(actor, role) for role, actor in actors.items()}
        schema = GraphQLSchemas.from_discovery().build("console")
        for role, actor in actors.items():
            for name, (document, variables) in self.documents(ids[role]).items():
                with self.subTest(actor=role, document=name):
                    rows, statements = BUDGETS[role, name]
                    measure_graphql_document(schema, document, variables, actor=actor)
                    read = measure_graphql_document(schema, document, variables, actor=actor)
                    self.assertEqual(ROWS[name](read.data), rows)
                    read.assert_ceiling(statements=statements, repeated=REPEATED.get(name, 0))

    def test_console_reads_issue_no_statement_per_row(self):
        """A read issues the same statements for six rows as for two.

        The fixed ceilings read one seed size, where a lookup issued per row hides
        inside the pinned total. Here each read returns more rows and must cost
        the same statements.
        """

        users = get_user_model().objects
        schema = GraphQLSchemas.from_discovery().build("console")
        reads = {}
        for size in ROW_SIZES:
            member = users.create_person_as_system(
                username=f"budget-rows-{size}",
                email=f"budget-rows-{size}@example.test",
                reason="tests.document_budgets.rows",
                audience="member",
            )
            documents = self.documents(self.seed_rows(member, f"rows{size}", size))
            for name in ROW_DOCUMENTS:
                document, variables = documents[name]
                measure_graphql_document(schema, document, variables, actor=member)
                read = measure_graphql_document(schema, document, variables, actor=member)
                reads[name, size] = ROWS[name](read.data), read.statements
        few, many = ROW_SIZES
        for name in ROW_DOCUMENTS:
            with self.subTest(document=name):
                (few_rows, few_statements), (many_rows, many_statements) = reads[name, few], reads[name, many]
                self.assertGreater(many_rows, few_rows, "The larger seed must return more rows.")
                self.assertEqual(
                    many_statements,
                    few_statements,
                    f"{name}: {few_statements} statements for {few_rows} rows and {many_statements} for "
                    f"{many_rows}. A statement is issued per row: batch it, never raise a ceiling.",
                )

    def test_member_reads_planner_memory(self):
        """Budget every SELECT planned by the member's person and projects documents."""

        self.assertTrue(supports_planner_memory(), "EXPLAIN MEMORY requires PostgreSQL 17 or later")
        self.seed(self.admin, "admin")
        documents = self.documents(self.seed(self.member, "member"))
        schema = GraphQLSchemas.from_discovery().build("console")
        for name in PLANNER_BUDGETS:
            with self.subTest(document=name):
                document, variables = documents[name]
                measure_graphql_document(schema, document, variables, actor=self.member)
                with capture_planner_memory(lambda sql: statement_startswith(sql, "SELECT")) as plans:
                    read = measure_graphql_document(schema, document, variables, actor=self.member)
                rows, statements = BUDGETS["member", name]
                self.assertEqual(ROWS[name](read.data), rows)
                self.assertLessEqual(read.statements, statements)
                selects, memory_mib = PLANNER_BUDGETS[name]
                self.assertEqual(len(plans), selects)
                self.assertTrue(all(plan.allocated_kib > 0 for plan in plans))
                allocated_kib = sum(plan.allocated_kib for plan in plans)
                self.assertLessEqual(
                    allocated_kib,
                    memory_mib * 1024 + PLANNER_BLOCK_KIB,
                    f"{name}: PostgreSQL allocated {allocated_kib} KiB across {selects} SELECTs; "
                    f"ceiling {memory_mib} MiB plus one {PLANNER_BLOCK_KIB} KiB planner block. "
                    "Ratchet downward when cost falls; never raise for a regression.",
                )
