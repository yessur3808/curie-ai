# Schwab portfolio connection (staged)

Curie can fetch the owner's balances and positions on demand with “Show my
Schwab portfolio” or “How is my stock portfolio doing?”. No credentials are
included, no account has been connected, and Hong Kong account eligibility
has not been verified. Live OAuth and account access must be tested later.

## Connect later

1. Obtain an approved Individual Trader API app through
   https://developer.schwab.com/products/trader-api--individual. Confirm that
   your specific Schwab International/Hong Kong account is eligible.
2. Provision a reachable HTTPS callback ending in `/oauth/schwab/callback` on
   Curie's API. Register that exact URL in the Schwab app. Do not expose other
   API routes publicly without reviewing their authentication.
3. Supply `SCHWAB_CLIENT_ID`, `SCHWAB_CLIENT_SECRET`, and
   `SCHWAB_REDIRECT_URI` through secure configuration, never chat or git.
   Curie's runtime loads `.env` then `instances/curie.env` overrides.
4. Ensure `MASTER_USER_ID`, `CURIE_SETUP_TOKEN`, and the existing encrypted
   credential vault are configured. The file vault requires
   `CURIE_CREDENTIAL_KEY`; an already configured Infisical backend is also
   supported. Restart only `curie-main` after configuration changes.
5. With the API enabled, request `GET /oauth/schwab/start?owner_id=OWNER`
   using the `X-Curie-Setup-Token` header, then open the returned authorization
   URL. Sign in and consent on Schwab's website, not in Curie chat.
6. Verify the callback and ask Curie for a portfolio snapshot. Verify displayed
   values against Schwab before relying on them. Tokens refresh automatically
   when possible; expired consent requires reconnecting.

## Safety boundaries

- Owner-only checks apply both to setup and every portfolio request.
- Portfolio access is a fixed GET to `/trader/v1/accounts?fields=positions`.
  Only OAuth exchange/refresh uses POST. No orders, transfers, or arbitrary
  brokerage endpoints are exposed.
- This is application-enforced read-only, NOT a claim that Schwab issues a
  broker-enforced read-only token. Review consent permissions before approving.
- Tokens use Curie's encrypted vault. Returned data excludes account numbers
  and includes only allowlisted summary fields, but holdings are still private
  financial data and enter Curie's normal response/history pipeline.
- Built-in Uvicorn access logging is disabled to avoid logging callback codes.
  HTTPS proxies must also suppress/redact callback query strings. If launching
  Uvicorn directly, pass `--no-access-log`.
- Disconnect by revoking authorization with Schwab and deleting the `schwab`
  credential using the existing credential-vault service. Remove app secrets
  if retiring the connection.

## Reporting scope

The tool supplies broker data for Curie's normal conversational response;
prices may lag. Missing fields are marked unavailable, not guessed.
Automatic portfolio messages and personalized buy recommendations are not
enabled. After connection, choose a reporting schedule and investment goals,
risk tolerance and horizon before adding investment research. Research must
separate observed facts from opinions and never place trades.

Offline tests cover request boundaries, owner checks, field redaction, OAuth
single-use state and token refresh. They do not certify Schwab HK eligibility
or production API compatibility.
