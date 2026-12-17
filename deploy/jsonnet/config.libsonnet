// Defaults for calendling's Kubernetes objects. A deployment overrides what it
// needs and passes the result to objects():
//
//   local calendling = import 'github.com/derfred/calendling/deploy/jsonnet/main.libsonnet';
//   calendling.objects(calendling.config)
{
  name: 'calendling',
  namespace: 'calendling',

  // The release this library belongs to. `scripts/release.sh` bumps VERSION,
  // and the release workflow publishes the image under the same tag, so a
  // library pinned at tag vX.Y.Z always deploys image X.Y.Z.
  version: std.stripChars(importstr 'VERSION', ' \n'),
  image: 'ghcr.io/derfred/calendling:' + self.version,

  // The library renders no Ingress: exposing the Service (Ingress, Gateway,
  // auth proxy) is the deployment's job, and so is deciding who may reach
  // it, since calendling checks no credentials. `host` is the public hostname
  // it is exposed under, if any; with the Service's in-cluster names it is
  // the default for MCP_ALLOWED_HOSTS. null: in-cluster names only.
  host: null,

  // Every key of this Secret becomes an env var (see calendling/config.py):
  // ACCOUNTS (and ACCOUNTS1, ..., one account object each), TOKEN_KEY. Created
  // by the platform. Optional in the pod: the server starts without it, and
  // /api/status says what is missing.
  secretName: 'calendling-secrets',

  // Postgres: DATABASE_URL from this Secret and key (the CloudNativePG
  // `<cluster>-app` Secret).
  database: { secretName: 'postgres-app', key: 'uri' },

  // Plain, non-secret settings, as env vars, e.g. { TIMEZONE: 'Europe/Berlin' }.
  // They win over keys of the same name in `secretName`.
  env: {},

  resources: {
    requests: { cpu: '20m', memory: '128Mi' },
    limits: { cpu: '1', memory: '512Mi' },
  },
}
