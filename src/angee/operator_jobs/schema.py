"""Worker observations on the admin console only."""

import strawberry

from angee.operator.schema import connection_reader
from angee.operator_jobs.status import JobsStatus, read_status


@strawberry.type
class JobsQuery:
    @strawberry.field(name="jobsStatus")
    def jobs_status(self, refresh: bool | None = False) -> JobsStatus | None:
        """Read the shared sample only after checking the current actor."""
        if connection_reader() is None:
            return None
        return read_status(refresh is True)


schemas = {"console": {"query": [JobsQuery]}}
