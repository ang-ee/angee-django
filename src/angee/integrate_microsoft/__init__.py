"""Microsoft OAuth addon for Angee's integration layer.

Owns everything Microsoft-specific about authenticating to Microsoft: the
``microsoft`` :class:`~angee.integrate_microsoft.providers.MicrosoftType` preset
(the Microsoft identity platform's v2.0 endpoints for personal accounts, OIDC
metadata, claims and the scope catalogue) and the install seed for the
deployment's ``microsoft`` client. Outlook.com and Hotmail mailboxes are read
over IMAP with the client's token (``MicrosoftType.imap_access``); Microsoft
refuses password sign-in to them. The addon carries no login policy.
Registering the client: ``docs/howto/microsoft-oauth-client.md``.
"""
