from app.main import app

# Vercel Python serverless entrypoint.
# NOTE: NetLab uses in-memory workspace state (single-process design).
# On Vercel serverless, state is ephemeral and may reset on cold starts or
# when requests hit different instances. For reliable multi-user/persistent
# hosting, use an external store (Redis/Postgres/Vercel KV) and stateless APIs.
