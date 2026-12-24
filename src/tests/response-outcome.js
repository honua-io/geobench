// Every request has one outcome: a valid answer, an explicit error or a wrong answer.
// The error budget is applied to the exported counts by scripts/error_budget.py.
import { Rate, Trend } from "k6/metrics";
import { isExplicitError } from "./explicit-errors.js";

var errors = new Rate("errors");
var explicitErrors = new Rate("explicit_errors");
var wrongAnswers = new Rate("wrong_answers");
var successfulDuration = new Trend("successful_duration", true);

export function recordOutcome(response, ok, tags) {
  var explicit = !ok && isExplicitError(response);
  errors.add(!ok, tags);
  explicitErrors.add(explicit, tags);
  wrongAnswers.add(!ok && !explicit, tags);
  if (ok) successfulDuration.add(response.timings.duration, tags);
}

// k6 exports a tagged metric only if a threshold names it. The single gate here
// is wrong_answers, in every phase. The other limits always hold.
export function outcomeThresholds(selectors) {
  var thresholds = { wrong_answers: ["rate<=0"] };
  selectors.forEach(function (selector) {
    var tag = "{" + selector + "}";
    thresholds["http_req_duration" + tag] = ["max>=0"];
    thresholds["successful_duration" + tag] = ["max>=0"];
    thresholds["http_reqs" + tag] = ["count>=0"];
    thresholds["http_req_failed" + tag] = ["rate>=0"];
    thresholds["errors" + tag] = ["rate>=0"];
    thresholds["explicit_errors" + tag] = ["rate>=0"];
    thresholds["wrong_answers" + tag] = ["rate<=0"];
  });
  return thresholds;
}
