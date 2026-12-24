// Every request has one outcome: a valid answer, an explicit error or a wrong answer.
// The error budget is applied to the exported counts by scripts/error_budget.py.
import { Counter, Gauge, Rate, Trend } from "k6/metrics";
import { durationToSeconds } from "./duration-helpers.js";
import { isExplicitError } from "./explicit-errors.js";

// A request sent at the end of a window must time out before the 30-second drain
// ends. Otherwise k6 interrupts it and records nothing.
var REQUEST_TIMEOUT = "25s";

var started = new Counter("requests_started");
var requestTimeout = new Gauge("request_timeout_ms");
var errors = new Rate("errors");
var explicitErrors = new Rate("explicit_errors");
var wrongAnswers = new Rate("wrong_answers");
var successfulDuration = new Trend("successful_duration", true);

// Returns the k6 parameters of a request that is about to be sent. A request that
// starts and never reaches recordOutcome is an explicit error, and the recorded
// timeout is the longest that it can have held its client. A redirect is an answer
// of its own, so one started request never completes as two.
export function startRequest(params, tags) {
  started.add(1, tags);
  var request = Object.assign({ timeout: REQUEST_TIMEOUT, redirects: 0 }, params);
  requestTimeout.add(durationToSeconds(request.timeout) * 1000);
  return request;
}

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
    thresholds["requests_started" + tag] = ["count>=0"];
    thresholds["http_req_failed" + tag] = ["rate>=0"];
    thresholds["errors" + tag] = ["rate>=0"];
    thresholds["explicit_errors" + tag] = ["rate>=0"];
    thresholds["wrong_answers" + tag] = ["rate<=0"];
  });
  return thresholds;
}
