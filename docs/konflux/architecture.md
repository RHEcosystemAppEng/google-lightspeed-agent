# Lightspeed build and evaluation on Konflux

The `RHEcosystemAppEng/google-lightspeed-agent` monorepo supplies two components in p02 project `ai5-marketplace-tenant`. Konflux builds them independently. The evaluation deploys a matching pair to OpenShift Stage project `lightspeed-agent-dev`. [GitHub repository](https://github.com/RHEcosystemAppEng/google-lightspeed-agent)

```mermaid
flowchart TD
    GitHub["GitHub PR targeting main or push to main"] --> Builds["Konflux p02 builds agent and handler separately"]
    Builds --> Quay["Quay holds the component images"]
    Quay --> Snapshot["Konflux Snapshot records image digests and source SHAs"]
    Snapshot --> EC["Enterprise Contract checks"]
    Snapshot -->|Push| Match{"Both images from the same GitHub commit?"}
    Match -->|No| Skip["Record a warning and skip Stage evaluation"]
    Match -->|Yes| Stage["Stage lightspeed-agent-dev<br/>Deploy by digest with Helm and smoke-test the routes"]
    Stage --> Token["get-ui-token obtains a fresh SSO token via the Stage UI"]
    Token --> Eval["ABEValFlow sends dataset cases to Stage and scores replies"]
    Eval -->|"Authenticated A2A requests"| Stage
    Eval <-->|"Replies and structured verdicts"| GLM["EnMaaS GLM 5.3 judge"]
    Stage -->|"Stage MLflow service"| AgentTraces["MLflow lightspeed-konflux-agent<br/>Agent and tool traces"]
    Eval -->|"MLflow HTTPS route"| EvalResults["MLflow lightspeed-konflux-eval<br/>Run status, scores, and case artifacts"]
    Eval --> Konflux["Konflux evaluate task<br/>TEST_OUTPUT and mlflow-run-id"]
```

## Build and evaluate

1. **Build the two images.** Pipelines as Code runs the component-specific Tekton definitions in `.tekton/` for PRs targeting `main` and pushes to `main`. The agent uses `Containerfile` and the handler uses `Containerfile.marketplace-handler`. On a push, each completed build can create a Snapshot containing the new image and the latest available image of the other component. [Tekton definitions](https://github.com/RHEcosystemAppEng/google-lightspeed-agent/tree/main/.tekton) · [Konflux monorepo behavior](https://konflux-ci.dev/docs/patterns/managing-monorepo-applications/)
2. **Select a matching push snapshot.** The required `agent-deploy-and-evaluate` scenario runs in the `push` context. `check-monorepo-sha` checks the source repository and both commit SHAs. A missing or older partner in an intermediate snapshot produces a warning and skips deployment, token acquisition, and evaluation. [Scenario](https://github.com/RHEcosystemAppEng/google-lightspeed-agent/blob/main/integration-test/integration-test-scenario.yaml) · [Integration pipeline](https://github.com/RHEcosystemAppEng/google-lightspeed-agent/blob/main/integration-test/pipeline-abevalflow.yaml)
3. **Deploy and authenticate.** Helm uses both snapshot image digests and the chart from the exact snapshot commit. It deploys the `lightspeed-agent` release to Stage and smoke-tests the agent and UI routes. The token task uses the Stage SSO account to obtain a fresh A2A access token. [Integration pipeline](https://github.com/RHEcosystemAppEng/google-lightspeed-agent/blob/main/integration-test/pipeline-abevalflow.yaml) · [Token helper](https://github.com/RHEcosystemAppEng/google-lightspeed-agent/blob/main/scripts/get_ui_token.py)
4. **Run and score the cases.** ABEvalFlow reads `evals/dataset.json` from that same commit, sends authenticated A2A requests to Stage, and grades the responses with `rits/zai-org/glm-5-3`. The scenario uses the Anthropic-compatible EnMaaS endpoint, `low` reasoning effort, and streaming. ABEvalFlow also checks expected tool calls against the agent traces. [Dataset](https://github.com/RHEcosystemAppEng/google-lightspeed-agent/blob/main/evals/dataset.json) · [Judge settings](https://github.com/RHEcosystemAppEng/google-lightspeed-agent/blob/main/integration-test/integration-test-scenario.yaml)

## Find the results

| Where | What to inspect |
| --- | --- |
| Konflux, `evaluate` task | `TEST_OUTPUT` gives the execution verdict. `mlflow-run-id` identifies the evaluation record. A Tekton run can finish executing and still report an evaluation failure. |
| MLflow, `lightspeed-konflux-eval` | Open the run’s artifacts. `summary.json` lists coverage and errors. `cases/<case-id>.json` contains the prompt, response, scores, rationales, and any linked agent trace IDs. |
| MLflow, `lightspeed-konflux-agent` | Open the linked trace to inspect agent execution, model calls, and tool spans. The Stage deployment exports these traces to the internal MLflow service. |

The evaluator uses the MLflow HTTPS route in `MLFLOW_TRACKING_URI`. Stage uses the internal service in `MLFLOW_AGENT_TRACKING_URI`. Both reach the same tracker. [MLflow](https://lightspeed-agent-mlflow-lightspeed-agent-mlflow.apps.ai5-devel.apps.eco-engineering.lab.eng.tlv2.redhat.com/) · [Tracking configuration](https://github.com/RHEcosystemAppEng/google-lightspeed-agent/blob/main/integration-test/integration-test-scenario.yaml)

## Release

Both ReleasePlans use the same tenant pipeline on GitHub `main`. Promotion starts from a passing snapshot that contains both images from the same GitHub commit. [Shared release pipeline](../../release/pipeline.yaml)

| ReleasePlan | Trigger | Destination | How changes land |
| --- | --- | --- | --- |
| `openshift-dev-release` | Automatic after rollout | GitLab GitOps `main` | Pushes one commit updating `openshift/values-override.yaml` and `google-cloud/stage/values-override.yaml`. Argo CD syncs dev and stage. |
| `google-cloud-prod-release` | [Manual](https://konflux-ci.dev/docs/releasing/create-release/) | Same GitLab GitOps repo | Opens a merge request that updates only `google-cloud/prod/values-override.yaml`. |

Both checked-in plans start with auto-release paused. Enable it for dev and stage after verifying the first direct push. Both plans use `gitops-mr-secret-gitlab`.

[Dev and stage ReleasePlan](../../release/release-plan.yaml) · [Production ReleasePlan](../../release/release-plan-prod.yaml)

[Reproduce the environment](reproduce-environment.md)
