# Lightspeed agent evaluation in Konflux

The Konflux build definitions in `.tekton` run on pull requests and pushes for
`google-lightspeed-agent` and `google-marketplace-handler`. The integration
scenario runs on pushes to `main` when both components were built from the same
GitHub commit. It deploys their images by digest, acquires a fresh Stage SSO
token, and scores the commit's `evals/dataset.json` with ABEvalFlow. The evaluation
task publishes `TEST_OUTPUT` and `mlflow-run-id`. MLflow stores case scores and
their associated agent traces.

## Matching agent and handler builds

Konflux creates a Snapshot as each push build finishes. When only one image is
present or the Git revisions differ, this scenario reports a warning and skips
deployment, Stage sign-in, and evaluation. The next Snapshot with both images
at the same Git revision runs the required evaluation.

Konflux treats warnings as passing for auto-release. Configure the application's
ReleasePlan with the `release.appstudio.openshift.io/auto-release` annotation
from [auto-release.cel](auto-release.cel) before enabling automatic releases.
It checks both component names, Git sources, revisions, and image digests.
Keep the same-named label set to `"false"` as a fallback for controllers that
do not support the annotation. Prefix the annotation expression with
`false &&` while releases are paused.

## Connect the existing Konflux application

1. Verify the GitHub App for the target Konflux cluster and move this repository's
   PaC registration to that cluster. Konflux treats a component's Git source as
   immutable. Re-onboard both component names from GitHub `main` with their
   current build contexts and output repositories. Preserve the application's
   integration scenarios when replacing the component records.
2. In `agent-deploy-and-evaluate`, use the public GitHub Git resolver URL and pin
   the reviewed commit containing `integration-test/pipeline-abevalflow.yaml`.
   Keep the `push` context. The public resolver requires only `url`, `revision`,
   and `pathInRepo`.
3. Keep the existing evaluator image digest and MLflow settings. Set `JUDGE_URL`
   to the judge endpoint used by the cluster. The stage kubeconfig, Helm values,
   SSO credentials, judge credentials, and CA bundle stay in Konflux. The CA
   bundle must trust the Stage routes used by the login and evaluator.
4. Trigger both push builds from one GitHub `main` commit. Verify the resulting
   matched Snapshot reports `SUCCESS` and use the emitted MLflow run ID to check
   the eight cases and their linked traces.
