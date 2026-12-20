# CHANGELOG

<!-- version list -->

## v0.5.0 (2026-12-20)

### Continuous Integration

- Automatic releases with python-semantic-release
  ([`d1b588c`](https://github.com/geoffo-dev/bedrock-mantle/commit/d1b588cfa06c2498854d021c63e849d7c27feb9c))

### Features

- End-user dashboard, and recording of prompts and responses per key
  ([`ced4854`](https://github.com/geoffo-dev/bedrock-mantle/commit/ced485462aa671460eb800fc4a1610acf00c6cb7))


## v0.4.0 (2026-12-20)

### Bug Fixes

- Security review findings in the usage store and sign-in
  ([`62c03ed`](https://github.com/geoffo-dev/bedrock-mantle/commit/62c03edcd07ffeeef7719d10c75f83e9c71b7c55))

- Sign-in refused for 30 s after the host boots
  ([`3add52b`](https://github.com/geoffo-dev/bedrock-mantle/commit/3add52b8253c29da548df6038ad0c54bb301f781))

### Documentation

- Deployment guide and client setup guide
  ([`4d50afe`](https://github.com/geoffo-dev/bedrock-mantle/commit/4d50afe73c49f885822d9ef63fd14aefa7cffce3))

- Refresh admin screenshots for cost tracking; make Activity's Detail column visible
  ([`ae75489`](https://github.com/geoffo-dev/bedrock-mantle/commit/ae7548951d1214e5d9194c0ec1f5083cd5098173))

### Features

- Admin UI with OIDC login, managed keys, and Prometheus/Grafana bundle
  ([`1179057`](https://github.com/geoffo-dev/bedrock-mantle/commit/1179057ebe05a01659e425baf012df3e09ca3a93))

- Cost estimates and monthly budgets
  ([`f553e5a`](https://github.com/geoffo-dev/bedrock-mantle/commit/f553e5ac38cdbeafd18041567a0a09dbe4df1bd6))

- Optional CORS for /v1; docs for Strands Agents and kagent
  ([`011722c`](https://github.com/geoffo-dev/bedrock-mantle/commit/011722cfbab1163b9e6144d7cefba3d6f6b59c58))

- Optional security controls (per-key policy, limits, inspection, audit log, metrics)
  ([`a4b2a42`](https://github.com/geoffo-dev/bedrock-mantle/commit/a4b2a42d7d6cf5d4b498ae5362ffb8790be29f76))

- Per-request list in the key portal; keep captured content out of the usage store
  ([`8524c72`](https://github.com/geoffo-dev/bedrock-mantle/commit/8524c72b412d37e5b300a9f17bd911f20b229b93))

- Self-service key portal with per-person limits and tiers
  ([`9d6e123`](https://github.com/geoffo-dev/bedrock-mantle/commit/9d6e12356cb5c2b41aa16296fa55d32be7c0369f))


## v0.3.0 (2026-11-09)

### Features

- IN_REGION_ONLY refuses cross-region inference profiles
  ([`59c7f24`](https://github.com/geoffo-dev/bedrock-mantle/commit/59c7f24feca75564fab70c11cb2391c1fd3f520d))


## v0.2.0 (2026-11-09)

### Features

- Api: bedrock, Claude via bedrock-runtime InvokeModel
  ([`e711169`](https://github.com/geoffo-dev/bedrock-mantle/commit/e711169618bc3371cf266f641773e77a25ad89d4))


## v0.1.0 (2026-11-09)

- Initial Release
