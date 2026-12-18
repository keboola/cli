"""Targeted transformation checks. Protect workflows and review the exact SHA."""

PREVIEW_SETUP = """      - name: Prepare targeted output checks
        if: ${{ vars.KBAGENT_OUTPUT_CHECK != '' }}
        env:
          CHECK_JSON: ${{ vars.KBAGENT_OUTPUT_CHECK }}
        run: |
          python3 -I -c 'import json,sys; v=json.load(sys.stdin); json.dump(v if isinstance(v,list) else [v],sys.stdout)' <<< "$CHECK_JSON" > "$RUNNER_TEMP/expected.json"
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
          python3 -I -c 'import json,sys; v=json.load(sys.stdin); json.dump(v if isinstance(v,list) else [v],sys.stdout)' <<< "$CHECK_JSON" > "$RUNNER_TEMP/checks.json"
          "$(uv tool dir)/keboola-cli/bin/python" -I -m keboola_agent_cli.services._ci_output "$SYNC_DIR" "$RUNNER_TEMP" | tee -a "$GITHUB_STEP_SUMMARY"
"""
