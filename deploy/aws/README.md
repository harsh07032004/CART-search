# Hosting on AWS

`cloudformation.yml` creates one EC2 server running `docker-compose.yml` (Elasticsearch, MongoDB,
API) and a fixed address. The frontend and the HTTPS front door are a Cloudflare Worker
(`frontend/worker.js`, `frontend/wrangler.jsonc`) that serves the app and forwards API calls to
the server.

**Launch:** AWS console, region Asia Pacific (Mumbai) → CloudFormation → Create stack → Upload a
template file → `cloudformation.yml` → stack name `cart-search` → keep the defaults → Submit.
The `ApiOrigin` output is the server address; pass it to `wrangler deploy --var API_ORIGIN:<it>`.

**Cost** (approximate list prices): t3.small, 20 GB disk and one public address come to about
US$ 20 a month, so US$ 100 of credit lasts roughly five months.

**Stop all charges:** delete the `cart-search` stack.

Trade-offs: one server, no backups (the demo catalogue is re-seeded nightly), the Worker talks plain
HTTP to the server (the data is a public demo catalogue; nothing secret travels), the server's web
port is open to the internet, and product editing is open to visitors by design.
