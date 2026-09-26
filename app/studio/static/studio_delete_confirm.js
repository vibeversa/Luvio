/* ==========================================================================
   studio_delete_confirm.js — the type-to-confirm rule for Delete
   ==========================================================================

   Extracted from app/studio/static/studio.js so the gate can be unit tested
   without a browser. studio.js owns the presentation; this file owns the
   decision, and studio.js delegates to it. There is exactly one implementation
   of the rule, so the tested behaviour and the shipped behaviour cannot drift.

   Delete is the one irreversible action in the Studio: `delete_job()` hard-
   unlinks the job directory, the source video and the rendered output, with no
   Recycle Bin and no undo. The rule is therefore an exact string match — no
   trimming, no case folding, no "close enough" prefix. An empty, partial,
   case-shifted or whitespace-padded string must all fail, because those are
   exactly the shapes produced by an accidental Enter keypress.

   Plain ES2018, no build step, no dependencies.
   ========================================================================== */

(function (scope) {
  "use strict";

  /**
   * The identifier a user reads at the top of the job page. The job id is the
   * directory name and what the header shows, so it is what must be retyped.
   */
  function jobDisplayId(job) {
    if (!job) return "";
    if (job.job_id) return String(job.job_id);
    if (job.input_path) return String(job.input_path).split(/[\\/]/).pop();
    return "";
  }

  /**
   * Exact-match test.
   *
   * Strict on purpose: `String()` is not applied to `typed`, so a non-string
   * (null, undefined, a number) can never be coerced into a match.
   */
  function deleteConfirmMatches(typed, expected) {
    if (typeof typed !== "string") return false;
    return typed === String(expected == null ? "" : expected);
  }

  /**
   * Whether the commit action may fire.
   *
   * @param {string} typed current field value
   * @param {string} expected the id the user must reproduce
   * @returns {boolean}
   */
  function canCommitDelete(typed, expected) {
    if (!expected) return false;          // nothing to confirm against
    return deleteConfirmMatches(typed, expected);
  }

  scope.studioDeleteConfirm = {
    jobDisplayId: jobDisplayId,
    deleteConfirmMatches: deleteConfirmMatches,
    canCommitDelete: canCommitDelete,
  };

  if (typeof module !== "undefined" && module.exports) {
    module.exports = scope.studioDeleteConfirm;
  }
})(typeof globalThis !== "undefined" ? globalThis : this);
