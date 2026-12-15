"""Django foundations for composed Angee applications.

Use AngeeModel for a policy-aware record and AngeeDataModel for a record
with an opaque public ID and timestamps. Add capabilities on the models
that need them. Django owns storage, REBAC owns permission decisions, and
django-compose resolves declarations when the host is assembled.
"""
