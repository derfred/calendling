// calendling's Kubernetes objects, as a dependency-free jsonnet library.
//
//   local calendling = import 'github.com/derfred/calendling/deploy/jsonnet/main.libsonnet';
//   calendling.objects(calendling.config)
//
{
  config:: import 'config.libsonnet',

  objects(cfg):: (
    local labels = { 'app.kubernetes.io/name': cfg.name };
    local meta(name) = { name: name, namespace: cfg.namespace, labels: labels };

    // The public host, and the Service's names for in-cluster MCP clients.
    local allowedHosts = (if cfg.host == null then [] else [cfg.host]) + [
      std.join('.', [cfg.name] + suffix)
      for suffix in [[], [cfg.namespace], [cfg.namespace, 'svc'], [cfg.namespace, 'svc', 'cluster', 'local']]
    ];
    local env =
      (if std.objectHas(cfg.env, 'MCP_ALLOWED_HOSTS') then []
       else [{ name: 'MCP_ALLOWED_HOSTS', value: std.join(',', allowedHosts) }])
      // The web login redirects here; config.py falls back to the first allowed host.
      + (if cfg.host == null || std.objectHas(cfg.env, 'PUBLIC_URL') then []
         else [{ name: 'PUBLIC_URL', value: 'https://' + cfg.host }])
      + (if std.objectHas(cfg.env, 'DATABASE_URL') then []
         else [{
           name: 'DATABASE_URL',
           valueFrom: { secretKeyRef: { name: cfg.database.secretName, key: cfg.database.key } },
         }])
      + [{ name: k, value: cfg.env[k] } for k in std.objectFields(cfg.env)];

    [
      {
        apiVersion: 'apps/v1',
        kind: 'Deployment',
        metadata: meta(cfg.name) + { labels+: { 'app.kubernetes.io/version': cfg.version } },
        spec: {
          // One pod at a time: each syncs every account, and Microsoft's refresh
          // tokens rotate.
          replicas: 1,
          strategy: { type: 'Recreate' },
          selector: { matchLabels: labels },
          template: {
            metadata: { labels: labels },
            spec: {
              securityContext: {
                runAsNonRoot: true,
                runAsUser: 1001,  // the image's `app` user (Dockerfile)
                runAsGroup: 1001,
                seccompProfile: { type: 'RuntimeDefault' },
              },
              containers: [{
                name: 'server',
                image: cfg.image,
                args: ['calendling', 'serve', '--port', '8000'],
                securityContext: {
                  allowPrivilegeEscalation: false,
                  readOnlyRootFilesystem: true,
                  capabilities: { drop: ['ALL'] },
                },
                envFrom: [{ secretRef: { name: cfg.secretName, optional: true } }],
                env: env,
                ports: [{ name: 'http', containerPort: 8000, protocol: 'TCP' }],
                // Ready: the database answers. Alive: the process does, so that
                // a database outage does not restart it.
                readinessProbe: {
                  httpGet: { path: '/readyz', port: 'http' },
                  initialDelaySeconds: 3,
                  periodSeconds: 10,
                },
                livenessProbe: {
                  httpGet: { path: '/healthz', port: 'http' },
                  initialDelaySeconds: 10,
                  periodSeconds: 30,
                },
                resources: cfg.resources,
                // Python writes nothing but temp files.
                volumeMounts: [{ name: 'tmp', mountPath: '/tmp' }],
              }],
              volumes: [{ name: 'tmp', emptyDir: { sizeLimit: '64Mi' } }],
            },
          },
        },
      },
      {
        apiVersion: 'v1',
        kind: 'Service',
        metadata: meta(cfg.name),
        spec: {
          type: 'ClusterIP',
          selector: labels,
          ports: [{ name: 'http', port: 80, targetPort: 'http', protocol: 'TCP' }],
        },
      },
    ]
  ),
}
