// Records how many correct lookup answers held no feature.
import { Rate } from "k6/metrics";
import { outcomeThresholds } from "./response-outcome.js";

var emptyAnswers = new Rate("empty_answers");

// The share of correct answers without a feature shows how much of a row measured no lookup work.
export function recordFoundFeatures(count, tags) {
  emptyAnswers.add(count === 0, tags);
}

export function lookupThresholds(selectors) {
  var thresholds = outcomeThresholds(selectors);
  selectors.forEach(function (selector) {
    thresholds["empty_answers{" + selector + "}"] = ["rate>=0"];
  });
  return thresholds;
}
