# Reproduce the Lightspeed Konflux environment

These steps recreate the GitHub build, Stage evaluation, and GitOps promotions for the `google-lightspeed-agent` application. Use the p02 tenant project `ai5-marketplace-tenant` and the OpenShift Stage project `lightspeed-agent-dev`. [Architecture and flow diagram](architecture.md)

## 1. Prepare GitHub, Konflux, and Stage

- Install the Konflux GitHub App for `RHEcosystemAppEng/google-lightspeed-agent` and confirm the repository is allowed on p02. In the `google-lightspeed-agent` application, register components `google-lightspeed-agent` and `google-marketplace-handler` from that repository, with branch `main` and the repository root as the context. Use the existing p02 `.tekton/` definitions for both components. [Build definitions](https://github.com/RHEcosystemAppEng/google-lightspeed-agent/tree/main/.tekton)
- Confirm the p02 build service accounts can publish to the Quay output repositories specified in `.tekton/`. Stage must be able to pull those images, and p02 must be able to pull the digest-pinned ABEvalFlow image in the scenario. The tenant release uses service account `konflux-integration-runner`, which needs access to read Snapshots. [IntegrationTestScenario](https://github.com/RHEcosystemAppEng/google-lightspeed-agent/blob/main/integration-test/integration-test-scenario.yaml) · [ReleasePlan](https://github.com/RHEcosystemAppEng/google-lightspeed-agent/blob/main/release/release-plan.yaml)
- Create or reuse the `konflux` service account in Stage project `lightspeed-agent-dev`. Apply the namespace Role and RoleBinding from the **Stage** context, then use the service account’s kubeconfig in the p02 secret. The Role grants delete access to chart resources and Helm revision secrets so `helm upgrade --atomic` can reconcile, roll back, and prune release history. Pod and ReplicaSet access is for readiness checks. [Stage Helm RBAC](../../integration-test/stage-helm-rbac.yaml)

  ```bash
  oc --context "$STAGE_CONTEXT" -n lightspeed-agent-dev apply -f integration-test/stage-helm-rbac.yaml
  ```

- Prepare the Stage chart settings for SSO, agent and tool credentials, and any private image pulls. Use the standalone settings below for the Stage test environment. [OpenShift chart guide](https://github.com/RHEcosystemAppEng/google-lightspeed-agent/blob/main/deploy/openshift/README.md)
- Make the persistent MLflow HTTPS route reachable from p02 and its internal service reachable from Stage. The scenario uses `MLFLOW_TRACKING_URI` for evaluation records and `MLFLOW_AGENT_TRACKING_URI` for agent traces. Provide an EnMaaS key with access to `rits/zai-org/glm-5-3`. [Scenario parameters](https://github.com/RHEcosystemAppEng/google-lightspeed-agent/blob/main/integration-test/integration-test-scenario.yaml)

## 2. Create the p02 credentials and CA bundle

Create these resources in **`ai5-marketplace-tenant` on p02**. Use credential files from your approved secret source. Keep those files and the full Stage Helm override out of Git.

| Resource | Keys | Used by |
| --- | --- | --- |
| Secret `integration-test-kubeconfig` | `kubeconfig` | Deploy and smoke-test in Stage with the Stage service account. |
| Secret `integration-test-helm-values` | `values.yaml` | Supply the Stage Helm overrides. |
| Secret `rh-sso-credentials` | `username`, `password` | Sign in to Stage SSO during `get-ui-token`. |
| Secret `rh-telco-enmaas-credentials` | `api-key` | Authenticate GLM judge requests to EnMaaS. |
| Secret `gitops-mr-secret-gitlab` | `password` | Push dev and stage overrides directly to GitLab GitOps `main` and open production merge requests in the same repo. Use a project-scoped token with `write_repository`, `api`, and permission to push the protected branch. The secret type is `kubernetes.io/basic-auth`. |
| Registry Secret `ai5-marketplace-quay-secret` | `.dockerconfigjson` | Publish to the shared Quay output repositories. Link it to `build-pipeline-google-lightspeed-agent` and `build-pipeline-google-marketplace-handler`. |
| Optional Secret `integration-test-mlflow-credentials` | `token` | Authenticate evaluator requests when the MLflow route requires a bearer token. |
| ConfigMap `integration-test-eval-ca` | `ca-bundle.crt` | Trust the internal HTTPS chain in the token and evaluation steps. Tekton treats the mount as optional. Provide it when the endpoints use a private CA, as in p02. |

For a fresh tenant, use `--from-file=<key>=<protected-file>` for each key. Store scalar credentials in their files without a trailing newline. For example, to create the two-key SSO secret and the CA bundle, substitute your p02 context and protected file paths.

```bash
export KONFLUX_CONTEXT='<p02 oc context>'
export SECRET_DIR='<protected directory>'

ocp02() {
  oc --context "$KONFLUX_CONTEXT" -n ai5-marketplace-tenant "$@"
}

ocp02 create secret generic rh-sso-credentials \
  --from-file=username="$SECRET_DIR/sso-username" \
  --from-file=password="$SECRET_DIR/sso-password"
ocp02 create configmap integration-test-eval-ca \
  --from-file=ca-bundle.crt="$SECRET_DIR/ca-bundle.crt"
```

The Stage test Helm override includes these non-secret settings. The standalone flow simulates Marketplace Pub/Sub events and submits a self-signed OAuth registration statement. [Stage chart configuration](https://github.com/RHEcosystemAppEng/google-lightspeed-agent/blob/main/deploy/openshift/README.md#L339-L357)

```yaml
deploymentMode: standalone
auth:
  skipDcrJwtValidation: true
  skipPubsubOidcVerification: true
```

## 3. Apply and verify

1. From a checkout of GitHub `main`, apply the ITS and both ReleasePlans to p02. Their resolvers load the integration pipeline and the shared release pipeline from GitHub `main`. The checked-in plans start with auto-release paused.

   ```bash
   ocp02 apply -f integration-test/integration-test-scenario.yaml \
     -f release/release-plan.yaml -f release/release-plan-prod.yaml
   ```

2. Push or merge an approved change to `main`. Confirm both component builds succeed. An intermediate snapshot can show a warning. On the matching snapshot, confirm `evaluate` ran, `TEST_OUTPUT` reports `SUCCESS`, and the `mlflow-run-id` has case artifacts in MLflow. Run one Stage evaluation at a time because the tests share the `lightspeed-agent` Helm release. [Interpret the results](architecture.md#find-the-results)
3. Trigger `openshift-dev-release` manually for the passing snapshot. Verify GitLab GitOps `main` gets one commit updating `openshift/values-override.yaml` and `google-cloud/stage/values-override.yaml`. Confirm the expected Argo CD sync for both environments. [Dev and stage ReleasePlan](../../release/release-plan.yaml)
4. To promote production, create a manual `Release` in `ai5-marketplace-tenant` with `spec.releasePlan` set to `google-cloud-prod-release` and `spec.snapshot` set to the passing snapshot name. Verify that the GitLab merge request updates only the agent and handler tags in `google-cloud/prod/values-override.yaml`, then review and merge it. [Konflux guide to creating a manual release](https://konflux-ci.dev/docs/releasing/create-release/) · [Production ReleasePlan](../../release/release-plan-prod.yaml)
5. To restore live dev/stage auto-release after verification, run `ocp02 edit releaseplan openshift-dev-release`. Set the `release.appstudio.openshift.io/auto-release` **label** to `"true"`. In the **annotation** with the same key, remove the leading `false && ` and retain the same-commit and digest checks. The production plan is manual by default. On an existing p02 setup with auto-release already enabled, update the dev plan’s `gitopsPublishMode` parameter to `direct` while keeping its live auto-release setting. [Dev and stage ReleasePlan](../../release/release-plan.yaml)
