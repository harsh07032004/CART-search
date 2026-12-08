# Hosting on AWS

`cloudformation.yml` creates one EC2 server running `docker-compose.yml` (Elasticsearch, MongoDB,
API), a fixed address, a firewall open only to CloudFront, and a CloudFront distribution for HTTPS.
The frontend is hosted separately on Cloudflare (`frontend/wrangler.jsonc`).

**Launch:** AWS console, region Asia Pacific (Mumbai) → CloudFormation → Create stack → Upload a
template file → `cloudformation.yml` → stack name `cart-search` → keep the defaults → Submit.
The `ApiUrl` output is the API address.

**Cost** (approximate list prices): t3.small, 30 GB disk and one public address come to about
US$ 22 a month, so US$ 100 of credit lasts roughly four months.

**Stop all charges:** delete the `cart-search` stack.

Trade-offs: one server, no backups (the demo catalogue is re-seeded nightly), CloudFront to server
is plain HTTP inside the firewall rule, and product editing is open to visitors by design.
