"""Opt-in output verification for one isolated transformation in a PR-mode repo.

The repository owner supplies the expectation independently of a PR. Preview
checks the target before running a job. Apply reuses the same contract after
the receipt is committed, so a failed assertion cannot lose the write record.
"""

PREVIEW_SETUP = """      - name: Prepare trusted output check
        if: ${{ vars.KBAGENT_OUTPUT_CHECK != '' }}
        env:
          CHECK_JSON: ${{ vars.KBAGENT_OUTPUT_CHECK }}
        run: |
          printf '%s' "$CHECK_JSON" > "$RUNNER_TEMP/expected.json"
          jq -e '[.config_id, .component_id] | all(type == "string" and length > 0)' "$RUNNER_TEMP/expected.json" >/dev/null
"""

PREVIEW_GATE = """  output-check:
    needs: preview
    name: ${{ github.event.action == 'labeled' && 'label-only' || 'output-check' }}
    if: ${{ always() && vars.KBAGENT_OUTPUT_CHECK != '' && github.event.action != 'labeled' }}
    runs-on: RUNNER_LABEL
    permissions: {}
    steps:
      - name: Require a completed preview
        env:
          PREVIEW_RESULT: ${{ needs.preview.result }}
        run: |
          test "$PREVIEW_RESULT" = success
"""

POST_APPLY = """      - name: Verify applied transformation output
        if: ${{ success() && vars.KBAGENT_OUTPUT_CHECK != '' }}
        env:
          CHECK_JSON: ${{ vars.KBAGENT_OUTPUT_CHECK }}
        run: |
          set -euo pipefail
          expected="$RUNNER_TEMP/expected.json"
          printf '%s' "$CHECK_JSON" > "$expected"
          component=$(jq -er '.component_id | strings | select(length > 0)' "$expected")
          config=$(jq -er '.config_id | strings | select(length > 0)' "$expected")
          jq -e --arg c "$component" --arg id "$config" '
            .status == "ok" and .data.receipt.status == "ok" and
            any(.data.pushed_details[]?; .component_id == $c and (.config_id|tostring) == $id
              and .change_type == "modified" and (.is_row != true))' "$RUNNER_TEMP/push.json" >/dev/null || {
            echo "Output unverified. No confirmed matching transformation update." >> "$GITHUB_STEP_SUMMARY"
            exit 1
          }
          echo "Applied. Output verification pending until the job passes." >> "$GITHUB_STEP_SUMMARY"
          result="$RUNNER_TEMP/verified.json"
          if ! kbagent --json job run --project __env__ --component-id "$component" --config-id "$config" --wait --verify-output "$expected" > "$result"; then
            echo "Applied, output verification failed. Check the job before retrying." >> "$GITHUB_STEP_SUMMARY"
            jq -r 'select(.error.details.verification == "unverified") |
              .error.details.job_id | strings | select(test("^[0-9]+$")) |
              "Job \\(.) succeeded. Output download failed. Do not start a second job."' "$result" >> "$GITHUB_STEP_SUMMARY" || true
            exit 1
          fi
          jq -er '.data.verification | select(.status=="passed") | "Verified job \\(.job_id), \\(.rows) rows."' "$result" >> "$GITHUB_STEP_SUMMARY"
"""
