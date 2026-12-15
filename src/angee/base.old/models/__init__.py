"""Native discovery entrypoint for foundation model declarations.

Addons import abstract capabilities from their declaring modules. Native grant
origin metadata belongs to this app; REBAC owns the related authorization rows.
"""

from .grants import GrantOrigin as GrantOrigin
