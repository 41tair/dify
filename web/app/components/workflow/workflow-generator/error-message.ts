import type { WorkflowGenerateErrorResponse } from '@dify/contracts/api/console/workflow-generate/types.gen'
import type { SelectorParam } from 'i18next'

// A single structured generation error. Mirrors the backend ``errors[]`` entry
// (stable ``code`` + human ``detail`` + optional ``node_id``) so the error panel
// can localise the message and point at the offending node.

type WorkflowGeneratorErrorCode = WorkflowGenerateErrorResponse['code']

export const workflowGeneratorErrorSelectors: Record<
  WorkflowGeneratorErrorCode,
  SelectorParam<'workflowGenerator'>
> = {
  DANGLING_EDGE: ($) => $['workflowGenerator.errors.DANGLING_EDGE'],
  DUPLICATE_NODE_ID: ($) => $['workflowGenerator.errors.DUPLICATE_NODE_ID'],
  EMPTY_INSTRUCTION: ($) => $['workflowGenerator.errors.EMPTY_INSTRUCTION'],
  EMPTY_PLAN: ($) => $['workflowGenerator.errors.EMPTY_PLAN'],
  GRAPH_CYCLE: ($) => $['workflowGenerator.errors.GRAPH_CYCLE'],
  INSTRUCTION_TOO_LONG: ($) => $['workflowGenerator.errors.INSTRUCTION_TOO_LONG'],
  INVALID_BRANCH_HANDLE: ($) => $['workflowGenerator.errors.INVALID_SCHEMA'],
  INVALID_CONTAINER: ($) => $['workflowGenerator.errors.INVALID_CONTAINER'],
  INVALID_HTTP_BODY: ($) => $['workflowGenerator.errors.INVALID_SCHEMA'],
  INVALID_JSON: ($) => $['workflowGenerator.errors.INVALID_JSON'],
  INVALID_SCHEMA: ($) => $['workflowGenerator.errors.INVALID_SCHEMA'],
  MISSING_START: ($) => $['workflowGenerator.errors.MISSING_START'],
  MISSING_TERMINAL: ($) => $['workflowGenerator.errors.MISSING_TERMINAL'],
  MODEL_ERROR: ($) => $['workflowGenerator.errors.MODEL_ERROR'],
  UNKNOWN_NODE_REFERENCE: ($) => $['workflowGenerator.errors.UNKNOWN_NODE_REFERENCE'],
  UNKNOWN_TOOL: ($) => $['workflowGenerator.errors.UNKNOWN_TOOL'],
  UNRESOLVED_REFERENCE: ($) => $['workflowGenerator.errors.UNRESOLVED_REFERENCE'],
}
